"""Unit tests for temporal validity (migration, expires_at, supersedes lineage, since/until, dream_report, CLI/MCP)."""

from __future__ import annotations

import ast
import asyncio
import importlib
import importlib.util
import sys
import types
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from memd import dream

ROOT = Path(__file__).resolve().parent.parent
SERVER_PATH = ROOT / "memd" / "server.py"
CLI_PATH = ROOT / "cli" / "memd_cli.py"
MIGRATION_PATH = ROOT / "memd" / "migrations" / "009_memory_expires_at.sql"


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
    spec = importlib.util.spec_from_file_location("memd_cli_temporal", CLI_PATH)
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
    def __init__(self, rows: list[dict], *, supersedes_target: dict | None = None, history_row: dict | None = None):
        self.rows = rows
        self.supersedes_target = supersedes_target
        self.history_row = history_row
        self.queries: list[tuple[str, tuple]] = []

    @asynccontextmanager
    async def transaction(self):
        yield

    async def execute(self, sql: str, params=()):
        self.queries.append((sql, tuple(params)))
        if "SELECT status::text AS status FROM memories WHERE name=%s AND scope=%s" in sql:
            return _FakeCursor(one=None)
        if "SELECT id FROM memories WHERE scope = %s AND name = %s" in sql:
            return _FakeCursor(one=self.supersedes_target)
        if "SELECT id FROM memories WHERE name = %s AND scope IN" in sql:
            return _FakeCursor(one=self.supersedes_target)
        if "SELECT name, scope FROM memories WHERE id = %s" in sql:
            if self.supersedes_target:
                return _FakeCursor(one={"name": "old-mem", "scope": "global"})
            return _FakeCursor(one=None)
        if "SELECT scope, name FROM memories WHERE id=%s" in sql:
            if self.supersedes_target:
                return _FakeCursor(one={"scope": "global", "name": "old-mem"})
            return _FakeCursor(one=None)
        if "SELECT name, scope FROM memories WHERE supersedes = %s" in sql:
            return _FakeCursor(many=[{"name": "new-mem", "scope": "project:app"}])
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
                "expires_at": params[7],
                "supersedes": params[8],
                "created_at": datetime(2026, 12, 29, tzinfo=timezone.utc),
                "updated_at": datetime(2026, 12, 29, tzinfo=timezone.utc),
                "access_count": 0,
                "last_accessed_at": None,
            }
            return _FakeCursor(one=row)
        if "UPDATE memories SET description=%s" in sql and "RETURNING" in sql:
            base = dict(self.rows[0])
            base["description"] = params[0]
            base["body"] = params[1]
            base["tags"] = list(params[4])
            base["expires_at"] = params[5]
            base["supersedes"] = params[6]
            return _FakeCursor(one=base)
        if "SELECT snapshot FROM memory_history" in sql:
            return _FakeCursor(one=self.history_row)
        if "FROM memories WHERE name = %s" in sql:
            return _FakeCursor(one=self.rows[0] if self.rows else None, many=self.rows)
        if "FROM memories WHERE id = ANY" in sql:
            return _FakeCursor(many=[])
        if "FROM memories WHERE" in sql and "ORDER BY scope, type, name" in sql:
            return _FakeCursor(many=self.rows)
        if "FROM memories m WHERE m.status = 'active'" in sql:
            return _FakeCursor(many=self.rows)
        if "FROM memories a CROSS JOIN LATERAL" in sql:
            return _FakeCursor(many=[])
        if "AND updated_at < now() - make_interval" in sql:
            return _FakeCursor(many=[])
        if "FROM documents WHERE status='active'" in sql:
            return _FakeCursor(one={"n": 0})
        if "FROM inbox WHERE reviewed_at IS NULL" in sql:
            return _FakeCursor(one={"pending": 0, "unreadable": 0})
        if "FROM links" in sql:
            return _FakeCursor(many=[])
        return _FakeCursor(one=None, many=[])


class _FakePool:
    def __init__(self, conn: _FakeConn):
        self._conn = conn

    @asynccontextmanager
    async def connection(self):
        yield self._conn


def _make_svc(svc_mod, conn: _FakeConn):
    settings = types.SimpleNamespace(dedup_threshold=0.92, hook_min_sim_memory=0.45, hook_min_sim_doc=0.5)
    svc = svc_mod.Memd(settings, _FakePool(conn), embedder=object())

    async def _fake_embed_query(text):
        return [0.0]

    async def _fake_prepare(desc, body):
        return [0.0], []

    async def _noop(*args, **kwargs):
        return None

    svc._embed_query = _fake_embed_query
    svc._prepare_memory_embeddings = _fake_prepare
    svc._replace_memory_chunks = _noop
    svc._relink = _noop
    return svc


def test_migration_009_defines_expires_at_and_partial_index():
    sql = MIGRATION_PATH.read_text(encoding="utf-8")
    assert "ADD COLUMN expires_at timestamptz" in sql
    assert "CREATE INDEX memories_expires_at ON memories (expires_at) WHERE expires_at IS NOT NULL" in sql
    assert "CREATE INDEX memories_supersedes ON memories (supersedes) WHERE supersedes IS NOT NULL" in sql


def test_parse_timestamptz_and_date_range(monkeypatch):
    svc_mod = _load_service_module(monkeypatch)
    dt = svc_mod.parse_timestamptz("2027-01-15T12:30:00Z", "expires_at")
    assert dt == datetime(2027, 1, 15, 12, 30, tzinfo=timezone.utc)

    dt_offset = svc_mod.parse_timestamptz("2027-01-15T07:30:00-05:00", "expires_at")
    assert dt_offset == dt

    for bad in (
        "",
        "   ",
        "2027-01-15",
        "2027-01-15T12:30:00",
        "not-a-date",
        "0001-01-01T00:00:00+05:00",
        "9999-12-31T23:59:59-05:00",
        123,
        True,
    ):
        with pytest.raises(svc_mod.MemdError):
            svc_mod.parse_timestamptz(bad, "expires_at")

    with pytest.raises(svc_mod.MemdError, match="earlier than or equal"):
        svc_mod._parse_date_range("2027-02-01T00:00:00Z", "2027-01-01T00:00:00Z")


def test_memory_out_omits_expires_at_when_unset(monkeypatch):
    svc_mod = _load_service_module(monkeypatch)
    now = datetime(2026, 12, 29, tzinfo=timezone.utc)
    row = {
        "name": "m1",
        "scope": "global",
        "type": "project",
        "description": "d",
        "body": "b",
        "status": "active",
        "source": "manual",
        "tags": [],
        "expires_at": None,
        "created_at": now,
        "updated_at": now,
    }
    assert "expires_at" not in svc_mod._memory_out(row, body=False)
    assert "expires_at" not in svc_mod._memory_out(row, body=True)

    row["expires_at"] = now + timedelta(days=5)
    assert svc_mod._memory_out(row, body=False)["expires_at"] == row["expires_at"].isoformat()


def test_save_past_expiry_warns_and_stores_supersedes(monkeypatch):
    svc_mod = _load_service_module(monkeypatch)
    conn = _FakeConn(rows=[], supersedes_target={"id": "old-uuid"})
    svc = _make_svc(svc_mod, conn)

    past = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
    res = asyncio.run(
        svc.save(
            "new-rule",
            "project",
            "Updated rule",
            "Replaces the old rule.",
            "project:app",
            expires_at=past,
            supersedes="global/old-mem",
        )
    )
    assert res["status"] == "saved"
    assert "warning" in res
    assert "hidden from default search" in res["warning"]
    assert res["memory"]["expires_at"]

    insert_sql, insert_params = next((q for q in conn.queries if "INSERT INTO memories" in q[0]))
    assert "expires_at" in insert_sql
    assert "supersedes" in insert_sql
    assert insert_params[8] == "old-uuid"


def test_update_clear_expiry_and_reject_self_supersede(monkeypatch):
    svc_mod = _load_service_module(monkeypatch)
    now = datetime(2026, 12, 29, tzinfo=timezone.utc)
    row = {
        "id": "mem-1",
        "name": "m1",
        "scope": "global",
        "type": "project",
        "description": "d",
        "body": "b",
        "status": "active",
        "source": "manual",
        "tags": [],
        "expires_at": now + timedelta(days=10),
        "supersedes": "old-uuid",
        "created_at": now,
        "updated_at": now,
        "access_count": 0,
        "last_accessed_at": None,
    }
    conn = _FakeConn(rows=[row], supersedes_target={"id": "mem-1"})
    svc = _make_svc(svc_mod, conn)

    with pytest.raises(svc_mod.MemdError, match="cannot supersede itself"):
        asyncio.run(svc.update("m1", supersedes="m1", reason="bad"))

    res = asyncio.run(svc.update("m1", expires_at="", supersedes="", reason="clear temporal"))
    assert res["status"] == "updated"
    assert "expires_at" not in res["memory"]
    upd_sql, upd_params = next(q for q in conn.queries if "UPDATE memories SET description=%s" in q[0])
    assert "expires_at=%s" in upd_sql
    assert upd_params[5] is None
    assert upd_params[6] is None


def test_get_returns_supersedes_and_superseded_by(monkeypatch):
    svc_mod = _load_service_module(monkeypatch)
    now = datetime(2026, 12, 29, tzinfo=timezone.utc)
    row = {
        "id": "mem-2",
        "name": "mid-mem",
        "scope": "global",
        "type": "project",
        "description": "middle",
        "body": "body",
        "status": "active",
        "source": "manual",
        "tags": [],
        "expires_at": now + timedelta(days=3),
        "supersedes": "mem-1",
        "created_at": now,
        "updated_at": now,
        "access_count": 0,
        "last_accessed_at": None,
    }
    conn = _FakeConn(rows=[row], supersedes_target={"id": "mem-1"})
    svc = _make_svc(svc_mod, conn)
    out = asyncio.run(svc.get("mid-mem", scope="global", count_access=False))
    assert out["supersedes"] == "global/old-mem"
    assert out["superseded_by"] == ["project:app/new-mem"]
    assert out["expires_at"] == (now + timedelta(days=3)).isoformat()


def test_list_search_and_hooks_filter_expired_and_dates(monkeypatch):
    svc_mod = _load_service_module(monkeypatch)
    conn = _FakeConn(rows=[])
    svc = _make_svc(svc_mod, conn)

    asyncio.run(svc.list(since="2026-01-01T00:00:00Z", until="2026-12-31T00:00:00Z"))
    list_sql = conn.queries[-1][0]
    assert "expires_at IS NULL OR expires_at > now()" in list_sql
    assert "updated_at >= %s" in list_sql
    assert "updated_at <= %s" in list_sql

    conn.queries.clear()
    asyncio.run(svc.list(include_expired=True))
    assert "expires_at > now()" not in conn.queries[-1][0]

    conn.queries.clear()
    asyncio.run(svc.search("deploy", since="2026-01-01T00:00:00Z"))
    joined = "\n".join(sql for sql, _ in conn.queries)
    assert "expires_at IS NULL OR expires_at > now()" in joined
    assert "updated_at >= %s" in joined
    assert "FROM chunks" not in joined

    conn.queries.clear()
    asyncio.run(svc.search("deploy", include_expired=True))
    joined_inc = "\n".join(sql for sql, _ in conn.queries)
    assert "expires_at > now()" not in joined_inc

    conn.queries.clear()
    asyncio.run(svc.hook_session_start("app"))
    sess_sql = "\n".join(sql for sql, _ in conn.queries if "FROM memories WHERE" in sql)
    assert sess_sql.count("expires_at IS NULL OR expires_at > now()") == 2

    conn.queries.clear()
    asyncio.run(svc.hook_prompt("Tell me about the deploy pipeline for app", "app", "sess-1"))
    prompt_sql = "\n".join(sql for sql, _ in conn.queries)
    assert "expires_at IS NULL OR expires_at > now()" in prompt_sql


def test_find_expiring_memories_helper():
    now = datetime(2026, 12, 29, 12, 0, tzinfo=timezone.utc)
    rows = [
        {"name": "no-exp", "scope": "global", "type": "user", "description": "a", "expires_at": None},
        {"name": "expired-old", "scope": "global", "type": "project", "description": "b", "expires_at": now - timedelta(days=5)},
        {"name": "expired-now", "scope": "global", "type": "project", "description": "c", "expires_at": now},
        {"name": "soon-2d", "scope": "global", "type": "project", "description": "d", "expires_at": now + timedelta(days=2)},
        {"name": "soon-10d", "scope": "global", "type": "project", "description": "e", "expires_at": now + timedelta(days=10)},
        {"name": "later-30d", "scope": "global", "type": "project", "description": "f", "expires_at": now + timedelta(days=30)},
    ]
    expired, expired_total, expiring, expiring_total = dream.find_expiring_memories(
        rows, expiring_soon_days=14, limit=10, now=now
    )
    assert expired_total == 2
    assert [r["name"] for r in expired] == ["expired-old", "expired-now"]
    assert expiring_total == 2
    assert [r["name"] for r in expiring] == ["soon-2d", "soon-10d"]


def test_dream_report_includes_expired_and_expiring(monkeypatch):
    svc_mod = _load_service_module(monkeypatch)
    now = datetime.now(timezone.utc)
    rows = [
        {
            "name": "past",
            "scope": "global",
            "type": "project",
            "description": "already expired",
            "body": "old",
            "nchunks": 0,
            "expires_at": now - timedelta(days=2),
        },
        {
            "name": "soon",
            "scope": "global",
            "type": "project",
            "description": "expiring soon",
            "body": "short",
            "nchunks": 0,
            "expires_at": now + timedelta(days=3),
        },
    ]
    conn = _FakeConn(rows=rows)
    svc = _make_svc(svc_mod, conn)
    rep = asyncio.run(svc.dream_report(expiring_soon_days=7))
    assert rep["expiring_soon_days"] == 7
    assert rep["expired_memory_count"] == 1
    assert rep["expired_memories"][0]["name"] == "past"
    assert rep["expiring_memory_count"] == 1
    assert rep["expiring_memories"][0]["name"] == "soon"


def test_mcp_tool_signatures_and_cli_temporal_flags():
    tree = ast.parse(SERVER_PATH.read_text(encoding="utf-8"))
    funcs = {n.name: [a.arg for a in n.args.args] for n in tree.body if isinstance(n, ast.AsyncFunctionDef)}
    assert "expires_at" in funcs["memd_save"] and "supersedes" in funcs["memd_save"]
    assert "expires_at" in funcs["memd_update"] and "supersedes" in funcs["memd_update"]
    assert {"since", "until", "include_expired"} <= set(funcs["memd_search"])
    assert {"since", "until", "include_expired"} <= set(funcs["memd_list"])
    assert "expiring_soon_days" in funcs["memd_dream_report"]

    cli = _load_cli()
    parser = cli.build_parser()
    ns = parser.parse_args(["list", "--since", "2026-01-01T00:00:00Z", "--until", "2026-12-31T00:00:00Z", "--include-expired"])
    assert ns.since == "2026-01-01T00:00:00Z"
    assert ns.until == "2026-12-31T00:00:00Z"
    assert ns.include_expired is True

    ns_s = parser.parse_args(["search", "q", "--since", "2026-01-01T00:00:00Z", "--include-expired"])
    assert ns_s.since == "2026-01-01T00:00:00Z"
    assert ns_s.include_expired is True

    md = cli.render_markdown(
        {
            "name": "m1",
            "scope": "global",
            "type": "project",
            "status": "active",
            "description": "d",
            "expires_at": "2027-01-01T00:00:00+00:00",
            "supersedes": "global/old-m",
            "superseded_by": ["project:app/new-m"],
            "body": "hello",
        }
    )
    assert 'expires_at: "2027-01-01T00:00:00+00:00"' in md
    assert 'supersedes: "global/old-m"' in md
    assert "superseded_by:" in md
    assert '  - "project:app/new-m"' in md


def test_include_expired_requires_bool(monkeypatch):
    svc_mod = _load_service_module(monkeypatch)
    conn = _FakeConn(rows=[])
    svc = _make_svc(svc_mod, conn)

    with pytest.raises(svc_mod.MemdError, match="must be a boolean"):
        asyncio.run(svc.list(include_expired="false"))  # type: ignore[arg-type]

    with pytest.raises(svc_mod.MemdError, match="must be a boolean"):
        asyncio.run(svc.search("deploy", include_expired="false"))  # type: ignore[arg-type]


def test_update_sets_non_empty_supersedes(monkeypatch):
    svc_mod = _load_service_module(monkeypatch)
    now = datetime(2026, 12, 29, tzinfo=timezone.utc)
    row = {
        "id": "mem-2",
        "name": "m2",
        "scope": "project:app",
        "type": "project",
        "description": "d",
        "body": "b",
        "status": "active",
        "source": "manual",
        "tags": [],
        "expires_at": None,
        "supersedes": None,
        "created_at": now,
        "updated_at": now,
        "access_count": 0,
        "last_accessed_at": None,
    }
    conn = _FakeConn(rows=[row], supersedes_target={"id": "mem-1"})
    svc = _make_svc(svc_mod, conn)

    res = asyncio.run(svc.update("m2", scope="project:app", supersedes="global/old-mem", reason="replaces old"))
    assert res["status"] == "updated"
    _, upd_params = next(q for q in conn.queries if "UPDATE memories SET description=%s" in q[0])
    assert upd_params[6] == "mem-1"


def test_restore_handles_post_009_deleted_and_legacy_snapshots(monkeypatch):
    svc_mod = _load_service_module(monkeypatch)
    now = datetime(2026, 12, 29, tzinfo=timezone.utc)
    past = now - timedelta(days=2)
    base_row = {
        "id": "mem-2",
        "name": "m2",
        "scope": "global",
        "type": "project",
        "description": "cur",
        "body": "cur",
        "status": "active",
        "source": "manual",
        "tags": ["keep"],
        "expires_at": now + timedelta(days=10),
        "supersedes": "mem-existing",
        "created_at": now,
        "updated_at": now,
        "access_count": 0,
        "last_accessed_at": None,
    }

    # 1. Post-009 snapshot with past expires_at and valid supersedes UUID
    snap_post = {
        "snapshot": {
            "description": "old",
            "body": "old body",
            "type": "project",
            "status": "active",
            "tags": ["old"],
            "expires_at": past.isoformat(),
            "supersedes": "mem-1",
        }
    }
    conn = _FakeConn(rows=[base_row], supersedes_target={"id": "mem-1"}, history_row=snap_post)
    svc = _make_svc(svc_mod, conn)
    res = asyncio.run(svc.restore("m2", 1, scope="global"))
    assert "warning" in res
    _, upd_params = next(q for q in conn.queries if "UPDATE memories SET description=%s" in q[0])
    assert upd_params[5] == past
    assert upd_params[6] == "mem-1"

    # 2. Post-009 snapshot whose supersedes target was hard-deleted -> clears to None
    conn_del = _FakeConn(rows=[base_row], supersedes_target=None, history_row=snap_post)
    svc_del = _make_svc(svc_mod, conn_del)
    asyncio.run(svc_del.restore("m2", 1, scope="global"))
    _, del_params = next(q for q in conn_del.queries if "UPDATE memories SET description=%s" in q[0])
    assert del_params[6] is None

    # 3. Legacy pre-009 snapshot without expires_at/supersedes -> preserves current values
    snap_legacy = {
        "snapshot": {
            "description": "legacy",
            "body": "legacy body",
            "type": "project",
            "status": "active",
        }
    }
    conn_leg = _FakeConn(rows=[base_row], supersedes_target={"id": "mem-existing"}, history_row=snap_legacy)
    svc_leg = _make_svc(svc_mod, conn_leg)
    asyncio.run(svc_leg.restore("m2", 1, scope="global"))
    _, leg_params = next(q for q in conn_leg.queries if "UPDATE memories SET description=%s" in q[0])
    assert leg_params[5] == base_row["expires_at"]
    assert leg_params[6] == "mem-existing"


def test_cli_export_passes_include_expired_with_legacy_fallback(monkeypatch, tmp_path):
    cli = _load_cli()
    calls: list[tuple[str, dict]] = []

    def _fake_rpc_call(op, args=None, **kwargs):
        calls.append((op, dict(args or {})))
        if op == "list":
            assert args.get("status") == "active"
            return [{"name": "exp-mem", "scope": "global"}]
        if op == "get":
            return {
                "name": "exp-mem",
                "scope": "global",
                "type": "project",
                "status": "active",
                "description": "expired but active",
                "expires_at": "2026-01-01T00:00:00+00:00",
                "body": "still exported",
            }
        raise AssertionError(f"unexpected op {op}")

    monkeypatch.setattr(cli, "read_token", lambda *a, **kw: "tok")
    monkeypatch.setattr(cli, "rpc_call", _fake_rpc_call)
    ns = cli.build_parser().parse_args(["export", str(tmp_path / "out")])
    assert cli.cmd_export(ns) == 0
    assert calls[0] == ("list", {"status": "active", "include_expired": True})

    # Older server rejecting include_expired falls back cleanly
    calls.clear()
    first = True

    def _fake_old_server(op, args=None, **kwargs):
        nonlocal first
        calls.append((op, dict(args or {})))
        if op == "list" and first:
            first = False
            raise cli.CLIError("unknown arguments: include_expired")
        if op == "list":
            return []
        raise AssertionError(f"unexpected op {op}")

    monkeypatch.setattr(cli, "rpc_call", _fake_old_server)
    ns2 = cli.build_parser().parse_args(["export", str(tmp_path / "out2")])
    assert cli.cmd_export(ns2) == 0
    assert calls == [
        ("list", {"status": "active", "include_expired": True}),
        ("list", {"status": "active"}),
    ]


def test_not_expired_sql_rejects_unexpected_alias(monkeypatch):
    svc_mod = _load_service_module(monkeypatch)
    assert svc_mod._not_expired_sql("") == "(expires_at IS NULL OR expires_at > now())"
    assert svc_mod._not_expired_sql("m.") == "(m.expires_at IS NULL OR m.expires_at > now())"
    with pytest.raises(ValueError, match="unexpected alias"):
        svc_mod._not_expired_sql("evil; DROP TABLE memories; --")
