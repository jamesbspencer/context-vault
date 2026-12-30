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
    def __init__(self, body: bytes = b"{}", headers: list[tuple[str, str]] | None = None, chunk_size: int = 0):
        self._body = body
        self._chunk_size = chunk_size
        self.headers = _FakeHeaders(headers or [])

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

    # Raw non-UTF-8 Authorization header fails closed with 401
    status, _ = call("/api/rpc", [(b"authorization", b"\xff")])
    assert status == 401

    # Valid single mixed-case Authorization header passes through
    status, _ = call("/api/rpc", [(b"Authorization", b"Bearer secret-token")])
    assert status == 200
    assert called == ["/healthz", "/api/rpc"]


def test_rpc_status_codes_and_error_scrubbing(monkeypatch: pytest.MonkeyPatch):
    server, psycopg_mod = _load_server_module(monkeypatch)

    class _FakeMemd:
        def __init__(self):
            self.fail: BaseException | None = None

        async def stats(self):
            if self.fail:
                raise self.fail
            return {"memories": 3}

    svc = _FakeMemd()
    server.state.memd = svc

    # healthz ok / starting
    resp = asyncio.run(server.healthz(_FakeRequest()))
    assert resp.status_code == 200
    assert resp.content["status"] == "ok"

    # Duplicate Content-Length -> 400
    resp = asyncio.run(
        server.rpc(_FakeRequest(b'{"op":"stats"}', headers=[("content-length", "14"), ("content-length", "14")]))
    )
    assert resp.status_code == 400
    assert "duplicate Content-Length" in resp.content["error"]

    # Invalid Content-Length -> 400
    resp = asyncio.run(server.rpc(_FakeRequest(b'{"op":"stats"}', headers=[("content-length", "abc")])))
    assert resp.status_code == 400

    # Oversized Content-Length -> 413
    resp = asyncio.run(
        server.rpc(_FakeRequest(b"{}", headers=[("content-length", str(server.MAX_RPC_BODY_BYTES + 1))]))
    )
    assert resp.status_code == 413

    # Streaming body exceeding MAX_RPC_BODY_BYTES without Content-Length -> 413
    big_body = b"x" * (server.MAX_RPC_BODY_BYTES + 10)
    resp = asyncio.run(server.rpc(_FakeRequest(big_body, chunk_size=65536)))
    assert resp.status_code == 413

    # Non-dict JSON body -> 400
    resp = asyncio.run(server.rpc(_FakeRequest(b'["stats"]')))
    assert resp.status_code == 400

    # Unknown op -> 404
    resp = asyncio.run(server.rpc(_FakeRequest(b'{"op":"drop_database"}')))
    assert resp.status_code == 404

    # Unknown argument -> 400
    resp = asyncio.run(server.rpc(_FakeRequest(b'{"op":"stats","args":{"bogus":1}}')))
    assert resp.status_code == 400
    assert "bogus" in resp.content["error"]

    # MemdError -> 400
    svc.fail = MemdError("bad scope")
    resp = asyncio.run(server.rpc(_FakeRequest(b'{"op":"stats"}')))
    assert resp.status_code == 400
    assert resp.content == {"error": "bad scope"}

    # DataError/IntegrityError are scrubbed to class + SQLSTATE only (no secret detail leaked)
    err = psycopg_mod.errors.DataError("DETAIL: secret-value-leaked")
    err.sqlstate = "22P02"
    svc.fail = err
    resp = asyncio.run(server.rpc(_FakeRequest(b'{"op":"stats"}')))
    assert resp.status_code == 400
    assert "secret-value-leaked" not in resp.content["error"]
    assert "DataError" in resp.content["error"]
    assert "22P02" in resp.content["error"]

    # QueryCanceled -> 504
    svc.fail = psycopg_mod.errors.QueryCanceled("timeout")
    resp = asyncio.run(server.rpc(_FakeRequest(b'{"op":"stats"}')))
    assert resp.status_code == 504

    # Generic psycopg.Error -> 500 scrubbed
    svc.fail = psycopg_mod.Error("internal secret DSN")
    resp = asyncio.run(server.rpc(_FakeRequest(b'{"op":"stats"}')))
    assert resp.status_code == 500
    assert "internal secret DSN" not in resp.content["error"]
    assert "Error" in resp.content["error"]

    # Success -> 200 with security headers
    svc.fail = None
    resp = asyncio.run(server.rpc(_FakeRequest(b'{"op":"stats"}')))
    assert resp.status_code == 200
    assert resp.content == {"result": {"memories": 3}}
    assert resp.headers["X-Content-Type-Options"] == "nosniff"
    assert resp.headers["Cache-Control"] == "no-store"

    # starting state -> healthz 503
    server.state.memd = None
    resp = asyncio.run(server.healthz(_FakeRequest()))
    assert resp.status_code == 503
