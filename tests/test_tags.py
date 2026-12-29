"""Unit tests for memory tags (migration, normalization, service CRUD/filter, server & CLI wiring)."""

from __future__ import annotations

import ast
import asyncio
import importlib
import importlib.util
import sys
import types
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SERVER_PATH = ROOT / "memd" / "server.py"
CLI_PATH = ROOT / "cli" / "memd_cli.py"
MIGRATION_PATH = ROOT / "memd" / "migrations" / "007_memory_tags.sql"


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
            errors_mod.UniqueViolation = type("UniqueViolation", (Exception,), {})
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
        for cached in ("memd.service", "memd.ingest", "memd.config"):
            if cached in sys.modules:
                monkeypatch.delitem(sys.modules, cached)
        svc_mod = importlib.import_module("memd.service")
        monkeypatch.delitem(sys.modules, "memd.service", raising=False)
        monkeypatch.delitem(sys.modules, "memd.ingest", raising=False)
        monkeypatch.delitem(sys.modules, "memd.config", raising=False)
        return svc_mod

    return importlib.import_module("memd.service")


def _load_cli():
    spec = importlib.util.spec_from_file_location("memd_cli_tags", CLI_PATH)
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)
    return mod


class _FakeCursor:
    def __init__(self, one=None, many=None):
        self._one = one
        self._many = many if many is not None else []

    async def fetchone(self):
        return self._one

    async def fetchall(self):
        return self._many


class _FakeConn:
    def __init__(self, rows: list[dict], history_row: dict | None = None):
        self.rows = rows
        self.history_row = history_row
        self.queries: list[tuple[str, tuple]] = []

    @asynccontextmanager
    async def transaction(self):
        yield

    async def execute(self, sql: str, params=()):
        self.queries.append((sql, tuple(params)))
        if "SELECT status::text AS status FROM memories WHERE name=%s AND scope=%s" in sql:
            return _FakeCursor(one=None)
        if "INSERT INTO memories" in sql and "RETURNING" in sql:
            row = {
                "id": "mem-1",
                "name": params[0],
                "scope": params[1],
                "type": params[2],
                "description": params[3],
                "body": params[4],
                "status": "active",
                "source": params[5],
                "tags": list(params[6]),
                "created_at": datetime(2026, 12, 29, tzinfo=timezone.utc),
                "updated_at": datetime(2026, 12, 29, tzinfo=timezone.utc),
                "access_count": 0,
                "last_accessed_at": None,
            }
            self.rows.append(row)
            return _FakeCursor(one=row)
        if "FROM memories WHERE name = %s AND scope = %s" in sql:
            matches = [r for r in self.rows if r["name"] == params[0] and r["scope"] == params[1]]
            return _FakeCursor(one=matches[0] if matches else None)
        if "UPDATE memories SET description=%s" in sql and "RETURNING" in sql:
            updated = {
                **self.rows[0],
                "description": params[0],
                "body": params[1],
                "tags": list(params[4]),
            }
            self.rows[0] = updated
            return _FakeCursor(one=updated)
        if "SELECT snapshot FROM memory_history" in sql:
            return _FakeCursor(one=self.history_row)
        if "FROM memories WHERE" in sql and "ORDER BY scope, type, name" in sql:
            return _FakeCursor(many=self.rows)
        if "ORDER BY embedding <=> %s LIMIT" in sql or "ORDER BY c.embedding <=> %s LIMIT" in sql:
            return _FakeCursor(many=[])
        if "ts_rank_cd" in sql:
            return _FakeCursor(many=[])
        return _FakeCursor()


class _FakePool:
    def __init__(self, conn: _FakeConn):
        self._conn = conn

    @asynccontextmanager
    async def connection(self):
        yield self._conn


def _make_service(svc_mod, conn: _FakeConn):
    settings = types.SimpleNamespace(dedup_threshold=0.92)
    svc = svc_mod.Memd(settings, _FakePool(conn), embedder=object())

    async def _fake_embed_passages(texts):
        return [[0.1] * 4 for _ in texts]

    async def _fake_embed_query(text):
        return [0.1] * 4

    svc._embed_passages = _fake_embed_passages
    svc._embed_query = _fake_embed_query
    return svc


def test_migration_007_adds_tags_column_and_gin_index():
    sql = MIGRATION_PATH.read_text(encoding="utf-8")
    assert "ALTER TABLE memories ADD COLUMN tags text[] NOT NULL DEFAULT '{}';" in sql
    assert "CREATE INDEX memories_tags_gin ON memories USING gin (tags);" in sql


def test_normalize_tags_and_filter(monkeypatch: pytest.MonkeyPatch):
    svc_mod = _load_service_module(monkeypatch)
    assert svc_mod.normalize_tags(None) is None
    assert svc_mod.normalize_tags([]) == []
    assert svc_mod.normalize_tags(["K8s", " CI / CD ", "k8s", "python_3"]) == ["k8s", "ci-cd", "python-3"]
    assert len(svc_mod.normalize_tags(["a" * 100])[0]) == svc_mod.MAX_TAG_LEN

    for bad in ("not-a-list", [123], ["---"], [f"tag-{i}" for i in range(svc_mod.MAX_TAGS + 1)]):
        with pytest.raises(svc_mod.MemdError):
            svc_mod.normalize_tags(bad)

    assert svc_mod._tag_filter(None, "any") == ("", [])
    assert svc_mod._tag_filter([], "all") == ("", [])
    assert svc_mod._tag_filter(["K8s", "Ops"], "any") == ("tags && %s::text[]", [["k8s", "ops"]])
    assert svc_mod._tag_filter(["K8s", "Ops"], "all", "d.tags") == ("d.tags @> %s::text[]", [["k8s", "ops"]])
    with pytest.raises(svc_mod.MemdError):
        svc_mod._tag_filter(["k8s"], "xor")


def test_save_update_restore_and_secret_guard(monkeypatch: pytest.MonkeyPatch):
    svc_mod = _load_service_module(monkeypatch)
    conn = _FakeConn(rows=[])
    svc = _make_service(svc_mod, conn)

    saved = asyncio.run(
        svc.save(
            "deploy-notes",
            "project",
            "Deployment notes",
            "Run migrations first.",
            "project:demo",
            tags=["Deploy", "K8s", "deploy"],
            force=True,
        )
    )
    assert saved["memory"]["tags"] == ["deploy", "k8s"]

    with pytest.raises(svc_mod.MemdError, match="secret"):
        asyncio.run(
            svc.save(
                "bad-tag",
                "reference",
                "Bad tag",
                "Body text.",
                "global",
                tags=["ghp_1234567890abcdefghijklmnopqrstuvwxyz"],
                force=True,
            )
        )

    # tags=None preserves existing tags
    upd_keep = asyncio.run(svc.update("deploy-notes", scope="project:demo", description="Updated", reason="tweak"))
    assert upd_keep["memory"]["tags"] == ["deploy", "k8s"]

    # Snapshot captured prior tags
    hist_inserts = [q for q in conn.queries if "INSERT INTO memory_history" in q[0]]
    assert '"tags": ["deploy", "k8s"]' in hist_inserts[-1][1][1]

    # tags=[] clears existing tags
    upd_clear = asyncio.run(svc.update("deploy-notes", scope="project:demo", tags=[], reason="clear tags"))
    assert upd_clear["memory"]["tags"] == []

    # Secret in update tags is refused
    with pytest.raises(svc_mod.MemdError, match="secret"):
        asyncio.run(
            svc.update("deploy-notes", scope="project:demo", tags=["sk-ant-api03-abcdefghijklmnopqrstuvwxyz012345"])
        )

    # Restore from snapshot containing tags restores them
    conn.history_row = {
        "snapshot": {
            "name": "deploy-notes",
            "scope": "project:demo",
            "type": "project",
            "description": "Deployment notes",
            "body": "Run migrations first.",
            "status": "active",
            "tags": ["deploy", "k8s"],
        }
    }
    restored = asyncio.run(svc.restore("deploy-notes", 1, scope="project:demo"))
    assert restored["memory"]["tags"] == ["deploy", "k8s"]

    # Restore from legacy snapshot without tags key preserves current tags
    conn.history_row = {
        "snapshot": {
            "name": "deploy-notes",
            "scope": "project:demo",
            "type": "project",
            "description": "Legacy desc",
            "body": "Run migrations first.",
            "status": "active",
        }
    }
    restored_legacy = asyncio.run(svc.restore("deploy-notes", 2, scope="project:demo"))
    assert restored_legacy["memory"]["tags"] == ["deploy", "k8s"]


def test_list_and_search_tag_filter_sql(monkeypatch: pytest.MonkeyPatch):
    svc_mod = _load_service_module(monkeypatch)
    conn = _FakeConn(rows=[])
    svc = _make_service(svc_mod, conn)

    asyncio.run(svc.list(tags=["K8s", "Helm"], tag_mode="any"))
    sql, params = conn.queries[-1]
    assert "tags && %s::text[]" in sql
    assert ["k8s", "helm"] in params

    asyncio.run(svc.list(tags=["K8s", "Helm"], tag_mode="all"))
    sql, params = conn.queries[-1]
    assert "tags @> %s::text[]" in sql
    assert ["k8s", "helm"] in params

    # search with tags and omitted kinds searches memories only
    conn.queries.clear()
    asyncio.run(svc.search("deploy", tags=["K8s", "Helm"], tag_mode="all"))
    mem_queries = [q for q in conn.queries if "FROM memories WHERE" in q[0]]
    doc_queries = [q for q in conn.queries if "FROM chunks c" in q[0]]
    assert mem_queries and all("tags @> %s::text[]" in q[0] for q in mem_queries)
    assert not doc_queries

    # search with explicit kinds=["memory", "doc"] filters both tables
    conn.queries.clear()
    asyncio.run(svc.search("deploy", kinds=["memory", "doc"], tags=["K8s"], tag_mode="any"))
    mem_queries = [q for q in conn.queries if "FROM memories WHERE" in q[0]]
    doc_queries = [q for q in conn.queries if "FROM chunks c" in q[0]]
    assert mem_queries and all("tags && %s::text[]" in q[0] for q in mem_queries)
    assert doc_queries and all("d.tags && %s::text[]" in q[0] for q in doc_queries)


def test_server_mcp_tools_expose_tag_params():
    tree = ast.parse(SERVER_PATH.read_text(encoding="utf-8"))
    funcs = {n.name: n for n in tree.body if isinstance(n, ast.AsyncFunctionDef)}
    for fn_name in ("memd_save", "memd_update", "memd_list", "memd_search"):
        arg_names = {a.arg for a in funcs[fn_name].args.args}
        assert "tags" in arg_names, fn_name
    for fn_name in ("memd_list", "memd_search"):
        arg_names = {a.arg for a in funcs[fn_name].args.args}
        assert "tag_mode" in arg_names, fn_name


def test_cli_tags_flags_and_markdown_export(monkeypatch: pytest.MonkeyPatch):
    cli = _load_cli()
    md = cli.render_markdown(
        {
            "name": "deploy-notes",
            "scope": "project:demo",
            "type": "project",
            "status": "active",
            "description": "Deployment notes",
            "tags": ["ops", "k8s"],
            "body": "Run migrations first.",
        }
    )
    assert 'tags:\n  - "k8s"\n  - "ops"\n' in md

    captured: list[tuple[str, dict]] = []

    def fake_rpc_call(op, args=None, **_kw):
        captured.append((op, args or {}))
        return []

    monkeypatch.setattr(cli, "rpc_call", fake_rpc_call)
    assert cli.main(["list", "--tag", "k8s", "--tag", "ops", "--tag-mode", "all"]) == 0
    assert cli.main(["search", "deploy", "--tag", "k8s", "--tag-mode", "any"]) == 0
    assert captured == [
        ("list", {"status": "active", "tags": ["k8s", "ops"], "tag_mode": "all"}),
        ("search", {"query": "deploy", "k": 5, "tags": ["k8s"], "tag_mode": "any"}),
    ]
