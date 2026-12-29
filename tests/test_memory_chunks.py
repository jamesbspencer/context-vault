"""Unit tests for Phase 2 parent/child memory chunking (migration, embedding, search dedup, backfill)."""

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

from memd import search as search_mod

ROOT = Path(__file__).resolve().parent.parent
SERVER_PATH = ROOT / "memd" / "server.py"
MIGRATION_PATH = ROOT / "memd" / "migrations" / "008_memory_chunks.sql"


def _load_service_module(monkeypatch: pytest.MonkeyPatch):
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


def test_migration_008_defines_memory_chunks_and_indexes():
    sql = MIGRATION_PATH.read_text(encoding="utf-8")
    assert "CREATE TABLE memory_chunks" in sql
    assert "REFERENCES memories(id) ON DELETE CASCADE" in sql
    assert "embedding     vector(384) NOT NULL" in sql
    assert "UNIQUE (memory_id, ord)" in sql
    assert "memory_chunks_memory_id" not in sql  # covered by UNIQUE (memory_id, ord) leading column
    assert "memory_chunks_embedding_hnsw" in sql
    assert "memory_chunks_tsv_gin" in sql


def test_prepare_memory_embeddings_short_vs_oversized(monkeypatch: pytest.MonkeyPatch):
    svc = _load_service_module(monkeypatch)
    seen_texts: list[list[str]] = []

    async def _fake_embed(self, texts):
        seen_texts.append(list(texts))
        return [[float(i)] * 4 for i in range(len(texts))]

    monkeypatch.setattr(svc.Memd, "_embed_passages", _fake_embed)
    memd = svc.Memd(types.SimpleNamespace(), pool=None, embedder=None)

    # Short memory: single embedding, no child chunks.
    emb, chunks = asyncio.run(memd._prepare_memory_embeddings("Short desc", "Just a short note."))
    assert emb == [0.0] * 4
    assert chunks == []
    assert seen_texts[-1] == ["Short desc\n\nJust a short note."]

    # Oversized memory: split with headings, every chunk prefixed with parent description + heading path.
    sec1 = " ".join(["alpha"] * 250)
    sec2 = " ".join(["beta"] * 250)
    body = f"## Part One\n\n{sec1}\n\n## Part Two\n\n{sec2}"
    emb, chunks = asyncio.run(memd._prepare_memory_embeddings("Parent Title", body))
    assert len(chunks) >= 2
    assert emb == chunks[0][1]  # parent row embedding matches first chunk
    assert all(t.startswith("Parent Title\n") for t in seen_texts[-1])
    assert any("Part One" in t for t in seen_texts[-1])
    assert any("Part Two" in t for t in seen_texts[-1])


def test_search_deduplicates_memory_chunks_and_uses_excerpt(monkeypatch: pytest.MonkeyPatch):
    svc = _load_service_module(monkeypatch)
    now = datetime(2026, 12, 29, tzinfo=timezone.utc)
    mem_id = "00000000-0000-0000-0000-0000000000aa"

    class _Cur:
        def __init__(self, rows):
            self._rows = rows

        async def fetchall(self):
            return self._rows

    class _Conn:
        async def execute(self, sql, params=None):
            if "FROM memories WHERE status = 'active'" in sql:
                return _Cur([{"id": mem_id}])
            if "FROM memory_chunks mc JOIN memories m" in sql and "SELECT mc.id::text AS id" in sql:
                return _Cur([{"id": "c1"}, {"id": "c2"}])
            if "FROM memories WHERE id = ANY" in sql:
                return _Cur(
                    [
                        {
                            "id": mem_id,
                            "name": "big-mem",
                            "scope": "global",
                            "type": "reference",
                            "description": "Big memory",
                            "body": "BEGINNING " * 20,
                            "tags": ["docs"],
                            "updated_at": now,
                            "access_count": 0,
                            "sim": 0.40,
                        }
                    ]
                )
            if "FROM memory_chunks mc JOIN memories m ON m.id = mc.memory_id" in sql:
                return _Cur(
                    [
                        {
                            "id": mem_id,
                            "name": "big-mem",
                            "scope": "global",
                            "type": "reference",
                            "description": "Big memory",
                            "body": "BEGINNING " * 20,
                            "tags": ["docs"],
                            "updated_at": now,
                            "access_count": 0,
                            "chunk_id": "c1",
                            "chunk_text": "WEAKER CHUNK",
                            "sim": 0.50,
                        },
                        {
                            "id": mem_id,
                            "name": "big-mem",
                            "scope": "global",
                            "type": "reference",
                            "description": "Big memory",
                            "body": "BEGINNING " * 20,
                            "tags": ["docs"],
                            "updated_at": now,
                            "access_count": 0,
                            "chunk_id": "c2",
                            "chunk_text": "BEST MATCHING TAIL CHUNK",
                            "sim": 0.92,
                        },
                    ]
                )
            return _Cur([])

    memd = svc.Memd(types.SimpleNamespace(), pool=None, embedder=None)
    hits = asyncio.run(
        memd._search("tail chunk", scope=None, kinds=("memory",), k=5, conn=_Conn(), qvec=[0.1] * 4, count_access=False)
    )
    assert len(hits) == 1
    assert hits[0].excerpt == "BEST MATCHING TAIL CHUNK"
    out = memd._hit_out(hits[0])
    assert out["excerpt"] == "BEST MATCHING TAIL CHUNK"

    # Without excerpt, _hit_out falls back to body.
    plain_hit = search_mod.Hit("memory", mem_id, 0.05, 0.5, {"name": "m", "scope": "global", "type": "project", "description": "d", "tags": [], "body": "PLAIN BODY"})
    assert memd._hit_out(plain_hit)["excerpt"] == "PLAIN BODY"


def test_backfill_memory_chunks_skips_short_and_existing(monkeypatch: pytest.MonkeyPatch):
    svc = _load_service_module(monkeypatch)
    now = datetime(2026, 12, 29, tzinfo=timezone.utc)
    long_body = " ".join(["section"] * 450)
    inserted: list[list[tuple]] = []

    rows = [
        {"id": "1", "name": "short", "scope": "global", "description": "d", "body": "tiny", "updated_at": now, "nchunks": 0},
        {"id": "2", "name": "already", "scope": "global", "description": "d", "body": long_body, "updated_at": now, "nchunks": 2},
        {"id": "3", "name": "needs-chunks", "scope": "global", "description": "d", "body": long_body, "updated_at": now, "nchunks": 0},
    ]

    class _Cur:
        def __init__(self, one=None, many=None):
            self._one = one
            self._many = many or []

        async def fetchone(self):
            return self._one

        async def fetchall(self):
            return self._many

    class _Conn:
        @asynccontextmanager
        async def transaction(self):
            yield

        @asynccontextmanager
        async def cursor(self):
            yield self

        async def execute(self, sql, params=None):
            if "AS nchunks" in sql:
                return _Cur(many=rows)
            if "FOR NO KEY UPDATE" in sql:
                return _Cur(one={"id": "3", "updated_at": now})
            return _Cur()

        async def executemany(self, sql, params):
            inserted.append(list(params))

    class _Pool:
        @asynccontextmanager
        async def connection(self):
            yield _Conn()

    async def _fake_embed(self, texts):
        return [[0.2] * 4 for _ in texts]

    monkeypatch.setattr(svc.Memd, "_embed_passages", _fake_embed)
    memd = svc.Memd(types.SimpleNamespace(), pool=_Pool(), embedder=None)
    res = asyncio.run(memd.backfill_memory_chunks())
    assert res["scanned"] == 3
    assert res["skipped_already_chunked"] == 1
    assert res["chunked"] == 1
    assert res["chunks_created"] >= 2
    assert len(inserted) == 1
    assert inserted[0][0][0] == "3"


def test_server_exposes_backfill_memory_chunks_rpc_op():
    tree = ast.parse(SERVER_PATH.read_text(encoding="utf-8"))
    rpc_ops = None
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for t in node.targets:
                if isinstance(t, ast.Name) and t.id == "RPC_OPS":
                    rpc_ops = ast.literal_eval(node.value)
    assert isinstance(rpc_ops, dict)
    assert rpc_ops.get("backfill_memory_chunks") == "backfill_memory_chunks"


def test_oversized_warning_singular_vs_plural_chunk():
    from memd import dream

    long_body = " ".join(["word"] * 400)
    w1 = dream.oversized_warning("desc", long_body, chunks=1)
    w2 = dream.oversized_warning("desc", long_body, chunks=3)
    assert w1 is not None and "1 child chunk " in w1
    assert w2 is not None and "3 child chunks " in w2

    items, total = dream.find_oversized_memories(
        [{"name": "m1", "scope": "global", "type": "reference", "description": "desc", "body": long_body, "nchunks": 2}]
    )
    assert total == 1
    assert items[0]["chunks"] == 2


def test_search_memory_chunks_applies_type_and_tag_filters_and_hook_prompt_excerpt(monkeypatch: pytest.MonkeyPatch):
    svc = _load_service_module(monkeypatch)
    now = datetime(2026, 12, 29, tzinfo=timezone.utc)
    seen_sql: list[str] = []

    class _Cur:
        def __init__(self, rows):
            self._rows = rows

        async def fetchall(self):
            return self._rows

    class _Conn:
        async def execute(self, sql, params=None):
            seen_sql.append(sql)
            if "FROM memory_chunks mc JOIN memories m" in sql and "SELECT mc.id::text AS id" in sql:
                return _Cur([{"id": "c1"}])
            if "FROM memory_chunks mc JOIN memories m ON m.id = mc.memory_id" in sql:
                return _Cur(
                    [
                        {
                            "id": "00000000-0000-0000-0000-0000000000bb",
                            "name": "long-ref",
                            "scope": "global",
                            "type": "reference",
                            "description": "Long ref",
                            "body": "IGNORED HEAD " * 200,
                            "tags": ["ops"],
                            "updated_at": now,
                            "access_count": 0,
                            "chunk_id": "c1",
                            "chunk_text": "TARGET TAIL EXCERPT FOR HOOK",
                            "sim": 0.90,
                        }
                    ]
                )
            return _Cur([])

    class _Pool:
        @asynccontextmanager
        async def connection(self):
            yield _Conn()

    async def _fake_q(self, text):
        return [0.1] * 4

    monkeypatch.setattr(svc.Memd, "_embed_query", _fake_q)
    settings = types.SimpleNamespace(hook_min_sim_memory=0.2, hook_min_sim_doc=0.3)
    memd = svc.Memd(settings, pool=_Pool(), embedder=None)

    asyncio.run(
        memd._search(
            "ops query",
            scope="project:demo",
            kinds=("memory",),
            k=5,
            type="reference",
            tags=["ops"],
            tag_mode="all",
            conn=_Conn(),
            qvec=[0.1] * 4,
            count_access=False,
        )
    )
    mc_sql = [s for s in seen_sql if "FROM memory_chunks mc JOIN memories m" in s and "SELECT mc.id::text AS id" in s]
    assert mc_sql and all("m.type = %s::memory_type" in s and "m.tags @> %s::text[]" in s for s in mc_sql)

    recalled = asyncio.run(memd.hook_prompt("tell me about the target tail excerpt", None, None))
    assert "TARGET TAIL EXCERPT FOR HOOK" in recalled
    assert "IGNORED HEAD" not in recalled
