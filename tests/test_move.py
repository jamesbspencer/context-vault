"""Unit tests for Memd.move() (atomic re-scope and rename) and server wiring."""

from __future__ import annotations

import ast
import asyncio
import importlib
import sys
import types
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path

import pytest

SERVER_PATH = Path(__file__).resolve().parent.parent / "memd" / "server.py"


class _FakeUniqueViolation(Exception):
    pass


def _load_service_module(monkeypatch: pytest.MonkeyPatch):
    """Import memd.service with minimal stubs for DB/MCP packages absent on CI host."""
    missing = []
    for mod in ("anyio", "numpy", "httpx", "psycopg", "psycopg_pool", "mcp"):
        try:
            importlib.import_module(mod)
        except ImportError:
            missing.append(mod)

    if missing:
        for name in ("anyio", "numpy", "httpx"):
            if name in missing:
                monkeypatch.setitem(sys.modules, name, types.ModuleType(name))
        if "psycopg" in missing:
            psycopg_mod = types.ModuleType("psycopg")
            psycopg_mod.__path__ = []
            errors_mod = types.ModuleType("psycopg.errors")
            errors_mod.UniqueViolation = _FakeUniqueViolation
            conninfo_mod = types.ModuleType("psycopg.conninfo")
            conninfo_mod.make_conninfo = lambda **kw: ""
            psycopg_mod.errors = errors_mod
            psycopg_mod.conninfo = conninfo_mod
            monkeypatch.setitem(sys.modules, "psycopg", psycopg_mod)
            monkeypatch.setitem(sys.modules, "psycopg.errors", errors_mod)
            monkeypatch.setitem(sys.modules, "psycopg.conninfo", conninfo_mod)
        if "psycopg_pool" in missing:
            pool_mod = types.ModuleType("psycopg_pool")
            pool_mod.AsyncConnectionPool = object
            monkeypatch.setitem(sys.modules, "psycopg_pool", pool_mod)
        if "mcp" in missing:
            mcp_mod = types.ModuleType("mcp")
            srv_mod = types.ModuleType("mcp.server")
            mcpsrv_mod = types.ModuleType("mcp.server.mcpserver")
            exc_mod = types.ModuleType("mcp.server.mcpserver.exceptions")
            exc_mod.ToolError = type("ToolError", (Exception,), {})
            monkeypatch.setitem(sys.modules, "mcp", mcp_mod)
            monkeypatch.setitem(sys.modules, "mcp.server", srv_mod)
            monkeypatch.setitem(sys.modules, "mcp.server.mcpserver", mcpsrv_mod)
            monkeypatch.setitem(sys.modules, "mcp.server.mcpserver.exceptions", exc_mod)
        # Drop cached service/ingest/config modules so reload binds to our stubbed modules cleanly
        for cached in ("memd.service", "memd.ingest", "memd.config"):
            if cached in sys.modules:
                monkeypatch.delitem(sys.modules, cached)
        svc_mod = importlib.import_module("memd.service")
        # Ensure modules are removed after the test if we had to stub their dependencies
        monkeypatch.delitem(sys.modules, "memd.service", raising=False)
        monkeypatch.delitem(sys.modules, "memd.ingest", raising=False)
        monkeypatch.delitem(sys.modules, "memd.config", raising=False)
        return svc_mod

    return importlib.import_module("memd.service")


class _FakeCursor:
    def __init__(self, one=None, many=None):
        self._one = one
        self._many = many if many is not None else []

    async def fetchone(self):
        return self._one

    async def fetchall(self):
        return self._many


class _FakeConn:
    def __init__(
        self,
        *,
        rows: list[dict],
        conflict: dict | None = None,
        incoming: list[dict] | None = None,
        raise_unique_on_update: bool = False,
        unique_exc_cls=None,
    ):
        self.rows = rows
        self.conflict = conflict
        self.incoming = incoming or []
        self.raise_unique_on_update = raise_unique_on_update
        self.unique_exc_cls = unique_exc_cls or _FakeUniqueViolation
        self.queries: list[tuple[str, tuple]] = []

    @asynccontextmanager
    async def transaction(self):
        yield

    async def execute(self, sql: str, params=()):
        self.queries.append((sql, tuple(params)))
        if sql.startswith("SELECT ") and "FROM memories WHERE name = %s AND scope = %s" in sql:
            matches = [r for r in self.rows if r["name"] == params[0] and r["scope"] == params[1]]
            return _FakeCursor(one=matches[0] if matches else None)
        if sql.startswith("SELECT ") and "FROM memories WHERE name = %s ORDER BY scope" in sql:
            matches = [r for r in self.rows if r["name"] == params[0]]
            return _FakeCursor(many=matches)
        if sql.startswith("SELECT status::text AS status FROM memories WHERE scope = %s AND name = %s"):
            return _FakeCursor(one=self.conflict)
        if sql.startswith("INSERT INTO memory_history"):
            return _FakeCursor()
        if sql.startswith("UPDATE memories SET scope = %s, name = %s"):
            if self.raise_unique_on_update:
                raise self.unique_exc_cls("duplicate key")
            base = dict(self.rows[0])
            base["scope"], base["name"] = params[0], params[1]
            return _FakeCursor(one=base)
        if "FROM links l JOIN memories m ON m.id = l.src_id" in sql:
            return _FakeCursor(many=self.incoming)
        if sql.startswith(("DELETE FROM links", "SELECT id FROM memories WHERE name = %s", "INSERT INTO links")):
            return _FakeCursor()
        raise AssertionError(f"Unexpected SQL: {sql}")


class _FakePool:
    def __init__(self, conn: _FakeConn):
        self._conn = conn

    @asynccontextmanager
    async def connection(self):
        yield self._conn


def _sample_row(scope="project:alpha", name="old-note", body="See [[other]] and [[---]].", mem_id="id-1"):
    now = datetime(2026, 12, 13, 0, 0, tzinfo=timezone.utc)
    return {
        "id": mem_id,
        "name": name,
        "type": "project",
        "description": "desc",
        "body": body,
        "scope": scope,
        "status": "active",
        "source": "mcp",
        "created_at": now,
        "updated_at": now,
        "access_count": 1,
    }


def _make_svc(svc_mod, conn: _FakeConn):
    svc = object.__new__(svc_mod.Memd)
    svc.pool = _FakePool(conn)
    return svc


def test_move_and_rename_relinks_and_reports_affected_backlinks(monkeypatch):
    svc_mod = _load_service_module(monkeypatch)
    row = _sample_row(scope="global", name="shared-tip", body="Links [[peer]] and [[---]].")
    incoming = [
        {"id": "id-a", "scope": "project:a", "name": "caller-a", "body": "Uses [[shared-tip]]"},
        {"id": "id-b", "scope": "project:b", "name": "caller-b", "body": "Uses [[shared-tip]]"},
    ]
    conn = _FakeConn(rows=[row], incoming=incoming)
    svc = _make_svc(svc_mod, conn)

    out = asyncio.run(
        svc.move("shared-tip", "scope to project b", from_scope="global", to_scope="project:b", new_name="b-tip")
    )

    assert out["status"] == "moved"
    assert out["from"] == {"scope": "global", "name": "shared-tip"}
    assert out["memory"]["scope"] == "project:b"
    assert out["memory"]["name"] == "b-tip"
    assert out["affected_backlinks"] == ["project:a/caller-a", "project:b/caller-b"]

    # Verify FOR NO KEY UPDATE (never FOR UPDATE)
    lock_queries = [sql for sql, _ in conn.queries if "FOR NO KEY UPDATE" in sql]
    assert len(lock_queries) == 1
    assert not any("FOR UPDATE" in sql for sql, _ in conn.queries)

    # Verify cross-scope caller-a was re-linked, while in-scope caller-b was not deleted/re-linked
    delete_link_srcs = [params[0] for sql, params in conn.queries if sql.startswith("DELETE FROM links")]
    assert delete_link_srcs == ["id-1", "id-a"]


def test_move_widening_to_global_without_rename_has_no_affected_backlinks(monkeypatch):
    svc_mod = _load_service_module(monkeypatch)
    row = _sample_row(scope="project:a", name="tip")
    incoming = [{"id": "id-a", "scope": "project:a", "name": "caller-a", "body": "See [[tip]]"}]
    conn = _FakeConn(rows=[row], incoming=incoming)
    svc = _make_svc(svc_mod, conn)

    out = asyncio.run(svc.move("tip", "promote to global", from_scope="project:a", to_scope="global"))
    assert out["status"] == "moved"
    assert "affected_backlinks" not in out


def test_move_validation_and_secret_guard(monkeypatch):
    svc_mod = _load_service_module(monkeypatch)
    conn = _FakeConn(rows=[_sample_row()])
    svc = _make_svc(svc_mod, conn)

    with pytest.raises(svc_mod.MemdError, match="name is required"):
        asyncio.run(svc.move("  ", "reason", to_scope="global"))
    with pytest.raises(svc_mod.MemdError, match="letters or digits"):
        asyncio.run(svc.move("---", "reason", to_scope="global"))
    with pytest.raises(svc_mod.MemdError, match="reason is required"):
        asyncio.run(svc.move("old-note", "  ", to_scope="global"))
    with pytest.raises(svc_mod.MemdError, match="provide to_scope and/or new_name"):
        asyncio.run(svc.move("old-note", "reason"))
    with pytest.raises(svc_mod.MemdError, match="looks like it contains a secret"):
        asyncio.run(svc.move("old-note", "password=supersecretvalue123", to_scope="global"))
    with pytest.raises(svc_mod.MemdError, match="looks like it contains a secret"):
        asyncio.run(svc.move("old-note", "move", to_scope="project:ghp_" + "a" * 36))
    with pytest.raises(svc_mod.MemdError, match="looks like it contains a secret"):
        asyncio.run(svc.move("old-note", "rename", new_name="ghp_" + "a" * 36))
    # None of the failed validations should touch the database
    assert conn.queries == []


def test_move_noop_ambiguity_and_conflicts(monkeypatch):
    svc_mod = _load_service_module(monkeypatch)

    # No-op rename
    conn = _FakeConn(rows=[_sample_row(scope="global", name="foo")])
    svc = _make_svc(svc_mod, conn)
    with pytest.raises(svc_mod.MemdError, match="no change: 'foo' is already at global/foo"):
        asyncio.run(svc.move("foo", "cleanup", new_name="Foo"))

    # Ambiguous from_scope error references from_scope (not scope)
    conn_ambig = _FakeConn(rows=[_sample_row(scope="global", name="dup"), _sample_row(scope="project:a", name="dup")])
    svc_ambig = _make_svc(svc_mod, conn_ambig)
    with pytest.raises(svc_mod.MemdError, match="pass from_scope"):
        asyncio.run(svc_ambig.move("dup", "rename", new_name="dup-2"))

    # Conflict with archived memory mentions archived status
    conn_arch = _FakeConn(rows=[_sample_row(scope="global", name="foo")], conflict={"status": "archived"})
    svc_arch = _make_svc(svc_mod, conn_arch)
    with pytest.raises(svc_mod.MemdError, match=r"\(status: archived\)"):
        asyncio.run(svc_arch.move("foo", "rename", new_name="bar"))

    # Concurrent UniqueViolation race translates to MemdError
    unique_cls = svc_mod.psycopg.errors.UniqueViolation
    conn_race = _FakeConn(
        rows=[_sample_row(scope="global", name="foo")],
        raise_unique_on_update=True,
        unique_exc_cls=unique_cls,
    )
    svc_race = _make_svc(svc_mod, conn_race)
    with pytest.raises(svc_mod.MemdError, match="already exists in scope global"):
        asyncio.run(svc_race.move("foo", "rename", new_name="bar"))


def test_server_wires_memd_move_tool_and_rpc_op():
    tree = ast.parse(SERVER_PATH.read_text(encoding="utf-8"))
    move_fn = next(
        n for n in ast.walk(tree) if isinstance(n, ast.AsyncFunctionDef) and n.name == "memd_move"
    )
    params = [a.arg for a in move_fn.args.args]
    assert params == ["name", "reason", "from_scope", "to_scope", "new_name"]

    rpc_ops_node = next(
        n.value
        for n in tree.body
        if isinstance(n, ast.Assign)
        and any(isinstance(t, ast.Name) and t.id == "RPC_OPS" for t in n.targets)
    )
    assert isinstance(rpc_ops_node, ast.Dict)
    keys = {k.value for k in rpc_ops_node.keys if isinstance(k, ast.Constant)}
    assert "move" in keys
