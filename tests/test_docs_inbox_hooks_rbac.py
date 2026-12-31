"""RBAC and user-isolation tests for documents, inbox, hooks, stats, backfill, and dream_report (#54)."""

from __future__ import annotations

import asyncio
import types
from typing import Any

import pytest
from fake_store import FakeMemoryStore
from test_move import _load_service_module

from memd.errors import MemdError
from memd.policy import BOOTSTRAP_ADMIN, Principal


class _RecordingStore(FakeMemoryStore):
    """FakeMemoryStore with lightweight document/hook/inbox recording hooks."""

    def __init__(self, rows: list[dict[str, Any]] | None = None):
        super().__init__(rows=rows)
        self.docs: dict[str, dict[str, Any]] = {}
        self.hook_calls: list[tuple[str, dict[str, Any]]] = []
        self.inbox_calls: list[tuple[str, dict[str, Any]]] = []
        self.doc_list_calls: list[dict[str, Any]] = []

    async def get_document(self, document_id: str, chunks: list[int] | None = None):
        doc = self.docs.get(document_id)
        if not doc:
            raise MemdError(f"no document {document_id}")
        return doc, []

    async def list_documents(
        self,
        *,
        scope: str | None = None,
        tag: str | None = None,
        status: str = "active",
        allowed_scopes: frozenset[str] | None = None,
        owner_user_slug: str | None = None,
    ):
        self.doc_list_calls.append(
            {"scope": scope, "allowed_scopes": allowed_scopes, "owner_user_slug": owner_user_slug}
        )
        return [
            d
            for d in self.docs.values()
            if (allowed_scopes is None or d["scope"] in allowed_scopes)
            and (not d["scope"].startswith("user:") or d["scope"] == f"user:{owner_user_slug}")
        ]

    async def forget_document(
        self,
        document_id: str,
        *,
        include_subpages: bool = True,
        expected_scope: str | None = None,
        updated_by: str | None = None,
    ):
        self.docs[document_id]["status"] = "archived"
        self.docs[document_id]["updated_by"] = updated_by
        return {"status": "archived", "document_id": document_id, "subpages_archived": 0}

    async def hook_session_start(self, memo_cache, project_key, **kw):
        self.hook_calls.append(("session_start", {"project_key": project_key, **kw}))
        return "<memd-context/>"

    async def hook_prompt(self, memo_cache, embed_query, search_fn, settings, prompt, project_key, session_id, **kw):
        self.hook_calls.append(("prompt", {"project_key": project_key, "session_id": session_id, **kw}))
        return ""

    async def inbox_add(self, memo_cache, session_id, transcript_path, **kw):
        self.inbox_calls.append(("add", {"session_id": session_id, **kw}))
        return {"status": "queued", "session_id": session_id}

    async def inbox_review(self, settings, **kw):
        self.inbox_calls.append(("review", dict(kw)))
        return {"sessions": [], "auto_skipped_short_sessions": 0, "pending_after_these": 0}

    async def inbox_done(self, session_ids, *, user_id=None):
        self.inbox_calls.append(("done", {"session_ids": session_ids, "user_id": user_id}))
        return {"status": "done", "marked": len(session_ids)}


def _make_svc(svc_mod, store: _RecordingStore, principal: Principal):
    settings = types.SimpleNamespace(
        dedup_threshold=0.95,
        crawl_max_pages=10,
        crawl_depth=1,
        docs_dir="/tmp/nonexistent-docs",
        local_max_files=10,
        max_text_bytes=100_000,
        max_chunks=100,
    )
    embedder = types.SimpleNamespace(
        query=lambda text: [0.0, 1.0],
        passages=lambda texts: [[0.0, 1.0] for _ in texts],
    )
    return svc_mod.Memd(settings, object(), embedder, store=store, principal=principal)


def test_docs_ingest_list_get_forget_rbac(monkeypatch):
    svc_mod = _load_service_module(monkeypatch)
    store = _RecordingStore()
    doc_alice = "11111111-1111-1111-1111-111111111111"
    doc_bob = "22222222-2222-2222-2222-222222222222"
    doc_global = "33333333-3333-3333-3333-333333333333"
    base_doc = {
        "final_url": "https://example.com/p",
        "title": "T",
        "status": "active",
        "fetched_at": None,
        "tags": [],
        "note": None,
        "redactions": 0,
        "parent_id": None,
        "nsub": 0,
        "nchunks": 1,
    }
    store.docs = {
        doc_alice: {**base_doc, "id": doc_alice, "scope": "user:alice"},
        doc_bob: {**base_doc, "id": doc_bob, "scope": "user:bob"},
        doc_global: {**base_doc, "id": doc_global, "scope": "global"},
    }

    alice_p = Principal(
        user_id="uid-alice",
        slug="alice",
        instance_role="member",
        team_roles={"alpha": "editor", "gamma": "viewer"},
        team_projects={"shared": "alpha"},
    )
    ro_alice_p = Principal(user_id="uid-alice", slug="alice", instance_role="member", read_only=True)
    root_p = Principal(user_id="uid-root", slug="root", instance_role="admin")

    alice = _make_svc(svc_mod, store, alice_p)
    ro_alice = _make_svc(svc_mod, store, ro_alice_p)
    root = _make_svc(svc_mod, store, root_p)

    # ingest_url & ingest_local enforce write access before I/O
    for svc, bad_scope in (
        (alice, "global"),
        (alice, "user:bob"),
        (alice, "team:gamma"),
        (ro_alice, "user:alice"),
        (root, "user:alice"),
    ):
        with pytest.raises(MemdError, match="forbidden"):
            asyncio.run(svc.ingest_url("https://example.com", scope=bad_scope))
        with pytest.raises(MemdError, match="forbidden"):
            asyncio.run(svc.ingest_local("note.md", scope=bad_scope))

    # doc_get hides unauthorized UUIDs without leaking scope names
    assert asyncio.run(alice.doc_get(doc_alice))["document_id"] == doc_alice
    with pytest.raises(MemdError, match=f"no document {doc_bob}"):
        asyncio.run(alice.doc_get(doc_bob))
    with pytest.raises(MemdError, match=f"no document {doc_alice}"):
        asyncio.run(root.doc_get(doc_alice))

    # doc_search enforces scope visibility
    with pytest.raises(MemdError, match="no read access"):
        asyncio.run(alice.doc_search("q", scope="user:bob"))

    # doc_list intersects omitted scope and denies unauthorized explicit scope
    listed = {d["document_id"] for d in asyncio.run(alice.doc_list())}
    assert listed == {doc_alice, doc_global}
    with pytest.raises(MemdError, match="no read access"):
        asyncio.run(alice.doc_list(scope="user:bob"))
    admin_listed = {d["document_id"] for d in asyncio.run(root.doc_list())}
    assert admin_listed == {doc_global}

    # doc_forget enforces write access, read_only check, and records updated_by
    with pytest.raises(MemdError, match="no write access"):
        asyncio.run(alice.doc_forget(doc_global))
    with pytest.raises(MemdError, match=f"no active document {doc_alice}"):
        asyncio.run(root.doc_forget(doc_alice))
    with pytest.raises(MemdError, match="read-only"):
        asyncio.run(ro_alice.doc_forget(doc_alice))
    assert asyncio.run(alice.doc_forget(doc_alice))["status"] == "archived"
    assert store.docs[doc_alice]["updated_by"] == "uid-alice"


def test_inbox_hooks_stats_backfill_and_dream_report_isolation(monkeypatch):
    svc_mod = _load_service_module(monkeypatch)
    store = _RecordingStore(
        rows=[
            {"id": "id-g", "scope": "global", "name": "g", "type": "feedback", "description": "d", "body": "b"},
            {"id": "id-a", "scope": "user:alice", "name": "a", "type": "user", "description": "d", "body": "b"},
            {"id": "id-b", "scope": "user:bob", "name": "b", "type": "user", "description": "d", "body": "b"},
        ]
    )
    alice_p = Principal(
        user_id="uid-alice",
        slug="alice",
        instance_role="member",
        team_roles={"alpha": "editor"},
        team_projects={"shared": "alpha"},
    )
    ro_alice_p = Principal(user_id="uid-alice", slug="alice", instance_role="member", read_only=True)
    root_p = Principal(user_id="uid-root", slug="root", instance_role="admin")

    alice = _make_svc(svc_mod, store, alice_p)
    ro_alice = _make_svc(svc_mod, store, ro_alice_p)
    boot = _make_svc(svc_mod, store, BOOTSTRAP_ADMIN)
    root = _make_svc(svc_mod, store, root_p)

    # Inbox ops pass caller user_id (NULL for bootstrap) and reject mutating calls from read_only
    asyncio.run(alice.inbox_add("s1", "/tmp/t.jsonl", project_key="shared"))
    asyncio.run(alice.inbox_review())
    asyncio.run(alice.inbox_done(["s1"]))
    asyncio.run(boot.inbox_add("s2", "/tmp/t2.jsonl"))
    assert [c[1]["user_id"] for c in store.inbox_calls] == ["uid-alice", "uid-alice", "uid-alice", None]
    with pytest.raises(MemdError, match="read-only"):
        asyncio.run(ro_alice.inbox_add("s3", "/tmp/t.jsonl"))
    with pytest.raises(MemdError, match="read-only"):
        asyncio.run(ro_alice.inbox_done(["s1"]))
    with pytest.raises(MemdError, match="read-only"):
        asyncio.run(ro_alice.inbox_review())
    with pytest.raises(MemdError, match="read-only"):
        asyncio.run(ro_alice.inbox_review(retry_unreadable=True))
    with pytest.raises(MemdError, match="read-only"):
        asyncio.run(ro_alice.inbox_review(dismiss_unreadable=True))

    # Hooks forward user_id, allowed_scopes, and read_only
    expected_alice_scopes = frozenset({"global", "user:alice", "team:alpha", "project:shared"})
    asyncio.run(alice.hook_session_start("shared", session_id="s1"))
    asyncio.run(alice.hook_prompt("tell me about my preferences please", "shared", "s1"))
    asyncio.run(ro_alice.hook_session_start("shared", session_id="s1"))
    assert store.hook_calls[0][1]["user_id"] == "uid-alice"
    assert store.hook_calls[0][1]["allowed_scopes"] == expected_alice_scopes
    assert store.hook_calls[0][1]["read_only"] is False
    assert store.hook_calls[1][1]["user_id"] == "uid-alice"
    assert store.hook_calls[1][1]["allowed_scopes"] == expected_alice_scopes
    assert store.hook_calls[2][1]["read_only"] is True

    # stats reflects only authorized scopes (never user:bob)
    assert asyncio.run(alice.stats())["memories"] == 2
    assert asyncio.run(root.stats())["memories"] == 1
    assert asyncio.run(boot.stats())["memories"] == 1

    # backfill_memory_chunks enforces writable & scope checks and counts writable rows only
    with pytest.raises(MemdError, match="read-only"):
        asyncio.run(ro_alice.backfill_memory_chunks())
    with pytest.raises(MemdError, match="no write access"):
        asyncio.run(alice.backfill_memory_chunks(scope="global"))
    assert asyncio.run(alice.backfill_memory_chunks())["scanned"] == 1

    # dream_report scans only authorized scopes and rejects forbidden explicit scope
    rep = asyncio.run(alice.dream_report())
    assert rep["active_memories"] == 2
    rep_admin = asyncio.run(root.dream_report())
    assert rep_admin["active_memories"] == 1
    with pytest.raises(MemdError, match="no read access"):
        asyncio.run(alice.dream_report(scope="user:bob"))
    with pytest.raises(MemdError, match="no read access"):
        asyncio.run(root.dream_report(scope="user:alice"))
