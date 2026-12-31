"""Read-only HTTP server and RPC proxy for the optional memd web UI.

Standard library only:
- Serves an explicit allowlist of static assets (no arbitrary path traversal).
- Requires loopback Host headers (421 otherwise) to block DNS rebinding.
- Rejects duplicate security-sensitive headers and Transfer-Encoding smuggling.
- Requires same-host/port loopback Origin and rejects Sec-Fetch-Site: cross-site on POST (403).
- Requires `Authorization: Bearer <token>` on /api/rpc (constant-time compare).
- Proxies only read-only RPC ops and forces `count_access=False` on `get`.
- Uses a proxy-free, no-redirect HTTP opener to reach MEMD_RPC_URL.
"""

from __future__ import annotations

import hmac
import json
import logging
import re
import signal
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from . import __version__, config

log = logging.getLogger("memd_ui")

STATIC_DIR = Path(__file__).resolve().parent / "static"

STATIC_FILES: dict[str, tuple[str, str]] = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/index.html": ("index.html", "text/html; charset=utf-8"),
    "/static/styles.css": ("styles.css", "text/css; charset=utf-8"),
    "/static/app.js": ("app.js", "application/javascript; charset=utf-8"),
}

READ_ONLY_OPS: frozenset[str] = frozenset(
    {
        "stats",
        "list",
        "get",
        "history",
        "search",
        "dream_report",
        "doc_list",
        "doc_get",
        "doc_search",
    }
)

MAX_BODY_BYTES = 64 * 1024
MAX_UPSTREAM_BYTES = 8 * 1024 * 1024
SOCKET_TIMEOUT_SECONDS = 15

CSP_HEADER = (
    "default-src 'self'; "
    "script-src 'self'; "
    "style-src 'self'; "
    "img-src 'none'; "
    "object-src 'none'; "
    "base-uri 'none'; "
    "frame-ancestors 'none'; "
    "form-action 'self'"
)

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_HOST_RE = re.compile(r"(?P<host>\[::1\]|127\.0\.0\.1|localhost)(?::(?P<port>[0-9]{1,5}))?\Z", re.IGNORECASE)


def _parse_loopback_host(host_header: str | None) -> tuple[str, int] | None:
    """Parse a loopback Host header into (normalized_hostname, port), or None if invalid."""
    if not host_header:
        return None
    m = _HOST_RE.fullmatch(host_header.strip())
    if not m:
        return None
    host = m.group("host").lower()
    if host == "[::1]":
        host = "::1"
    port_str = m.group("port")
    if port_str is not None:
        port = int(port_str)
        if port < 1 or port > 65535:
            return None
    else:
        port = 80
    return host, port


def is_loopback_host(host_header: str | None) -> bool:
    """Return True if the HTTP Host header names a loopback host (optional valid port)."""
    return _parse_loopback_host(host_header) is not None


def is_allowed_origin(origin_header: str | None, host_header: str | None = None) -> bool:
    """Return True if Origin is an explicit http:// loopback origin with no path/query/userinfo.

    When host_header is provided, Origin's (hostname, port) must also match Host's
    (hostname, port) to prevent cross-port same-site loopback requests.
    """
    if not origin_header:
        return False
    parts = urlsplit(origin_header.strip())
    if parts.scheme != "http":
        return False
    if parts.username is not None or parts.password is not None:
        return False
    if parts.path != "" or parts.query or parts.fragment:
        return False
    if parts.hostname is None or parts.hostname.lower() not in _LOOPBACK_HOSTS:
        return False
    try:
        port = parts.port
    except ValueError:
        return False
    if port is not None and (port < 1 or port > 65535):
        return False
    norm_port = 80 if port is None else port
    if host_header is not None:
        parsed_host = _parse_loopback_host(host_header)
        if parsed_host is None or (parts.hostname.lower(), norm_port) != parsed_host:
            return False
    return True


def check_bearer(auth_header: str | None, expected_token: str) -> bool:
    """Constant-time Bearer token check with strict latin-1 encoding."""
    if not auth_header or not expected_token:
        return False
    try:
        got = auth_header.encode("latin-1")
    except UnicodeEncodeError:
        return False
    expected = b"Bearer " + expected_token.encode("utf-8")
    return hmac.compare_digest(got, expected)


def sanitize_rpc_request(payload: Any) -> tuple[str, dict[str, Any]]:
    """Validate and normalize an incoming read-only RPC payload.

    Raises ValueError on malformed bodies and PermissionError on non-allowlisted ops.
    """
    if not isinstance(payload, dict):
        raise ValueError("request body must be a JSON object")
    op = payload.get("op")
    if not isinstance(op, str) or not op:
        raise ValueError("op must be a non-empty string")
    if op not in READ_ONLY_OPS:
        raise PermissionError(f"op {op!r} is not allowed in read-only UI")
    raw_args = payload.get("args")
    args = {} if raw_args is None else raw_args
    if not isinstance(args, dict):
        raise ValueError("args must be a JSON object")
    out_args = dict(args)
    if op in ("get", "search"):
        # Browsing and searching in the UI must never mutate memory access counters.
        out_args["count_access"] = False
    return op, out_args


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(req.full_url, code, "redirects disabled", headers, fp)


def _build_opener() -> urllib.request.OpenerDirector:
    """HTTP(S)-only opener: no proxy inheritance, no file:// handler, no redirects."""
    opener = urllib.request.OpenerDirector()
    for handler in (
        urllib.request.ProxyHandler({}),
        urllib.request.HTTPHandler(),
        urllib.request.HTTPSHandler(),
        _NoRedirectHandler(),
        urllib.request.HTTPErrorProcessor(),
        urllib.request.HTTPDefaultErrorHandler(),
    ):
        opener.add_handler(handler)
    return opener


_OPENER = _build_opener()


def forward_rpc(settings: config.Settings, op: str, args: dict[str, Any]) -> tuple[int, bytes]:
    """Send a validated read-only RPC request to memd and return (status, json_bytes)."""
    body = json.dumps({"op": op, "args": args}).encode("utf-8")
    req = urllib.request.Request(
        settings.rpc_url,
        data=body,
        method="POST",
        headers={
            "Authorization": f"Bearer {settings.api_token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "X-Memd-Client": "memd-ui",
        },
    )
    try:
        with _OPENER.open(req, timeout=settings.timeout) as resp:
            raw = resp.read(MAX_UPSTREAM_BYTES + 1)
            if len(raw) > MAX_UPSTREAM_BYTES:
                return 502, json.dumps({"error": "upstream response exceeded size limit"}).encode("utf-8")
            return resp.status, raw
    except urllib.error.HTTPError as exc:
        raw = exc.read(64 * 1024)
        try:
            parsed = json.loads(raw.decode("utf-8"))
            if isinstance(parsed, dict) and isinstance(parsed.get("error"), str):
                return exc.code, json.dumps({"error": parsed["error"]}).encode("utf-8")
        except (UnicodeDecodeError, json.JSONDecodeError):
            pass
        return exc.code, json.dumps({"error": f"upstream returned HTTP {exc.code}"}).encode("utf-8")
    except TimeoutError:
        return 504, json.dumps({"error": "upstream request timed out"}).encode("utf-8")
    except (urllib.error.URLError, OSError) as exc:
        if isinstance(exc, urllib.error.URLError) and isinstance(exc.reason, TimeoutError):
            return 504, json.dumps({"error": "upstream request timed out"}).encode("utf-8")
        return 502, json.dumps({"error": "upstream memd service unavailable"}).encode("utf-8")


class MemdUIServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, server_address: tuple[str, int], settings: config.Settings, static_dir: Path = STATIC_DIR):
        self.settings = settings
        self.static_dir = static_dir
        super().__init__(server_address, MemdUIHandler)


class MemdUIHandler(BaseHTTPRequestHandler):
    server_version = ""
    sys_version = ""
    protocol_version = "HTTP/1.1"
    timeout = SOCKET_TIMEOUT_SECONDS

    def log_message(self, fmt: str, *args: Any) -> None:
        # Never log headers, bodies, or tokens.
        log.info("%s - %s", self.client_address[0], fmt % args)

    def _single_header(self, name: str) -> tuple[str | None, bool]:
        """Return (value, ok). ok is False if duplicate headers are present."""
        values = self.headers.get_all(name) or []
        if len(values) > 1:
            return None, False
        return (values[0] if values else None), True

    def _send_security_headers(self, *, no_store: bool = False) -> None:
        self.send_header("Content-Security-Policy", CSP_HEADER)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Connection", "close")
        if no_store:
            self.send_header("Cache-Control", "no-store")

    def _send_bytes(self, status: int, content_type: str, data: bytes, *, no_store: bool = False) -> None:
        try:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self._send_security_headers(no_store=no_store)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _send_json(self, status: int, payload: dict[str, Any]) -> None:
        data = json.dumps(payload).encode("utf-8")
        self._send_bytes(status, "application/json; charset=utf-8", data, no_store=True)

    def _check_host(self) -> str | None:
        host, ok = self._single_header("Host")
        if not ok:
            self._send_json(400, {"error": "duplicate Host header"})
            return None
        if not is_loopback_host(host):
            self._send_json(421, {"error": "invalid Host header"})
            return None
        return host

    def _path(self) -> str:
        return urlsplit(self.path).path

    def do_GET(self) -> None:
        path = self._path()
        if path == "/healthz":
            self._send_json(200, {"status": "ok", "version": __version__})
            return
        if self._check_host() is None:
            return
        entry = STATIC_FILES.get(path)
        if not entry:
            self._send_json(404, {"error": "not found"})
            return
        filename, content_type = entry
        file_path = (self.server.static_dir / filename).resolve()  # type: ignore[attr-defined]
        static_root = self.server.static_dir.resolve()  # type: ignore[attr-defined]
        if not file_path.is_relative_to(static_root) or not file_path.is_file():
            self._send_json(404, {"error": "not found"})
            return
        self._send_bytes(200, content_type, file_path.read_bytes())

    def do_HEAD(self) -> None:
        self.do_GET()

    def do_POST(self) -> None:
        host = self._check_host()
        if host is None:
            return
        if self._path() != "/api/rpc":
            self._send_json(404, {"error": "not found"})
            return
        if self.headers.get_all("Transfer-Encoding"):
            self._send_json(400, {"error": "Transfer-Encoding is not supported"})
            return
        fetch_sites = self.headers.get_all("Sec-Fetch-Site") or []
        if len(fetch_sites) > 1:
            self._send_json(400, {"error": "duplicate Sec-Fetch-Site header"})
            return
        if fetch_sites and fetch_sites[0].strip().lower() == "cross-site":
            self._send_json(403, {"error": "cross-site request blocked"})
            return
        origin, origin_ok = self._single_header("Origin")
        if not origin_ok:
            self._send_json(400, {"error": "duplicate Origin header"})
            return
        if not is_allowed_origin(origin, host):
            self._send_json(403, {"error": "invalid or missing Origin header"})
            return
        auth, auth_ok = self._single_header("Authorization")
        if not auth_ok:
            self._send_json(400, {"error": "duplicate Authorization header"})
            return
        settings: config.Settings = self.server.settings  # type: ignore[attr-defined]
        if not check_bearer(auth, settings.api_token):
            self._send_json(401, {"error": "unauthorized"})
            return
        raw_len, len_ok = self._single_header("Content-Length")
        if not len_ok:
            self._send_json(400, {"error": "duplicate Content-Length header"})
            return
        if raw_len is None:
            self._send_json(411, {"error": "Content-Length required"})
            return
        stripped_len = raw_len.strip()
        if not (stripped_len.isascii() and stripped_len.isdigit() and len(stripped_len) <= 10):
            self._send_json(400, {"error": "invalid Content-Length"})
            return
        length = int(stripped_len)
        if length > MAX_BODY_BYTES:
            self._send_json(413, {"error": "request body too large"})
            return
        try:
            raw_body = self.rfile.read(length)
        except TimeoutError:
            self._send_json(408, {"error": "request body timed out"})
            return
        try:
            payload = json.loads(raw_body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._send_json(400, {"error": "invalid JSON body"})
            return
        try:
            op, args = sanitize_rpc_request(payload)
        except PermissionError as exc:
            self._send_json(403, {"error": str(exc)})
            return
        except ValueError as exc:
            self._send_json(400, {"error": str(exc)})
            return
        status, resp_bytes = forward_rpc(settings, op, args)
        self._send_bytes(status, "application/json; charset=utf-8", resp_bytes, no_store=True)

    def _method_not_allowed(self) -> None:
        if self._check_host() is None:
            return
        self._send_json(405, {"error": "method not allowed"})

    do_PUT = _method_not_allowed
    do_PATCH = _method_not_allowed
    do_DELETE = _method_not_allowed
    do_OPTIONS = _method_not_allowed


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    try:
        settings = config.load()
    except (ValueError, OSError) as exc:
        raise SystemExit(f"configuration error: {exc}") from None
    if not settings.api_token:
        raise SystemExit("MEMD_API_TOKEN / MEMD_API_TOKEN_FILE is required")
    server = MemdUIServer((settings.listen_host, settings.listen_port), settings)

    def _handle_sigterm(_signum: int, _frame: Any) -> None:
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _handle_sigterm)
    log.info("memd-ui %s listening on %s:%d", __version__, settings.listen_host, settings.listen_port)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
