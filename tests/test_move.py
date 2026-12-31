"""Unit tests for Memd.move() via FakeMemoryStore, PostgresStore lock/race checks, and server wiring."""

from __future__ import annotations

import ast
import asyncio
import types
from contextlib import asynccontextmanager
from pathlib import Path

import pytest

from conftest import load_service_module
from fake_store import FakeMemoryStore

SERVER_PATH = Path(__file__).resolve().parent.parent / "memd" / "server.py"


class _FakeUniqueViolation(Exception):
    pass


def _load_service_module(monkeypatch: pytest.MonkeyPatch):
    return load_service_module(monkeypatch, unique_violation=_FakeUniqueViolation)


def _make_svc(svc_mod, store: FakeMemoryStore):
    return svc_mod.Memd(types.SimpleNamespace(), pool=None, embedder=None, store=store)


def test_move_and_rename_relinks_and_reports_affected_backlinks(monkeypatch):
    svc_mod = _load_service_module(monkeypatch)
    store = FakeMemoryStore(
        rows=[
            {"id": "id-1", "scope": "global", "name": "shared-tip", "type": "project", "description": "d", "body": "Links [[peer]] and [[---]]."},
            {"id": "id-a", "scope": "project:a", "name": "caller-a", "type": "project", "description": "d", "body": "Uses [[shared-tip]]"},
            {"id": "id-b", "scope": "project:b", "name": "caller-b", "type": "project", "description": "d", "body": "Uses [[shared-tip]]"},
        ]
    )
    svc = _make_svc(svc_mod, store)

    out = asyncio.run(
        svc.move("shared-tip", "scope to project b", from_scope="global", to_scope="project:b", new_name="b-tip")
    )

    assert out["status"] == "moved"
    assert out["from"] == {"scope": "global", "name": "shared-tip"}
    assert out["memory"]["scope"] == "project:b"
    assert out["memory"]["name"] == "b-tip"
    assert out["affected_backlinks"] == ["project:a/caller-a", "project:b/caller-b"]

    # Cross-scope caller-a lost visibility and was re-linked; in-scope caller-b kept its backlink.
    assert ("id-a", "id-1") not in store.links
    assert ("id-b", "id-1") in store.links

    # History recorded the pre-move snapshot.
    assert len(store.history) == 1
    assert store.history[0]["reason"] == "move to project:b/b-tip: scope to project b"


def test_move_widening_to_global_without_rename_has_no_affected_backlinks(monkeypatch):
    svc_mod = _load_service_module(monkeypatch)
    store = FakeMemoryStore(
        rows=[
            {"id": "id-1", "scope": "project:a", "name": "tip", "type": "project", "description": "d", "body": "body"},
            {"id": "id-a", "scope": "project:a", "name": "caller-a", "type": "project", "description": "d", "body": "See [[tip]]"},
        ]
    )
    svc = _make_svc(svc_mod, store)

    out = asyncio.run(svc.move("tip", "promote to global", from_scope="project:a", to_scope="global"))
    assert out["status"] == "moved"
    assert "affected_backlinks" not in out
    assert ("id-a", "id-1") in store.links


def test_move_validation_and_secret_guard(monkeypatch):
    svc_mod = _load_service_module(monkeypatch)
    store = FakeMemoryStore(
        rows=[{"id": "id-1", "scope": "project:alpha", "name": "old-note", "type": "project", "description": "d", "body": "b"}]
    )
    svc = _make_svc(svc_mod, store)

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
    assert store.history == []


def test_move_noop_ambiguity_and_conflicts(monkeypatch):
    svc_mod = _load_service_module(monkeypatch)

    # No-op rename
    svc = _make_svc(
        svc_mod,
        FakeMemoryStore(rows=[{"id": "id-1", "scope": "global", "name": "foo", "type": "project", "description": "d", "body": "b"}]),
    )
    with pytest.raises(svc_mod.MemdError, match="no change: 'foo' is already at global/foo"):
        asyncio.run(svc.move("foo", "cleanup", new_name="Foo"))

    # Ambiguous from_scope error references from_scope (not scope)
    svc_ambig = _make_svc(
        svc_mod,
        FakeMemoryStore(
            rows=[
                {"id": "id-1", "scope": "global", "name": "dup", "type": "project", "description": "d", "body": "b"},
                {"id": "id-2", "scope": "project:a", "name": "dup", "type": "project", "description": "d", "body": "b"},
            ]
        ),
    )
    with pytest.raises(svc_mod.MemdError, match="pass from_scope"):
        asyncio.run(svc_ambig.move("dup", "rename", new_name="dup-2"))

    # Conflict with archived memory mentions archived status
    svc_arch = _make_svc(
        svc_mod,
        FakeMemoryStore(
            rows=[
                {"id": "id-1", "scope": "global", "name": "foo", "type": "project", "description": "d", "body": "b"},
                {"id": "id-2", "scope": "global", "name": "bar", "type": "project", "description": "d", "body": "b", "status": "archived"},
            ]
        ),
    )
    with pytest.raises(svc_mod.MemdError, match=r"\(status: archived\)"):
        asyncio.run(svc_arch.move("foo", "rename", new_name="bar"))


def test_postgres_store_move_uses_no_key_update_and_maps_unique_violation(monkeypatch):
    svc_mod = _load_service_module(monkeypatch)
    queries: list[str] = []

    class _Cur:
        def __init__(self, one=None):
            self._one = one

        async def fetchone(self):
            return self._one

        async def fetchall(self):
            return []

    class _Conn:
        @asynccontextmanager
        async def transaction(self):
            yield

        async def execute(self, sql: str, params=()):
            queries.append(sql)
            if "FROM memories WHERE name = %s AND scope = %s" in sql:
                return _Cur(
                    one={
                        "id": "id-1",
                        "scope": "global",
                        "name": "foo",
                        "type": "project",
                        "description": "d",
                        "body": "b",
                        "status": "active",
                        "source": "manual",
                        "tags": [],
                        "created_at": None,
                        "updated_at": None,
                        "access_count": 0,
                    }
                )
            if sql.startswith("UPDATE memories SET scope = %s, name = %s"):
                raise svc_mod.psycopg.errors.UniqueViolation("duplicate key")
            return _Cur(one=None)

    class _Pool:
        @asynccontextmanager
        async def connection(self):
            yield _Conn()

    store = svc_mod.PostgresStore(_Pool())
    with pytest.raises(svc_mod.MemdError, match="already exists in scope global"):
        asyncio.run(store.move_memory(source_name="foo", reason="rename", from_scope="global", to_scope=None, target_name="bar"))

    lock_queries = [sql for sql in queries if "FOR NO KEY UPDATE" in sql]
    assert len(lock_queries) == 1
    assert not any("FOR UPDATE" in sql for sql in queries)


def test_server_wires_memd_move_tool_and_rpc_op():
    tree = ast.parse(SERVER_PATH.read_text(encoding="utf-8"))
    move_fn = next(
        n for n in ast.walk(tree) if isinstance(n, ast.AsyncFunctionDef) and n.name == "memd_move"
    )
    params = [a.arg for a in move_fn.args.args]
    assert params == ["name", "reason", "from_scope", "to_scope", "new_name", "ctx"]

    rpc_ops_node = next(
        n.value
        for n in tree.body
        if isinstance(n, ast.Assign)
        and any(isinstance(t, ast.Name) and t.id == "RPC_OPS" for t in n.targets)
    )
    assert isinstance(rpc_ops_node, ast.Dict)
    keys = {k.value for k in rpc_ops_node.keys if isinstance(k, ast.Constant)}
    assert "move" in keys


def test_fake_store_crud_history_and_restore_roundtrip(monkeypatch):
    svc_mod = _load_service_module(monkeypatch)
    store = FakeMemoryStore()
    settings = types.SimpleNamespace(dedup_threshold=0.92)
    svc = svc_mod.Memd(settings, pool=None, embedder=None, store=store)

    async def _fake_prepare(desc, body):
        return [0.0], []

    svc._prepare_memory_embeddings = _fake_prepare

    saved = asyncio.run(
        svc.save("alpha-note", "project", "Initial desc", "Initial body", "project:a", tags=["Ops", "k8s"])
    )
    assert saved["status"] == "saved"
    assert saved["memory"]["tags"] == ["ops", "k8s"]
    saved["memory"]["tags"].append("mutated")

    fetched_raw = asyncio.run(store.get_memory("alpha-note", scope="project:a"))
    # Pre-increment value returned (matches PostgresStore); mutated caller list did not leak.
    assert fetched_raw["memory"]["access_count"] == 0
    assert fetched_raw["memory"]["tags"] == ["ops", "k8s"]
    assert asyncio.run(store.get_memory("alpha-note", scope="project:a", count_access=False))["memory"]["access_count"] == 1
    assert asyncio.run(svc.get("alpha-note", scope="project:a", count_access=False))["tags"] == ["ops", "k8s"]

    asyncio.run(svc.update("alpha-note", scope="project:a", description="New desc", tags=["ops"], reason="edit"))
    hist = asyncio.run(svc.history("alpha-note", scope="project:a"))
    assert len(hist["versions"]) == 1
    ver = hist["versions"][0]["version"]

    restored = asyncio.run(svc.restore("alpha-note", ver, scope="project:a"))
    assert restored["memory"]["description"] == "Initial desc"
    assert restored["memory"]["tags"] == ["ops", "k8s"]

    with pytest.raises(svc_mod.MemdError, match="tag_mode"):
        asyncio.run(
            store.list_memories(
                scope=None,
                type=None,
                status="active",
                exact_scope=False,
                tags=["ops"],
                tag_mode="xor",
                include_expired=False,
                since_dt=None,
                until_dt=None,
            )
        )

    assert len(asyncio.run(svc.list(scope="project:a", tags=["ops"], tag_mode="all"))) == 1
    archived = asyncio.run(svc.forget("alpha-note", "done", scope="project:a"))
    assert archived == {"status": "archived", "name": "alpha-note", "scope": "project:a"}
    assert asyncio.run(svc.list(scope="project:a")) == []


def test_fake_store_stats_backfill_and_dream_report(monkeypatch):
    from datetime import datetime, timedelta, timezone

    from memd import chunker

    svc_mod = _load_service_module(monkeypatch)
    old_ts = datetime.now(timezone.utc) - timedelta(days=120)
    store = FakeMemoryStore(
        rows=[
            {
                "id": "id-old",
                "scope": "global",
                "name": "stale-note",
                "type": "reference",
                "description": "Old note",
                "body": "See [[missing-target]] " + ("word " * 600),
                "updated_at": old_ts,
            },
            {"id": "id-arch", "scope": "global", "name": "gone", "type": "project", "description": "d", "body": "b", "status": "archived"},
        ]
    )
    svc = svc_mod.Memd(types.SimpleNamespace(dedup_threshold=0.92), pool=None, embedder=None, store=store)

    async def _fake_prepare(desc, body):
        return [0.0], [(chunker.Chunk(heading_path="", text=body[:50]), [0.0])]

    async def _fake_embed_query(text):
        return [0.0]

    svc._prepare_memory_embeddings = _fake_prepare
    svc._embed_query = _fake_embed_query

    stats = asyncio.run(svc.stats())
    assert stats["memories"] == 1
    assert stats["archived"] == 1

    bf = asyncio.run(svc.backfill_memory_chunks())
    assert bf["chunked"] == 1
    assert bf["chunks_created"] == 1
    assert asyncio.run(store.apply_memory_chunks("id-old", old_ts + timedelta(seconds=1), [0.0], [])) is False

    report = asyncio.run(svc.dream_report(stale_days=90))
    assert report["active_memories"] == 1
    assert report["broken_link_count"] == 1
    assert len(report["stale_memories"]) == 1
    assert report["stale_memories"][0]["name"] == "stale-note"

    hits = asyncio.run(svc.search("missing-target", scope="global", k=5))
    assert len(hits) == 1
    assert hits[0]["name"] == "stale-note"
