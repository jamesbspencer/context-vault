"""Unit and loopback HTTP tests for memd_ui (stdlib only, no DB/Docker required)."""

from __future__ import annotations

import http.client
import json
import re
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from memd_ui import app as ui_app
from memd_ui import config as ui_config


def test_is_loopback_host() -> None:
    assert ui_app.is_loopback_host("127.0.0.1")
    assert ui_app.is_loopback_host("127.0.0.1:7812")
    assert ui_app.is_loopback_host("localhost:8080")
    assert ui_app.is_loopback_host("[::1]:8080")
    assert not ui_app.is_loopback_host(None)
    assert not ui_app.is_loopback_host("")
    assert not ui_app.is_loopback_host("evil.example.com")
    assert not ui_app.is_loopback_host("127.0.0.1.evil.com")
    assert not ui_app.is_loopback_host("127.0.0.1:0")
    assert not ui_app.is_loopback_host("127.0.0.1:70000")


def test_is_allowed_origin() -> None:
    assert ui_app.is_allowed_origin("http://127.0.0.1:7812")
    assert ui_app.is_allowed_origin("http://127.0.0.1:7812", "127.0.0.1:7812")
    assert ui_app.is_allowed_origin("http://localhost:8080", "localhost:8080")
    assert ui_app.is_allowed_origin("http://[::1]:7812", "[::1]:7812")
    assert not ui_app.is_allowed_origin("http://127.0.0.1:3000", "127.0.0.1:7812")
    assert not ui_app.is_allowed_origin("http://127.0.0.1:7812/", "127.0.0.1:7812")
    assert not ui_app.is_allowed_origin(None)
    assert not ui_app.is_allowed_origin("null")
    assert not ui_app.is_allowed_origin("https://127.0.0.1:7812")
    assert not ui_app.is_allowed_origin("http://evil.example.com")
    assert not ui_app.is_allowed_origin("http://user:pass@127.0.0.1:7812")
    assert not ui_app.is_allowed_origin("http://127.0.0.1:7812/extra")
    assert not ui_app.is_allowed_origin("http://127.0.0.1:7812?x=1")


def test_check_bearer() -> None:
    assert ui_app.check_bearer("Bearer secret-tok", "secret-tok")
    assert not ui_app.check_bearer("Bearer wrong", "secret-tok")
    assert not ui_app.check_bearer("Basic secret-tok", "secret-tok")
    assert not ui_app.check_bearer("Bearer \u2603", "?")
    assert not ui_app.check_bearer(None, "secret-tok")
    assert not ui_app.check_bearer("Bearer ", "")


def test_validate_rpc_url() -> None:
    assert ui_config.validate_rpc_url("http://memd-internal:7811/api/rpc") == "http://memd-internal:7811/api/rpc"
    for bad in [
        "file:///etc/passwd",
        "http://user:pass@127.0.0.1:7811/api/rpc",
        "http://127.0.0.1:7811/api/rpc?x=1",
        "http://127.0.0.1:7811/api/rpc#frag",
        "http://",
    ]:
        with pytest.raises(ValueError):
            ui_config.validate_rpc_url(bad)


def test_sanitize_rpc_request_allowlist_and_count_access() -> None:
    for op in sorted(ui_app.READ_ONLY_OPS):
        got_op, got_args = ui_app.sanitize_rpc_request({"op": op, "args": {"scope": "global"}})
        assert got_op == op
        assert got_args["scope"] == "global"

    op, args = ui_app.sanitize_rpc_request({"op": "get", "args": {"name": "a", "count_access": True}})
    assert op == "get"
    assert args["count_access"] is False

    for blocked in [
        "save",
        "update",
        "move",
        "forget",
        "restore",
        "ingest_url",
        "ingest_local",
        "inbox_done",
        "doc_forget",
        "backfill_memory_chunks",
    ]:
        with pytest.raises(PermissionError):
            ui_app.sanitize_rpc_request({"op": blocked, "args": {}})

    for malformed in [[], "stats", {}, {"op": 123}, {"op": "stats", "args": []}]:
        with pytest.raises(ValueError):
            ui_app.sanitize_rpc_request(malformed)


def test_static_js_avoids_innerhtml_and_uses_broken_link_keys() -> None:
    js = (Path(__file__).resolve().parent.parent / "memd_ui" / "static" / "app.js").read_text(encoding="utf-8")
    code = "\n".join(line for line in js.splitlines() if not line.lstrip().startswith("//"))
    assert "innerHTML" not in code
    assert "outerHTML" not in code
    assert "document.write" not in code
    assert "b.source_name" in code
    assert "b.source_scope" in code
    assert "b.missing_target" in code


@pytest.fixture()
def ui_env():
    seen: list[dict] = []

    class UpstreamHandler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            return

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            seen.append({"auth": self.headers.get("Authorization"), "body": body})
            resp = json.dumps({"result": {"echo_op": body["op"], "echo_args": body["args"]}}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(resp)))
            self.end_headers()
            self.wfile.write(resp)

    upstream = HTTPServer(("127.0.0.1", 0), UpstreamHandler)
    up_thread = threading.Thread(target=upstream.serve_forever, daemon=True)
    up_thread.start()

    token = "test-ui-token-value"
    settings = ui_config.Settings(
        listen_host="127.0.0.1",
        listen_port=0,
        rpc_url=f"http://127.0.0.1:{upstream.server_address[1]}/api/rpc",
        api_token=token,
        timeout=5.0,
    )
    server = ui_app.MemdUIServer(("127.0.0.1", 0), settings)
    srv_thread = threading.Thread(target=server.serve_forever, daemon=True)
    srv_thread.start()

    try:
        yield server.server_address[1], token, seen
    finally:
        server.shutdown()
        server.server_close()
        upstream.shutdown()
        upstream.server_close()


def _req(port: int, method: str, path: str, *, headers: dict[str, str] | None = None, body: bytes | None = None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        conn.request(method, path, body=body, headers=headers or {})
        resp = conn.getresponse()
        return resp.status, dict(resp.getheaders()), resp.read()
    finally:
        conn.close()


def test_http_security_and_proxy_behavior(ui_env) -> None:
    port, token, seen = ui_env
    origin = f"http://127.0.0.1:{port}"
    host = f"127.0.0.1:{port}"

    # /healthz works unauthenticated
    status, hdrs, raw = _req(port, "GET", "/healthz", headers={"Host": host})
    assert status == 200
    assert json.loads(raw)["status"] == "ok"
    assert hdrs.get("X-Content-Type-Options") == "nosniff"
    assert "default-src 'self'" in hdrs.get("Content-Security-Policy", "")

    # Static shell & traversal guard
    status, hdrs, raw = _req(port, "GET", "/", headers={"Host": host})
    assert status == 200
    assert b"memd" in raw
    assert token.encode() not in raw

    status, _, _ = _req(port, "GET", "/static/../app.py", headers={"Host": host})
    assert status == 404

    # DNS-rebinding Host check
    status, _, _ = _req(port, "GET", "/", headers={"Host": "evil.example.com"})
    assert status == 421

    # Origin & Sec-Fetch-Site checks on POST
    payload = json.dumps({"op": "stats"}).encode("utf-8")
    auth = {"Host": host, "Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    assert _req(port, "POST", "/api/rpc", headers=auth, body=payload)[0] == 403
    assert _req(port, "POST", "/api/rpc", headers={**auth, "Origin": "http://evil.example.com"}, body=payload)[0] == 403
    cross_site_hdrs = {**auth, "Origin": origin, "Sec-Fetch-Site": "cross-site"}
    assert _req(port, "POST", "/api/rpc", headers=cross_site_hdrs, body=payload)[0] == 403
    assert (
        _req(
            port,
            "POST",
            "/api/rpc",
            headers={**auth, "Origin": f"http://127.0.0.1:{port + 1}"},
            body=payload,
        )[0]
        == 403
    )
    assert (
        _req(port, "POST", "/api/rpc", headers={**auth, "Origin": origin, "Transfer-Encoding": "chunked"}, body=payload)[0]
        == 400
    )
    assert (
        _req(
            port,
            "POST",
            "/api/rpc",
            headers={**auth, "Origin": origin, "Content-Length": "+14"},
            body=payload,
        )[0]
        == 400
    )
    assert (
        _req(
            port,
            "POST",
            "/api/rpc",
            headers={**auth, "Origin": origin, "Content-Length": "1" * 4301},
            body=b"",
        )[0]
        == 400
    )

    # Bearer auth check
    assert _req(port, "POST", "/api/rpc", headers={"Host": host, "Origin": origin}, body=payload)[0] == 401
    assert (
        _req(
            port,
            "POST",
            "/api/rpc",
            headers={"Host": host, "Origin": origin, "Authorization": "Bearer wrong"},
            body=payload,
        )[0]
        == 401
    )

    # Disallowed write op is blocked before upstream
    seen.clear()
    status, _, _ = _req(
        port,
        "POST",
        "/api/rpc",
        headers={**auth, "Origin": origin},
        body=json.dumps({"op": "forget", "args": {"name": "x", "reason": "no"}}).encode("utf-8"),
    )
    assert status == 403
    assert seen == []

    # Read-only get forces count_access=False and sets Cache-Control: no-store
    status, hdrs, raw = _req(
        port,
        "POST",
        "/api/rpc",
        headers={**auth, "Origin": origin},
        body=json.dumps({"op": "get", "args": {"name": "x", "count_access": True}}).encode("utf-8"),
    )
    assert status == 200
    assert hdrs.get("Cache-Control") == "no-store"
    assert len(seen) == 1
    assert seen[0]["auth"] == f"Bearer {token}"
    assert seen[0]["body"]["args"]["count_access"] is False
    assert token.encode() not in raw

    # Disallowed HTTP methods
    assert _req(port, "DELETE", "/api/rpc", headers={"Host": host})[0] == 405


def test_static_css_keeps_hidden_elements_hidden() -> None:
    # .auth-screen sets display: flex, which overrides the browser's own [hidden] rule.
    css = (Path(__file__).resolve().parent.parent / "memd_ui" / "static" / "styles.css").read_text(encoding="utf-8")
    assert re.search(r"^\[hidden\]\s*\{\s*display:\s*none\s*!important;\s*\}", css, re.MULTILINE)
