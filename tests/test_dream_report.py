"""Tests for memd.dream consolidation report helpers."""

import ast
import asyncio
import importlib
import sys
import types
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path

import pytest

from memd import dream

SERVER_PATH = Path(__file__).resolve().parent.parent / "memd" / "server.py"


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


def test_validate_similarity_threshold():
    assert dream.validate_similarity_threshold(0.82) == 0.82
    assert dream.validate_similarity_threshold(1) == 1.0
    assert dream.validate_similarity_threshold(0.5) == 0.5

    for bad in (True, False, "0.8", None, 0.49, 1.01, float("nan"), float("inf"), float("-inf")):
        with pytest.raises(ValueError):
            dream.validate_similarity_threshold(bad)


def test_find_broken_links_respects_scope_and_self_links():
    rows = [
        {"name": "global-rule", "scope": "global", "body": "See [[missing-global]], [[global-rule]], [[---]], [[   ]]."},
        {
            "name": "proj-note",
            "scope": "project:demo",
            "body": "Uses [[Global Rule]], [[proj-sibling]], [[other-proj-only]], [[archived-target]], and [[missing-a]] [[missing-a]].",
        },
        {"name": "proj-sibling", "scope": "project:demo", "body": "Clean body."},
        {"name": "other-proj-only", "scope": "project:other", "body": "In another project."},
    ]
    # Note: 'archived-target' is absent from active_keys so it must be flagged as broken.
    active_keys = {(r["scope"], r["name"]) for r in rows}

    broken, total = dream.find_broken_links(rows, active_keys, limit=50)
    assert total == 4
    assert broken == [
        {"source_name": "global-rule", "source_scope": "global", "missing_target": "missing-global"},
        {"source_name": "proj-note", "source_scope": "project:demo", "missing_target": "archived-target"},
        {"source_name": "proj-note", "source_scope": "project:demo", "missing_target": "missing-a"},
        {"source_name": "proj-note", "source_scope": "project:demo", "missing_target": "other-proj-only"},
    ]

    # Cap limits returned list while preserving exact total count
    capped, total2 = dream.find_broken_links(rows, active_keys, limit=2)
    assert total2 == 4
    assert len(capped) == 2


def test_daydream_prompt_formats_dream_report_call():
    tree = ast.parse(SERVER_PATH.read_text(encoding="utf-8"))
    daydream_str = None
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for t in node.targets:
                if isinstance(t, ast.Name) and t.id == "DAYDREAM":
                    daydream_str = ast.literal_eval(node.value)
    assert isinstance(daydream_str, str)

    rendered_all = daydream_str.format(status="", focus_line="", scope_arg="()")
    assert "memd_dream_report()" in rendered_all
    assert "memd_list()" in rendered_all

    rendered_scoped = daydream_str.format(status="", focus_line="", scope_arg="(scope='project:demo')")
    assert "memd_dream_report(scope='project:demo')" in rendered_scoped
    assert "memd_list(scope='project:demo')" in rendered_scoped
    assert "oversized memories" in daydream_str


def test_oversized_warning_and_token_count():
    short_desc = "Concise preference"
    short_body = "Use uv for Python virtual environments."
    assert dream.memory_token_count(short_desc, short_body) < dream.OVERSIZED_TOKENS
    assert dream.oversized_warning(short_desc, short_body) is None

    long_body = " ".join(["context"] * 400)
    tokens = dream.memory_token_count(short_desc, long_body)
    assert tokens > dream.OVERSIZED_TOKENS
    warning = dream.oversized_warning(short_desc, long_body)
    assert warning is not None
    assert f"~{tokens}" in warning
    assert str(dream.EMBED_TOKEN_LIMIT) in warning
    assert "splitting" in warning


def test_find_oversized_memories_sorts_and_caps():
    medium_body = " ".join(["alpha"] * 400)  # > 480 tokens
    huge_body = " ".join(["beta"] * 600)     # > medium
    tie_body = " ".join(["gamma"] * 400)     # ties with medium_body
    rows = [
        {"name": "short-mem", "scope": "global", "type": "reference", "description": "d", "body": "tiny"},
        {"name": "a-med", "scope": "project:demo", "type": "project", "description": "d", "body": medium_body},
        {"name": "z-med", "scope": "global", "type": "project", "description": "d", "body": tie_body},
        {"name": "huge", "scope": "global", "type": "reference", "description": "d", "body": huge_body},
        {"name": "empty-none", "scope": "global", "type": "reference", "description": None, "body": None},
    ]

    items, total = dream.find_oversized_memories(rows, limit=50)
    assert total == 3
    # Equal token count must break ties by scope first ('global' < 'project:demo'), then name.
    assert [i["name"] for i in items] == ["huge", "z-med", "a-med"]
    assert all(i["estimated_tokens"] > dream.OVERSIZED_TOKENS for i in items)
    assert items[0]["body_chars"] == len(huge_body)
    assert items[0]["type"] == "reference"

    # Cap limits returned list while preserving exact total count
    capped, total2 = dream.find_oversized_memories(rows, limit=2)
    assert total2 == 3
    assert [i["name"] for i in capped] == ["huge", "z-med"]

    assert dream.find_oversized_memories([], limit=10) == ([], 0)
    assert dream.find_oversized_memories(rows, limit=0) == ([], 3)


def test_oversized_exact_boundary():
    # Compute exact token count for a sample text and use it as token_limit.
    desc, body = "Boundary check", "word " * 50
    exact = dream.memory_token_count(desc, body)
    row = {"name": "edge", "scope": "global", "type": "project", "description": desc, "body": body}

    assert dream.oversized_warning(desc, body, token_limit=exact) is None
    assert dream.oversized_warning(desc, body, token_limit=exact - 1) is not None
    assert dream.find_oversized_memories([row], token_limit=exact) == ([], 0)
    flagged, total = dream.find_oversized_memories([row], token_limit=exact - 1)
    assert total == 1
    assert flagged[0]["name"] == "edge"


def test_save_and_update_emit_oversized_warning(monkeypatch: pytest.MonkeyPatch):
    svc = _load_service_module(monkeypatch)
    now = datetime(2026, 12, 29, tzinfo=timezone.utc)
    long_body = " ".join(["detail"] * 400)

    class _Cur:
        def __init__(self, one=None):
            self._one = one

        async def fetchone(self):
            return self._one

        async def fetchall(self):
            return []

    class _Conn:
        def __init__(self, rows_queue):
            self._rows = list(rows_queue)

        @asynccontextmanager
        async def transaction(self):
            yield

        @asynccontextmanager
        async def cursor(self):
            yield self

        async def execute(self, sql, params=None):
            if sql.startswith("DELETE FROM memory_chunks"):
                return _Cur(None)
            one = self._rows.pop(0) if self._rows else None
            return _Cur(one)

        async def executemany(self, sql, params):
            return None

    class _Pool:
        def __init__(self, conns):
            self._conns = list(conns)

        @asynccontextmanager
        async def connection(self):
            yield self._conns.pop(0)

    def _make_row(body: str):
        return {
            "id": "00000000-0000-0000-0000-000000000001",
            "name": "long-note",
            "scope": "global",
            "type": "reference",
            "description": "Long reference note",
            "body": body,
            "status": "active",
            "source": "manual",
            "tags": [],
            "created_at": now,
            "updated_at": now,
            "access_count": 0,
            "last_accessed_at": None,
        }

    settings = types.SimpleNamespace(dedup_threshold=0.95)

    async def _embed(self, texts):
        return [[0.1] * 4 for _ in texts]

    monkeypatch.setattr(svc.Memd, "_embed_passages", _embed)

    # Short save -> no warning
    short_mem = _make_row("short body")
    memd_short = svc.Memd(settings, _Pool([_Conn([None, None, short_mem])]), embedder=None)
    res_short = asyncio.run(memd_short.save("long-note", "reference", "Long reference note", "short body", "global"))
    assert res_short["status"] == "saved"
    assert "warning" not in res_short

    # Oversized save -> indexed as child chunks + non-blocking warning
    long_mem = _make_row(long_body)
    memd_long = svc.Memd(settings, _Pool([_Conn([None, None, long_mem])]), embedder=None)
    res_long = asyncio.run(memd_long.save("long-note", "reference", "Long reference note", long_body, "global"))
    assert res_long["status"] == "saved"
    assert res_long["chunks"] >= 2
    assert "warning" in res_long and "child chunks" in res_long["warning"]

    # Oversized update -> indexed as child chunks + non-blocking warning
    memd_upd = svc.Memd(settings, _Pool([_Conn([short_mem]), _Conn([short_mem, None, long_mem])]), embedder=None)
    res_upd = asyncio.run(memd_upd.update("long-note", scope="global", body=long_body, reason="expand"))
    assert res_upd["status"] == "updated"
    assert res_upd["chunks"] >= 2
    assert "warning" in res_upd and "child chunks" in res_upd["warning"]
