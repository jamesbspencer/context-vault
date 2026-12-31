"""Unit tests for memd/server.py HTTP/RPC layer (BearerAuth, rpc, healthz)."""

from __future__ import annotations

import asyncio
import importlib
import json
import sys
import types
from typing import Any

import pytest

from memd.errors import MemdError


class _FakeHeaders:
    def __init__(self, pairs: list[tuple[str, str]]):
        self._pairs = [(k.lower(), v) for k, v in pairs]

    def getlist(self, key: str) -> list[str]:
        low = key.lower()
        return [v for k, v in self._pairs if k == low]

    def get(self, key: str, default: str | None = None) -> str | None:
        vals = self.getlist(key)
        return vals[0] if vals else default


class _FakeRequest:
    def __init__(
        self,
        body: bytes = b"{}",
        headers: list[tuple[str, str]] | None = None,
        chunk_size: int = 0,
        scope: dict[str, Any] | None = None,
    ):
        self._body = body
        self._chunk_size = chunk_size
        self.headers = _FakeHeaders(headers or [])
        self.scope = scope or {}

    async def stream(self):
        if not self._body:
            return
        if self._chunk_size > 0:
            for i in range(0, len(self._body), self._chunk_size):
                yield self._body[i : i + self._chunk_size]
        else:
            yield self._body


class _FakeJSONResponse:
    def __init__(self, content: Any, status_code: int = 200, headers: dict[str, str] | None = None):
        self.content = content
        self.status_code = status_code
        self.headers = headers or {}

    async def __call__(self, scope, receive, send):
        body = json.dumps(self.content).encode("utf-8")
        await send({"type": "http.response.start", "status": self.status_code, "headers": []})
        await send({"type": "http.response.body", "body": body})


def _load_server_module(monkeypatch: pytest.MonkeyPatch):
    """Import memd.server with lightweight stubs for optional runtime deps."""
    psycopg_mod = types.ModuleType("psycopg")
    psycopg_mod.__path__ = []
    psycopg_errors = types.ModuleType("psycopg.errors")
    psycopg_errors.UniqueViolation = type("UniqueViolation", (Exception,), {})
    psycopg_errors.DataError = type("DataError", (Exception,), {"sqlstate": "22P02"})
    psycopg_errors.IntegrityError = type("IntegrityError", (Exception,), {"sqlstate": "23505"})
    psycopg_errors.QueryCanceled = type("QueryCanceled", (Exception,), {"sqlstate": "57014"})
    psycopg_conninfo = types.ModuleType("psycopg.conninfo")
    psycopg_conninfo.make_conninfo = lambda **kw: ""
    psycopg_rows = types.ModuleType("psycopg.rows")
    psycopg_rows.dict_row = object
    psycopg_mod.Error = type("Error", (Exception,), {})
    psycopg_mod.AsyncConnection = object
    psycopg_mod.rows = psycopg_rows
    psycopg_mod.errors = psycopg_errors
    psycopg_mod.conninfo = psycopg_conninfo
    monkeypatch.setitem(sys.modules, "psycopg", psycopg_mod)
    monkeypatch.setitem(sys.modules, "psycopg.errors", psycopg_errors)
    monkeypatch.setitem(sys.modules, "psycopg.conninfo", psycopg_conninfo)
    monkeypatch.setitem(sys.modules, "psycopg.rows", psycopg_rows)

    for name in ("anyio", "numpy", "httpx", "uvicorn"):
        mod = types.ModuleType(name)
        if name == "anyio":
            to_thread = types.ModuleType("anyio.to_thread")
            to_thread.run_sync = lambda fn, *a: fn(*a)
            mod.to_thread = to_thread
            monkeypatch.setitem(sys.modules, "anyio.to_thread", to_thread)
        monkeypatch.setitem(sys.modules, name, mod)

    pool_mod = types.ModuleType("psycopg_pool")
    pool_mod.AsyncConnectionPool = object
    monkeypatch.setitem(sys.modules, "psycopg_pool", pool_mod)

    pgvector_mod = types.ModuleType("pgvector")
    pgvector_psycopg = types.ModuleType("pgvector.psycopg")
    pgvector_psycopg.register_vector_async = lambda conn: None
    monkeypatch.setitem(sys.modules, "pgvector", pgvector_mod)
    monkeypatch.setitem(sys.modules, "pgvector.psycopg", pgvector_psycopg)

    mcp_mod = types.ModuleType("mcp")
    mcp_server_pkg = types.ModuleType("mcp.server")
    mcp_srv = types.ModuleType("mcp.server.mcpserver")

    class _FakeMCPServer:
        def __init__(self, *args, **kwargs):
            pass

        def tool(self, **kwargs):
            return lambda fn: fn

        def prompt(self, **kwargs):
            return lambda fn: fn

    mcp_srv.Context = object
    mcp_srv.MCPServer = _FakeMCPServer
    mcp_exc = types.ModuleType("mcp.server.mcpserver.exceptions")
    mcp_exc.ToolError = type("ToolError", (Exception,), {})
    mcp_sec = types.ModuleType("mcp.server.transport_security")
    mcp_sec.TransportSecuritySettings = lambda **kw: types.SimpleNamespace(**kw)
    mcp_types = types.ModuleType("mcp.types")
    mcp_types.ToolAnnotations = lambda **kw: types.SimpleNamespace(**kw)
    for k, v in (
        ("mcp", mcp_mod),
        ("mcp.server", mcp_server_pkg),
        ("mcp.server.mcpserver", mcp_srv),
        ("mcp.server.mcpserver.exceptions", mcp_exc),
        ("mcp.server.transport_security", mcp_sec),
        ("mcp.types", mcp_types),
    ):
        monkeypatch.setitem(sys.modules, k, v)

    starlette_mod = types.ModuleType("starlette")
    starlette_apps = types.ModuleType("starlette.applications")
    starlette_apps.Starlette = lambda **kw: types.SimpleNamespace(**kw)
    starlette_req = types.ModuleType("starlette.requests")
    starlette_req.Request = object
    starlette_resp = types.ModuleType("starlette.responses")
    starlette_resp.JSONResponse = _FakeJSONResponse
    starlette_routing = types.ModuleType("starlette.routing")
    starlette_routing.Mount = lambda *a, **kw: ("mount", a, kw)
    starlette_routing.Route = lambda *a, **kw: ("route", a, kw)
    for k, v in (
        ("starlette", starlette_mod),
        ("starlette.applications", starlette_apps),
        ("starlette.requests", starlette_req),
        ("starlette.responses", starlette_resp),
        ("starlette.routing", starlette_routing),
    ):
        monkeypatch.setitem(sys.modules, k, v)

    for cached in ("memd.server", "memd.service", "memd.store", "memd.hooks_inbox", "memd.documents", "memd.ingest", "memd.db", "memd.embed", "memd.config"):
        monkeypatch.delitem(sys.modules, cached, raising=False)
    mod = importlib.import_module("memd.server")
    return mod, psycopg_mod


def test_bearer_auth_accepts_valid_rejects_missing_and_duplicates(monkeypatch: pytest.MonkeyPatch):
    server, _ = _load_server_module(monkeypatch)
    called = []

    async def inner(scope, receive, send):
        called.append(scope["path"])
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"{}"})

    mw = server.BearerAuth(inner, "secret-token")

    def call(path: str, headers: list[tuple[bytes, bytes]]) -> tuple[int, dict[str, Any]]:
        sent = []

        async def send(msg):
            sent.append(msg)

        async def recv():
            return {"type": "http.request", "body": b"", "more_body": False}

        asyncio.run(mw({"type": "http", "path": path, "headers": headers}, recv, send))
        status = sent[0]["status"]
        body = json.loads(sent[1]["body"].decode("utf-8"))
        return status, body

    # /healthz bypasses auth
    status, _ = call("/healthz", [])
    assert status == 200
    assert called == ["/healthz"]

    # Missing or wrong token -> 401
    status, body = call("/api/rpc", [])
    assert status == 401
    assert body == {"error": "unauthorized"}

    status, _ = call("/api/rpc", [(b"authorization", b"Bearer wrong")])
    assert status == 401

    # Duplicate Authorization headers (including mixed-case, even if last is valid) -> 400 with hardening headers
    status, body = call(
        "/api/rpc",
        [(b"Authorization", b"Bearer wrong"), (b"authorization", b"Bearer secret-token")],
    )
    assert status == 400
    assert "duplicate" in body["error"].lower()

    # Raw non-UTF-8 Authorization header (both bare and Bearer-prefixed) fails closed with 401
    status, _ = call("/api/rpc", [(b"authorization", b"\xff")])
    assert status == 401
    status, _ = call("/api/rpc", [(b"authorization", b"Bearer \xff")])
    assert status == 401

    # Valid single mixed-case Authorization header passes through
    status, _ = call("/api/rpc", [(b"Authorization", b"Bearer secret-token")])
    assert status == 200
    assert called == ["/healthz", "/api/rpc"]


def test_rpc_status_codes_and_error_scrubbing(monkeypatch: pytest.MonkeyPatch):
    from memd.policy import BOOTSTRAP_ADMIN

    server, psycopg_mod = _load_server_module(monkeypatch)
    admin_scope = {"memd_principal": BOOTSTRAP_ADMIN}

    class _FakeMemd:
        def __init__(self):
            self.fail: BaseException | None = None

        def with_principal(self, principal):
            return self

        async def stats(self):
            if self.fail:
                raise self.fail
            return {"memories": 3}

    svc = _FakeMemd()
    server.state.memd = svc

    # Missing memd_principal fails closed with 401
    resp = asyncio.run(server.rpc(_FakeRequest(b'{"op":"stats"}')))
    assert resp.status_code == 401
    assert resp.content == {"error": "unauthorized"}

    # healthz ok / starting
    resp = asyncio.run(server.healthz(_FakeRequest(scope=admin_scope)))
    assert resp.status_code == 200
    assert resp.content["status"] == "ok"

    # Duplicate Content-Length -> 400
    resp = asyncio.run(
        server.rpc(
            _FakeRequest(
                b'{"op":"stats"}',
                headers=[("content-length", "14"), ("content-length", "14")],
                scope=admin_scope,
            )
        )
    )
    assert resp.status_code == 400
    assert "duplicate Content-Length" in resp.content["error"]

    # Invalid Content-Length -> 400
    resp = asyncio.run(
        server.rpc(_FakeRequest(b'{"op":"stats"}', headers=[("content-length", "abc")], scope=admin_scope))
    )
    assert resp.status_code == 400

    # Oversized Content-Length -> 413
    resp = asyncio.run(
        server.rpc(
            _FakeRequest(
                b"{}",
                headers=[("content-length", str(server.MAX_RPC_BODY_BYTES + 1))],
                scope=admin_scope,
            )
        )
    )
    assert resp.status_code == 413

    # Streaming body exceeding MAX_RPC_BODY_BYTES without Content-Length -> 413
    big_body = b"x" * (server.MAX_RPC_BODY_BYTES + 10)
    resp = asyncio.run(server.rpc(_FakeRequest(big_body, chunk_size=65536, scope=admin_scope)))
    assert resp.status_code == 413

    # Non-dict JSON body -> 400
    resp = asyncio.run(server.rpc(_FakeRequest(b'["stats"]', scope=admin_scope)))
    assert resp.status_code == 400

    # Unknown op -> 404
    resp = asyncio.run(server.rpc(_FakeRequest(b'{"op":"drop_database"}', scope=admin_scope)))
    assert resp.status_code == 404

    # Unknown argument -> 400
    resp = asyncio.run(server.rpc(_FakeRequest(b'{"op":"stats","args":{"bogus":1}}', scope=admin_scope)))
    assert resp.status_code == 400
    assert "bogus" in resp.content["error"]

    # MemdError -> 400
    svc.fail = MemdError("bad scope")
    resp = asyncio.run(server.rpc(_FakeRequest(b'{"op":"stats"}', scope=admin_scope)))
    assert resp.status_code == 400
    assert resp.content == {"error": "bad scope"}

    # DataError/IntegrityError are scrubbed to class + SQLSTATE only (no secret detail leaked)
    err = psycopg_mod.errors.DataError("DETAIL: secret-value-leaked")
    err.sqlstate = "22P02"
    svc.fail = err
    resp = asyncio.run(server.rpc(_FakeRequest(b'{"op":"stats"}', scope=admin_scope)))
    assert resp.status_code == 400
    assert "secret-value-leaked" not in resp.content["error"]
    assert "DataError" in resp.content["error"]
    assert "22P02" in resp.content["error"]

    # QueryCanceled -> 504
    svc.fail = psycopg_mod.errors.QueryCanceled("timeout")
    resp = asyncio.run(server.rpc(_FakeRequest(b'{"op":"stats"}', scope=admin_scope)))
    assert resp.status_code == 504

    # Generic psycopg.Error -> 500 scrubbed
    svc.fail = psycopg_mod.Error("internal secret DSN")
    resp = asyncio.run(server.rpc(_FakeRequest(b'{"op":"stats"}', scope=admin_scope)))
    assert resp.status_code == 500
    assert "internal secret DSN" not in resp.content["error"]
    assert "Error" in resp.content["error"]

    # Success -> 200 with security headers
    svc.fail = None
    resp = asyncio.run(server.rpc(_FakeRequest(b'{"op":"stats"}', scope=admin_scope)))
    assert resp.status_code == 200
    assert resp.content == {"result": {"memories": 3}}
    assert resp.headers["X-Content-Type-Options"] == "nosniff"
    assert resp.headers["Cache-Control"] == "no-store"

    # starting state -> healthz 503
    server.state.memd = None
    resp = asyncio.run(server.healthz(_FakeRequest()))
    assert resp.status_code == 503


def test_authenticator_resolution_and_rejection_paths():
    from datetime import datetime, timedelta, timezone

    from memd.auth import Authenticator
    from memd.policy import BOOTSTRAP_ADMIN, Principal
    from tests.fake_store import FakeMemoryStore

    store = FakeMemoryStore()
    alice = asyncio.run(store.create_user(slug="alice", display_name="Alice", role="member"))
    asyncio.run(store.create_team(slug="core", display_name="Core"))
    asyncio.run(store.add_team_member(team_slug="core", user_slug="alice", role="editor"))
    asyncio.run(store.assign_project_owner(project_key="solo", owner_user_slug="alice"))
    asyncio.run(store.assign_project_owner(project_key="shared", team_slug="core"))
    raw, meta = asyncio.run(store.issue_token(user_slug="alice", label="cli", read_only=True))
    exp_raw, _ = asyncio.run(
        store.issue_token(user_slug="alice", expires_at=datetime.now(timezone.utc) - timedelta(seconds=5))
    )

    auth = Authenticator("bootstrap-secret", store_getter=lambda: store)
    assert asyncio.run(auth.resolve("bootstrap-secret")) is BOOTSTRAP_ADMIN
    assert asyncio.run(auth.resolve("")) is None
    assert asyncio.run(auth.resolve("wrong")) is None
    assert asyncio.run(auth.resolve("\ud800")) is None
    assert asyncio.run(Authenticator("", store_getter=lambda: store).resolve("\ud800")) is None
    assert asyncio.run(auth.resolve(exp_raw)) is None
    assert asyncio.run(Authenticator("bootstrap-secret", store_getter=lambda: None).resolve(raw)) is None

    principal = asyncio.run(auth.resolve(raw))
    assert isinstance(principal, Principal)
    assert principal.user_id == alice["id"]
    assert principal.slug == "alice"
    assert principal.instance_role == "member"
    assert principal.is_bootstrap is False
    assert principal.read_only is True
    assert dict(principal.team_roles) == {"core": "editor"}
    assert principal.owned_projects == frozenset({"solo"})
    assert dict(principal.team_projects) == {"shared": "core"}

    # Revoked token -> None
    asyncio.run(store.revoke_token(meta["id"]))
    assert asyncio.run(auth.resolve(raw)) is None

    # Deactivated user's active token -> None
    bob = asyncio.run(store.create_user(slug="bob", display_name="Bob", role="member"))
    bob_raw, _ = asyncio.run(store.issue_token(user_slug=bob["slug"]))
    assert asyncio.run(auth.resolve(bob_raw)) is not None
    asyncio.run(store.deactivate_user(bob["slug"]))
    assert asyncio.run(auth.resolve(bob_raw)) is None


def test_bearer_auth_scope_copy_and_store_errors(monkeypatch: pytest.MonkeyPatch):
    from memd.auth import Authenticator
    from memd.policy import BOOTSTRAP_ADMIN
    from tests.fake_store import FakeMemoryStore

    server, psycopg_mod = _load_server_module(monkeypatch)
    store = FakeMemoryStore()
    asyncio.run(store.create_user(slug="alice", display_name="Alice", role="member"))
    raw, meta = asyncio.run(store.issue_token(user_slug="alice"))
    auth = Authenticator("bootstrap-secret", store_getter=lambda: store)

    seen_scopes: list[tuple[str, Any]] = []

    async def inner(scope, receive, send):
        seen_scopes.append((scope["path"], scope.get("memd_principal")))
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"{}"})

    mw = server.BearerAuth(inner, "bootstrap-secret", authenticator=auth)

    def call(path: str, headers: list[tuple[bytes, bytes]]) -> tuple[int, dict[str, Any]]:
        orig_scope: dict[str, Any] = {"type": "http", "path": path, "headers": headers}
        sent = []

        async def send(msg):
            sent.append(msg)

        async def recv():
            return {"type": "http.request", "body": b"", "more_body": False}

        asyncio.run(mw(orig_scope, recv, send))
        return sent[0]["status"], orig_scope

    status, orig_h = call("/healthz", [])
    assert status == 200 and "memd_principal" not in orig_h

    status, orig_rpc = call("/api/rpc", [(b"Authorization", f"Bearer {raw}".encode())])
    assert status == 200 and "memd_principal" not in orig_rpc

    status, orig_mcp = call("/mcp", [(b"Authorization", b"Bearer bootstrap-secret")])
    assert status == 200 and "memd_principal" not in orig_mcp

    assert seen_scopes[0] == ("/healthz", None)
    assert seen_scopes[1][0] == "/api/rpc" and seen_scopes[1][1].slug == "alice"
    assert seen_scopes[2] == ("/mcp", BOOTSTRAP_ADMIN)

    # Revoked token -> 401
    asyncio.run(store.revoke_token(meta["id"]))
    assert call("/api/rpc", [(b"Authorization", f"Bearer {raw}".encode())])[0] == 401

    # DB errors fail closed with 503 + _AUTH_HEADERS; invalid token record -> 401
    class _FailingAuth:
        def __init__(self, exc):
            self.exc = exc

        async def resolve(self, _raw):
            raise self.exc

    mw_db = server.BearerAuth(inner, "s", authenticator=_FailingAuth(psycopg_mod.Error("secret DSN")))
    sent = []

    async def _send(msg):
        sent.append(msg)

    async def _recv():
        return {"type": "http.request", "body": b"", "more_body": False}

    asyncio.run(mw_db({"type": "http", "path": "/api/rpc", "headers": [(b"authorization", b"Bearer memd_x")]}, _recv, _send))
    assert sent[0]["status"] == 503

    sent.clear()
    mw_bad = server.BearerAuth(inner, "s", authenticator=_FailingAuth(MemdError("bad token row")))
    asyncio.run(mw_bad({"type": "http", "path": "/api/rpc", "headers": [(b"authorization", b"Bearer memd_x")]}, _recv, _send))
    assert sent[0]["status"] == 401


def test_with_principal_whoami_and_mcp_fail_closed(monkeypatch: pytest.MonkeyPatch):
    from memd.policy import BOOTSTRAP_ADMIN, Principal
    from tests.fake_store import FakeMemoryStore

    server, _ = _load_server_module(monkeypatch)
    memd_mod = importlib.import_module("memd.service")
    store = FakeMemoryStore()
    principal = Principal(
        user_id="uid-alice",
        slug="alice",
        instance_role="member",
        read_only=True,
        team_roles={"core": "editor"},
        owned_projects=frozenset({"solo"}),
        team_projects={"shared": "core"},
    )
    base = memd_mod.Memd(types.SimpleNamespace(), object(), object(), store=store)
    assert base.principal is BOOTSTRAP_ADMIN
    bound = base.with_principal(principal)
    assert bound is not base
    assert set(bound.__dict__) == set(base.__dict__)
    assert bound.s is base.s and bound.pool is base.pool and bound.embedder is base.embedder
    assert bound.store is base.store and bound._key_memo is base._key_memo
    assert bound.principal is principal and base.principal is BOOTSTRAP_ADMIN

    # /api/rpc whoami for member and BOOTSTRAP_ADMIN (+ unknown arg 400)
    server.state.memd = base
    resp = asyncio.run(server.rpc(_FakeRequest(b'{"op":"whoami"}', scope={"memd_principal": principal})))
    assert resp.status_code == 200
    assert resp.content["result"] == {
        "user_id": "uid-alice",
        "slug": "alice",
        "instance_role": "member",
        "is_bootstrap": False,
        "read_only": True,
        "team_roles": {"core": "editor"},
        "owned_projects": ["solo"],
        "team_projects": {"shared": "core"},
    }
    resp_boot = asyncio.run(server.rpc(_FakeRequest(b'{"op":"whoami"}', scope={"memd_principal": BOOTSTRAP_ADMIN})))
    assert resp_boot.status_code == 200 and resp_boot.content["result"]["is_bootstrap"] is True
    assert asyncio.run(
        server.rpc(_FakeRequest(b'{"op":"whoami","args":{"x":1}}', scope={"memd_principal": principal}))
    ).status_code == 400

    # /mcp tool call fails closed when principal is missing/invalid, succeeds when present
    captured: list[Principal] = []

    class _SpyMemd:
        def with_principal(self, p: Principal):
            captured.append(p)
            return self

        async def get(self, name: str, scope: str | None = None):
            return {"name": name, "scope": scope}

    server.state.memd = _SpyMemd()
    with pytest.raises(Exception, match="unauthorized"):
        asyncio.run(server.memd_get("fact", scope="global", ctx=None))
    bad_ctx = types.SimpleNamespace(
        request_context=types.SimpleNamespace(request=types.SimpleNamespace(scope={"memd_principal": "not-a-principal"}))
    )
    with pytest.raises(Exception, match="unauthorized"):
        asyncio.run(server.memd_get("fact", scope="global", ctx=bad_ctx))

    fake_ctx = types.SimpleNamespace(
        request_context=types.SimpleNamespace(request=types.SimpleNamespace(scope={"memd_principal": principal}))
    )
    assert asyncio.run(server.memd_get("fact", scope="global", ctx=fake_ctx)) == {"name": "fact", "scope": "global"}
    assert captured == [principal]


def test_all_mcp_tools_forward_ctx():
    import ast
    from pathlib import Path

    tree = ast.parse(Path("memd/server.py").read_text(encoding="utf-8"))
    tools = [
        node
        for node in tree.body
        if isinstance(node, ast.AsyncFunctionDef)
        and any(
            isinstance(dec, ast.Call)
            and isinstance(dec.func, ast.Attribute)
            and dec.func.attr == "tool"
            for dec in node.decorator_list
        )
    ]
    assert len(tools) >= 16
    for fn in tools:
        assert any(a.arg == "ctx" for a in fn.args.args), f"{fn.name} missing ctx param"
        calls = [
            n
            for n in ast.walk(fn)
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == "_call_tool"
        ]
        assert calls, f"{fn.name} does not call _call_tool"
        for c in calls:
            assert any(kw.arg == "_ctx" for kw in c.keywords), f"{fn.name} omits _ctx=ctx"


def test_admin_team_token_and_project_rpc_ops(monkeypatch: pytest.MonkeyPatch):
    from memd.policy import BOOTSTRAP_ADMIN, Principal
    from memd_ui import app as ui_app
    from tests.fake_store import FakeMemoryStore

    server, _ = _load_server_module(monkeypatch)
    memd_mod = importlib.import_module("memd.service")
    store = FakeMemoryStore()
    server.state.memd = memd_mod.Memd(types.SimpleNamespace(), object(), object(), store=store)

    def call_rpc(op: str, args: dict[str, Any] | None, principal: Principal):
        body = json.dumps({"op": op, "args": args or {}}).encode("utf-8")
        return asyncio.run(server.rpc(_FakeRequest(body, scope={"memd_principal": principal})))

    # 1. Admin creates users, team, tokens, and assigns project
    assert call_rpc("user_create", {"slug": "alice", "display_name": "Alice", "role": "member"}, BOOTSTRAP_ADMIN).status_code == 200
    assert call_rpc("user_create", {"slug": "bob", "display_name": "Bob", "role": "member"}, BOOTSTRAP_ADMIN).status_code == 200
    assert call_rpc("user_list", {}, BOOTSTRAP_ADMIN).status_code == 200
    assert call_rpc("team_create", {"slug": "core", "display_name": "Core"}, BOOTSTRAP_ADMIN).status_code == 200
    assert call_rpc("team_list", {}, BOOTSTRAP_ADMIN).status_code == 200
    assert call_rpc("team_add_member", {"team_slug": "core", "user_slug": "alice", "role": "owner"}, BOOTSTRAP_ADMIN).status_code == 200

    tok_resp = call_rpc("token_issue", {"user_slug": "alice", "label": "cli", "read_only": False}, BOOTSTRAP_ADMIN)
    assert tok_resp.status_code == 200
    assert tok_resp.content["result"]["token"].startswith("memd_")
    assert "token_hash" not in tok_resp.content["result"]["token_info"]
    alice_tok_id = tok_resp.content["result"]["token_info"]["id"]

    bob_tok_resp = call_rpc("token_issue", {"user_slug": "bob", "label": "dev"}, BOOTSTRAP_ADMIN)
    assert bob_tok_resp.status_code == 200
    bob_tok_id = bob_tok_resp.content["result"]["token_info"]["id"]

    assign_resp = call_rpc("project_assign", {"project_key": "app", "team_slug": "core"}, BOOTSTRAP_ADMIN)
    assert assign_resp.status_code == 200
    assert assign_resp.content["result"] == {"project_key": "app", "owner_user_slug": None, "team_slug": "core"}

    # 2. Non-admin member: denied admin ops, allowed self token list/revoke only
    alice_p = Principal(user_id="u-a", slug="alice", instance_role="member", team_roles={"core": "owner"})
    bob_p = Principal(user_id="u-b", slug="bob", instance_role="member", team_roles={"core": "editor"})
    ro_admin_p = Principal(user_id="u-r", slug="root", instance_role="admin", read_only=True)

    for op, args in (
        ("user_create", {"slug": "eve"}),
        ("user_list", {}),
        ("user_deactivate", {"user": "bob"}),
        ("team_create", {"slug": "x"}),
        ("team_list", {}),
        ("token_issue", {"user_slug": "alice"}),
        ("project_assign", {"project_key": "app", "team_slug": "core"}),
    ):
        assert call_rpc(op, args, alice_p).status_code == 400
        if op not in ("user_list", "team_list"):
            assert call_rpc(op, args, ro_admin_p).status_code == 400

    # Alice can list her own tokens, cannot list/revoke bob's tokens
    own_list = call_rpc("token_list", {}, alice_p)
    assert own_list.status_code == 200
    assert [t["user_slug"] for t in own_list.content["result"]] == ["alice"]
    assert call_rpc("token_list", {"user_slug": "bob"}, alice_p).status_code == 400
    assert call_rpc("token_revoke", {"token_id": bob_tok_id, "user_slug": "bob"}, alice_p).status_code == 400
    assert call_rpc("token_revoke", {"token_id": bob_tok_id}, alice_p).content["result"]["revoked"] is False

    # Alice (team owner) can manage core membership; denied on other team, and bob (editor) / read_only owner denied
    ro_owner_p = Principal(user_id="u-a", slug="alice", instance_role="member", read_only=True, team_roles={"core": "owner"})
    assert call_rpc("team_add_member", {"team_slug": "core", "user_slug": "bob", "role": "viewer"}, alice_p).status_code == 200
    assert call_rpc("team_remove_member", {"team_slug": "core", "user_slug": "bob"}, alice_p).status_code == 200
    assert call_rpc("team_add_member", {"team_slug": "other", "user_slug": "bob", "role": "viewer"}, alice_p).status_code == 400
    assert call_rpc("team_remove_member", {"team_slug": "other", "user_slug": "bob"}, alice_p).status_code == 400
    assert call_rpc("team_add_member", {"team_slug": "core", "user_slug": "bob", "role": "viewer"}, ro_owner_p).status_code == 400
    assert call_rpc("team_remove_member", {"team_slug": "core", "user_slug": "bob"}, ro_owner_p).status_code == 400
    assert call_rpc("team_add_member", {"team_slug": "core", "user_slug": "bob", "role": "viewer"}, bob_p).status_code == 400
    assert call_rpc("team_remove_member", {"team_slug": "core", "user_slug": "bob"}, bob_p).status_code == 400
    assert call_rpc("team_add_member", {"team_slug": ["core"], "user_slug": "bob"}, alice_p).status_code == 400

    # read_only admin can still read list ops; non-admin with slug=None denied token ops
    assert call_rpc("user_list", {}, ro_admin_p).status_code == 200
    assert call_rpc("team_list", {}, ro_admin_p).status_code == 200
    assert call_rpc("token_list", {}, ro_admin_p).status_code == 200
    no_slug_p = Principal(user_id="u-0", slug=None, instance_role="member")
    assert call_rpc("token_list", {}, no_slug_p).status_code == 400
    assert call_rpc("token_revoke", {"token_id": bob_tok_id}, no_slug_p).status_code == 400

    # Non-bool flags and invalid expires_at rejected with 400
    assert call_rpc("user_list", {"include_inactive": 1}, BOOTSTRAP_ADMIN).status_code == 400
    assert call_rpc("token_list", {"include_revoked": "yes"}, BOOTSTRAP_ADMIN).status_code == 400
    assert call_rpc("token_issue", {"user_slug": "alice", "read_only": "true"}, BOOTSTRAP_ADMIN).status_code == 400
    assert call_rpc("token_issue", {"user_slug": "alice", "expires_at": "2027-01-01"}, BOOTSTRAP_ADMIN).status_code == 400
    assert call_rpc("token_issue", {"user_slug": "alice", "expires_at": "2027-01-01T00:00:00Z"}, BOOTSTRAP_ADMIN).status_code == 200

    # Alice can revoke her own token; read_only token cannot revoke
    ro_alice_p = Principal(user_id="u-a", slug="alice", instance_role="member", read_only=True)
    assert call_rpc("token_revoke", {"token_id": alice_tok_id}, ro_alice_p).status_code == 400
    assert call_rpc("token_revoke", {"token_id": alice_tok_id}, alice_p).content["result"]["revoked"] is True

    # Assign project to user, deactivate user & clear project ownership
    assert call_rpc("project_assign", {"project_key": "app", "owner_user_slug": "bob"}, BOOTSTRAP_ADMIN).content["result"]["owner_user_slug"] == "bob"
    assert call_rpc("user_deactivate", {"user": "bob"}, BOOTSTRAP_ADMIN).content["result"]["active"] is False
    assert call_rpc("project_assign", {"project_key": "app"}, BOOTSTRAP_ADMIN).content["result"]["team_slug"] is None

    # memd_ui stays strictly read-only
    admin_ops = {
        "user_create", "user_list", "user_deactivate", "team_create", "team_list",
        "team_add_member", "team_remove_member", "token_issue", "token_list",
        "token_revoke", "project_assign",
    }
    assert admin_ops.isdisjoint(ui_app.READ_ONLY_OPS)
