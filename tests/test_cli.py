"""Tests for cli/memd_cli.py against a local loopback mock HTTP server."""

from __future__ import annotations

import http.server
import importlib.util
import json
import os
import socket
import stat
import threading
from pathlib import Path
import pytest
import yaml

CLI_PATH = Path(__file__).resolve().parent.parent / "cli" / "memd_cli.py"


def _load_cli():
    spec = importlib.util.spec_from_file_location("memd_cli", CLI_PATH)
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)
    return mod


class _QuietThreadingHTTPServer(http.server.ThreadingHTTPServer):
    daemon_threads = True


class _FakeMemdServer:
    def __init__(self, token: str = "secret-test-token", unreadable: int = 0):
        self.token = token
        self.unreadable = unreadable
        self.calls: list[tuple[str, dict]] = []
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def _send(self, code: int, body: dict):
                raw = json.dumps(body).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                if self.path == "/healthz":
                    self._send(200, {"status": "ok", "version": "0.1.0"})
                else:
                    self._send(404, {"error": "not found"})

            def do_POST(self):
                if self.headers.get("Authorization") != f"Bearer {outer.token}":
                    self._send(401, {"error": "unauthorized"})
                    return
                length = int(self.headers.get("Content-Length", "0"))
                payload = json.loads(self.rfile.read(length))
                op, args = payload["op"], payload.get("args", {})
                outer.calls.append((op, args))
                if op == "stats":
                    self._send(
                        200,
                        {
                            "result": {
                                "memories": 12,
                                "archived": 2,
                                "documents": 3,
                                "inbox_pending": 1,
                                "inbox_unreadable": outer.unreadable,
                            }
                        },
                    )
                elif op == "list":
                    st = args.get("status", "active")
                    rows = []
                    if st == "active":
                        rows = [
                            {
                                "scope": "global",
                                "type": "feedback",
                                "name": "use-pytest",
                                "description": "Always run pytest",
                            },
                            {
                                "scope": "project:demo",
                                "type": "project",
                                "name": "deploy-notes",
                                "description": "Deploy: check migrations first",
                            },
                        ]
                    elif st == "archived":
                        rows = [
                            {
                                "scope": "global",
                                "type": "reference",
                                "name": "old-wiki",
                                "description": "Retired wiki URL",
                            }
                        ]
                    self._send(200, {"result": rows})
                elif op == "search":
                    self._send(
                        200,
                        {
                            "result": [
                                {
                                    "kind": "memory",
                                    "name": "use-pytest",
                                    "scope": "global",
                                    "type": "feedback",
                                    "description": "Always run pytest",
                                    "similarity": 0.912,
                                },
                                {
                                    "kind": "doc",
                                    "title": "Pytest Guide",
                                    "url": "https://example.com/pytest",
                                    "chunk": 0,
                                    "similarity": 0.845,
                                },
                            ]
                        },
                    )
                elif op == "get":
                    scope = args.get("scope") or "global"
                    name = args["name"]
                    self._send(
                        200,
                        {
                            "result": {
                                "name": name,
                                "scope": scope,
                                "type": "feedback" if scope == "global" else "project",
                                "status": "archived" if name == "old-wiki" else "active",
                                "description": 'Quote: "test" & colon',
                                "source": "claude",
                                "created_at": "2026-12-10T00:00:00Z",
                                "updated_at": "2026-12-12T00:00:00Z",
                                "body": "Run pytest before PRs.\n\nSee [[ci-checks]].",
                                "links_to": ["global/ci-checks"],
                                "linked_from": ["project:demo/deploy"],
                            }
                        },
                    )
                elif op == "history":
                    self._send(
                        200,
                        {
                            "result": {
                                "current": {
                                    "name": args["name"],
                                    "scope": "global",
                                    "status": "active",
                                    "updated_at": "2026-12-12T00:00:00Z",
                                },
                                "versions": [
                                    {"version": 7, "changed_at": "2026-12-11T00:00:00Z", "reason": "clarify"}
                                ],
                            }
                        },
                    )
                elif op == "restore":
                    self._send(
                        200,
                        {
                            "result": {
                                "status": "updated",
                                "memory": {
                                    "name": args["name"],
                                    "scope": "global",
                                    "type": "feedback",
                                    "description": "Always run pytest",
                                    "status": "active",
                                    "updated_at": "2026-12-12T00:00:00Z",
                                },
                            }
                        },
                    )
                else:
                    self._send(404, {"error": f"unknown op {op!r}"})

        self.httpd = _QuietThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(
            target=self.httpd.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True
        )

    @property
    def rpc_url(self) -> str:
        host, port = self.httpd.server_address
        return f"http://{host}:{port}/api/rpc"

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *_exc):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)


def _unused_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _write_token(tmp_path: Path, value: str = "secret-test-token", mode: int = 0o400) -> Path:
    p = tmp_path / "api_token"
    p.write_text(value, encoding="utf-8")
    os.chmod(p, mode)
    return p


def test_doctor_passes_and_warns_on_unreadable_and_perms(tmp_path: Path, monkeypatch, capsys):
    cli = _load_cli()
    tok = _write_token(tmp_path, mode=0o644)
    with _FakeMemdServer(unreadable=2) as srv:
        monkeypatch.setenv("MEMD_RPC_URL", srv.rpc_url)
        monkeypatch.setenv("MEMD_TOKEN_FILE", str(tok))
        # Ensure http_proxy is ignored
        monkeypatch.setenv("http_proxy", f"http://127.0.0.1:{_unused_port()}")
        rc = cli.main(["doctor"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "[WARN] token file" in out
    assert "[ OK ] healthz" in out
    assert "[ OK ] RPC auth & stats: 12 active" in out
    assert "[WARN] 2 unreadable inbox transcript(s)" in out
    assert "secret-test-token" not in out


def test_doctor_fails_on_missing_token_bad_server_and_401(tmp_path: Path, monkeypatch, capsys):
    cli = _load_cli()
    monkeypatch.setenv("MEMD_RPC_URL", f"http://127.0.0.1:{_unused_port()}/api/rpc")
    monkeypatch.setenv("MEMD_TOKEN_FILE", str(tmp_path / "missing"))
    rc = cli.main(["--timeout", "1", "doctor"])
    out = capsys.readouterr().out
    assert rc == 1
    assert "[FAIL] token file missing" in out
    assert "[FAIL] healthz" in out

    # Wrong token triggers 401 in doctor
    bad_tok = _write_token(tmp_path, value="wrong-token")
    with _FakeMemdServer() as srv:
        monkeypatch.setenv("MEMD_RPC_URL", srv.rpc_url)
        monkeypatch.setenv("MEMD_TOKEN_FILE", str(bad_tok))
        rc = cli.main(["doctor"])
    out = capsys.readouterr().out
    assert rc == 1
    assert "[FAIL] RPC stats: HTTP 401" in out
    assert "wrong-token" not in out


def test_doctor_handles_symlink_directory_and_malformed_tokens(tmp_path: Path, monkeypatch, capsys):
    cli = _load_cli()
    with _FakeMemdServer() as srv:
        monkeypatch.setenv("MEMD_RPC_URL", srv.rpc_url)

        # Directory as token path
        monkeypatch.setenv("MEMD_TOKEN_FILE", str(tmp_path))
        assert cli.main(["doctor"]) == 1
        assert "not a regular file" in capsys.readouterr().out

        # Symlink to valid token warns
        real_tok = _write_token(tmp_path)
        link = tmp_path / "token_link"
        link.symlink_to(real_tok)
        monkeypatch.setenv("MEMD_TOKEN_FILE", str(link))
        assert cli.main(["doctor"]) == 0
        assert "[WARN] token path" in capsys.readouterr().out

        # Multiline token rejected without echoing token contents
        bad = tmp_path / "multiline_tok"
        bad.write_text("line1-secret\nline2-secret", encoding="utf-8")
        os.chmod(bad, 0o400)
        monkeypatch.setenv("MEMD_TOKEN_FILE", str(bad))
        assert cli.main(["doctor"]) == 1
        captured = capsys.readouterr()
        assert "invalid whitespace" in captured.out
        assert "line1-secret" not in captured.out and "line1-secret" not in captured.err


def test_url_validation_and_healthz_prefix(monkeypatch):
    cli = _load_cli()
    assert cli.healthz_url("http://127.0.0.1:7811/api/rpc") == "http://127.0.0.1:7811/healthz"
    assert cli.healthz_url("http://127.0.0.1:7811/memd/api/rpc") == "http://127.0.0.1:7811/memd/healthz"

    for bad in (
        "file:///etc/passwd",
        "http://example.com/api/rpc",
        "http://user:pass@127.0.0.1:7811/api/rpc",
        "127.0.0.1:7811/api/rpc",
    ):
        with pytest.raises(cli.CLIError):
            cli.validate_url(bad)


def test_cli_commands_and_json_output(tmp_path: Path, monkeypatch, capsys):
    cli = _load_cli()
    tok = _write_token(tmp_path)
    with _FakeMemdServer() as srv:
        monkeypatch.setenv("MEMD_RPC_URL", srv.rpc_url)
        monkeypatch.setenv("MEMD_TOKEN_FILE", str(tok))

        assert cli.main(["stats", "--json"]) == 0
        assert json.loads(capsys.readouterr().out)["memories"] == 12

        assert cli.main(["list", "--scope", "global"]) == 0
        assert "use-pytest" in capsys.readouterr().out

        assert cli.main(["search", "pytest", "-k", "3"]) == 0
        search_out = capsys.readouterr().out
        assert "[memory 0.912]" in search_out
        assert "[doc    0.845] Pytest Guide" in search_out

        assert cli.main(["get", "use-pytest"]) == 0
        out = capsys.readouterr().out
        assert "Run pytest before PRs." in out
        assert "Links to: global/ci-checks" in out
        assert "Linked from: project:demo/deploy" in out

        assert cli.main(["history", "use-pytest"]) == 0
        assert "v7" in capsys.readouterr().out

        assert cli.main(["restore", "use-pytest", "7"]) == 0
        assert "Restored use-pytest (global) to version 7 (status=active)." in capsys.readouterr().out

        assert cli.main(["rpc", "stats", "{}"]) == 0
        assert json.loads(capsys.readouterr().out)["documents"] == 3


def test_cli_validation_and_signal_exit_codes(tmp_path: Path, monkeypatch, capsys):
    cli = _load_cli()
    tok = _write_token(tmp_path)
    monkeypatch.setenv("MEMD_TOKEN_FILE", str(tok))

    # Bad JSON args
    assert cli.main(["rpc", "stats", "[1, 2]"]) == 1
    assert "must be a JSON object" in capsys.readouterr().err

    # Invalid timeouts fail cleanly via argparse (exit 2)
    for bad_timeout in ("0", "-1", "nan", "inf"):
        with pytest.raises(SystemExit) as exc:
            cli.main(["--timeout", bad_timeout, "stats"])
        assert exc.value.code == 2

    # BrokenPipeError -> 141, KeyboardInterrupt -> 130
    monkeypatch.setattr(cli, "cmd_stats", lambda _a: (_ for _ in ()).throw(BrokenPipeError()))
    assert cli.main(["stats"]) == 141

    monkeypatch.setattr(cli, "cmd_stats", lambda _a: (_ for _ in ()).throw(KeyboardInterrupt()))
    assert cli.main(["stats"]) == 130


def test_export_writes_valid_markdown_and_yaml_frontmatter(tmp_path: Path, monkeypatch, capsys):
    cli = _load_cli()
    tok = _write_token(tmp_path)
    out_dir = tmp_path / "vault"
    with _FakeMemdServer() as srv:
        monkeypatch.setenv("MEMD_RPC_URL", srv.rpc_url)
        monkeypatch.setenv("MEMD_TOKEN_FILE", str(tok))
        rc = cli.main(["export", str(out_dir), "--status", "all", "--json"])
    assert rc == 0
    manifest = json.loads(capsys.readouterr().out)
    assert manifest["count"] == 3
    assert set(manifest["files"]) == {
        "global/use-pytest.md",
        "projects/demo/deploy-notes.md",
        "global/old-wiki.md",
    }

    # Verify count_access=False was passed to get so exports don't inflate access_count
    get_calls = [args for op, args in srv.calls if op == "get"]
    assert get_calls and all(a.get("count_access") is False for a in get_calls)

    # Verify 0o600 permissions, YAML frontmatter parsing, and wikilinks
    exported = out_dir / "projects" / "demo" / "deploy-notes.md"
    assert stat.S_IMODE(exported.stat().st_mode) == 0o600
    text = exported.read_text(encoding="utf-8")
    assert text.startswith("---\n")
    _, fm_raw, body = text.split("---\n", 2)
    fm = yaml.safe_load(fm_raw)
    assert fm["name"] == "deploy-notes"
    assert fm["scope"] == "project:demo"
    assert fm["description"] == 'Quote: "test" & colon'
    assert fm["links_to"] == ["global/ci-checks"]
    assert "[[ci-checks]]" in body


def test_export_yaml_escapes_control_and_line_separators():
    cli = _load_cli()
    tricky = "a\u0085---\u0085b\u009fc\u2028---\u2028d\u2029e"
    md = cli.render_markdown(
        {
            "name": "tricky",
            "scope": "global",
            "type": "reference",
            "status": "active",
            "description": tricky,
            "links_to": ["project:z/b", "global/a"],
            "body": "",
        }
    )
    assert md.endswith("---\n")
    _, fm_raw, _ = md.split("---\n", 2)
    fm = yaml.safe_load(fm_raw)
    assert fm["description"] == tricky
    assert fm["links_to"] == ["global/a", "project:z/b"]


def test_export_rejects_unsafe_paths_symlinks_and_non_directory_target(tmp_path: Path, monkeypatch, capsys):
    cli = _load_cli()
    for bad_scope, bad_name in [
        ("global", "../escape"),
        ("global", "a/b"),
        ("global", ".hidden"),
        ("global", "trail."),
        ("global", "CON"),
        ("global", "bad:name"),
        ("project:../etc", "ok"),
        ("project:.git", "ok"),
        ("unknown:foo", "ok"),
        ("global", None),
    ]:
        with pytest.raises(cli.CLIError):
            cli._export_relpath(bad_scope, bad_name)

    tok = _write_token(tmp_path)
    not_a_dir = tmp_path / "file.txt"
    not_a_dir.write_text("hi", encoding="utf-8")
    monkeypatch.setenv("MEMD_TOKEN_FILE", str(tok))
    assert cli.main(["export", str(not_a_dir)]) == 1
    assert "not a directory" in capsys.readouterr().err

    # Dangling symlink out_dir rejected
    dangling = tmp_path / "dangling"
    dangling.symlink_to(tmp_path / "does-not-exist")
    assert cli.main(["export", str(dangling)]) == 1
    assert "dangling symlink" in capsys.readouterr().err

    # Symlink component under out_dir rejected
    out_dir = tmp_path / "vault_sym"
    out_dir.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (out_dir / "global").symlink_to(outside)
    with _FakeMemdServer() as srv:
        monkeypatch.setenv("MEMD_RPC_URL", srv.rpc_url)
        assert cli.main(["export", str(out_dir)]) == 1
        assert "symlink" in capsys.readouterr().err


def test_export_edge_cases_dedup_fallback_status_filter_and_case_collision(tmp_path: Path, monkeypatch, capsys):
    cli = _load_cli()
    tok = _write_token(tmp_path)
    monkeypatch.setenv("MEMD_TOKEN_FILE", str(tok))

    # 1. Deduplication across status lists + include_expired fallback + post-get status filter
    calls: list[tuple[str, dict]] = []

    def fake_rpc_ok(op: str, args: dict | None = None, *, token: str | None = None, timeout: float = 10.0):
        payload = dict(args or {})
        calls.append((op, payload))
        if op == "list":
            if payload.get("include_expired"):
                raise cli.CLIError("unknown arguments: include_expired")
            return [
                {"scope": "global", "name": "keep"},
                {"scope": "global", "name": "keep"},
                {"scope": "global", "name": "moved-status"},
            ]
        if op == "get":
            if payload["name"] == "keep":
                return {
                    "scope": "global",
                    "name": "keep",
                    "type": "reference",
                    "status": "active",
                    "description": "d",
                    "body": "ok",
                }
            return {
                "scope": "global",
                "name": "moved-status",
                "type": "reference",
                "status": "archived",
                "description": "d",
                "body": "skip",
            }
        raise AssertionError(f"unexpected op: {op}")

    monkeypatch.setattr(cli, "rpc_call", fake_rpc_ok)
    out_dir = tmp_path / "vault_ok"
    assert cli.main(["export", str(out_dir), "--status", "active", "--json"]) == 0
    manifest = json.loads(capsys.readouterr().out)
    assert manifest["files"] == ["global/keep.md"]
    assert any(op == "list" and "include_expired" in a for op, a in calls)
    assert any(op == "list" and "include_expired" not in a for op, a in calls)

    # 2. Case-insensitive path collision aborts before creating out_dir
    def fake_rpc_collision(op: str, args: dict | None = None, *, token: str | None = None, timeout: float = 10.0):
        if op == "list":
            return [
                {"scope": "global", "name": "MyNote"},
                {"scope": "global", "name": "mynote"},
            ]
        return {
            "scope": "global",
            "name": (args or {})["name"],
            "type": "reference",
            "status": "active",
            "description": "d",
            "body": "b",
        }

    monkeypatch.setattr(cli, "rpc_call", fake_rpc_collision)
    coll_dir = tmp_path / "vault_collision"
    assert cli.main(["export", str(coll_dir)]) == 1
    assert "case-insensitive export path collision" in capsys.readouterr().err
    assert not coll_dir.exists()


def test_admin_cli_subcommands_dispatch_and_hide_tokens(monkeypatch, capsys):
    cli = _load_cli()
    calls: list[tuple[str, dict]] = []
    monkeypatch.setattr(cli, "read_token", lambda: "bootstrap-tok")

    def fake_rpc(op: str, args: dict | None = None, *, token: str | None = None, timeout: float = 10.0):
        payload = dict(args or {})
        calls.append((op, payload))
        if op == "whoami":
            return {"slug": "alice", "instance_role": "member", "is_bootstrap": False, "read_only": False, "team_roles": {"core": "owner"}, "owned_projects": ["solo"]}
        if op == "user_create":
            return {"id": "u-1", "slug": payload["slug"], "role": payload["role"], "active": True}
        if op == "user_list":
            return [{"slug": "alice", "role": "member", "active": True, "display_name": "Alice"}]
        if op == "user_deactivate":
            return {"slug": payload["user"], "active": False}
        if op == "team_create":
            return {"id": "t-1", "slug": payload["slug"], "display_name": payload["display_name"]}
        if op == "team_list":
            return [{"slug": "core", "display_name": "Core"}]
        if op == "team_add_member":
            return {"team_slug": payload["team_slug"], "user_slug": payload["user_slug"], "role": payload["role"]}
        if op == "team_remove_member":
            return {"removed": True, "team_slug": payload["team_slug"], "user_slug": payload["user_slug"]}
        if op == "token_issue":
            return {
                "token": "memd_one_time_secret_value",
                "token_info": {
                    "id": "tok-1",
                    "user_slug": payload["user_slug"],
                    "token_prefix": "memd_one_tim",
                    "read_only": payload["read_only"],
                    "expires_at": payload.get("expires_at"),
                },
            }
        if op == "token_list":
            return [{"id": "tok-1", "user_slug": "alice", "token_prefix": "memd_one_tim", "read_only": True, "revoked_at": None, "label": "ci"}]
        if op == "token_revoke":
            return {"revoked": True, "token_id": payload["token_id"]}
        if op == "project_assign":
            return {"project_key": payload["project_key"], "owner_user_slug": payload.get("owner_user_slug"), "team_slug": payload.get("team_slug")}
        raise AssertionError(f"unexpected op: {op}")

    monkeypatch.setattr(cli, "rpc_call", fake_rpc)

    assert cli.main(["whoami"]) == 0
    assert "user:     alice" in capsys.readouterr().out
    assert cli.main(["user", "create", "alice", "--display-name", "Alice", "--role", "member"]) == 0
    assert cli.main(["user", "list", "--active-only"]) == 0
    assert cli.main(["user", "deactivate", "alice"]) == 0
    assert cli.main(["team", "create", "core", "--display-name", "Core"]) == 0
    assert cli.main(["team", "list"]) == 0
    assert cli.main(["team", "add-member", "core", "alice", "--role", "owner"]) == 0
    assert cli.main(["team", "remove-member", "core", "alice"]) == 0
    capsys.readouterr()

    assert cli.main(["token", "issue", "alice", "--label", "ci", "--read-only", "--expires-at", "2027-01-01T00:00:00Z"]) == 0
    assert "memd_one_time_secret_value" in capsys.readouterr().out

    assert cli.main(["token", "list", "--user", "alice", "--include-revoked"]) == 0
    list_out = capsys.readouterr().out
    assert "memd_one_tim" in list_out and "memd_one_time_secret_value" not in list_out

    assert cli.main(["token", "revoke", "tok-1", "--user", "alice"]) == 0
    assert cli.main(["project", "assign", "app", "--team", "core"]) == 0
    assert cli.main(["project", "assign", "app", "--clear"]) == 0
    capsys.readouterr()

    assert [op for op, _ in calls] == [
        "whoami", "user_create", "user_list", "user_deactivate",
        "team_create", "team_list", "team_add_member", "team_remove_member",
        "token_issue", "token_list", "token_revoke",
        "project_assign", "project_assign",
    ]
    assert calls[11][1] == {"project_key": "app", "team_slug": "core"}
    assert calls[12][1] == {"project_key": "app"}

    # --json mode, --user assign, and clean CLIError on malformed/None response
    assert cli.main(["project", "assign", "app", "--user", "alice", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["owner_user_slug"] == "alice"

    monkeypatch.setattr(cli, "rpc_call", lambda *a, **kw: None)
    assert cli.main(["user", "create", "alice"]) == 1
    assert "unexpected user_create response" in capsys.readouterr().err
