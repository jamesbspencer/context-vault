"""Unit tests for PostgresStore write paths (save_memory, update_memory, forget_memory)."""

from __future__ import annotations

import asyncio
import importlib
import sys
import types
from datetime import datetime, timezone
from typing import Any

import pytest

from memd.errors import MemdError


def _load_store_module(monkeypatch: pytest.MonkeyPatch):
    psycopg_mod = types.ModuleType("psycopg")
    psycopg_mod.__path__ = []
    psycopg_errors = types.ModuleType("psycopg.errors")
    unique_violation = type("UniqueViolation", (Exception,), {})
    psycopg_errors.UniqueViolation = unique_violation
    psycopg_mod.errors = psycopg_errors
    monkeypatch.setitem(sys.modules, "psycopg", psycopg_mod)
    monkeypatch.setitem(sys.modules, "psycopg.errors", psycopg_errors)

    monkeypatch.delitem(sys.modules, "memd.store", raising=False)
    mod = importlib.import_module("memd.store")
    return mod, unique_violation


class _FakeResult:
    def __init__(self, row: Any = None, rows: list[Any] | None = None):
        self._row = row
        self._rows = rows or []

    async def fetchone(self):
        return self._row

    async def fetchall(self):
        return self._rows


class _FakeConn:
    def __init__(self, handler):
        self._handler = handler
        self.executed: list[tuple[str, Any]] = []

    async def execute(self, sql: str, params: Any = None):
        norm = " ".join(sql.split())
        self.executed.append((norm, params))
        return self._handler(norm, params)

    def cursor(self):
        class _Cur:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            async def executemany(self, sql, params):
                pass

        return _Cur()

    def transaction(self):
        conn = self

        class _Tx:
            async def __aenter__(self):
                return conn

            async def __aexit__(self, *exc):
                return False

        return _Tx()


class _FakePool:
    def __init__(self, conn: _FakeConn):
        self._conn = conn

    def connection(self):
        conn = self._conn

        class _Ctx:
            async def __aenter__(self):
                return conn

            async def __aexit__(self, *exc):
                return False

        return _Ctx()


def test_save_memory_unique_violation_translated_to_memd_error(monkeypatch: pytest.MonkeyPatch):
    store_mod, unique_violation = _load_store_module(monkeypatch)

    def handler(sql: str, params: Any):
        if sql.startswith("SELECT status::text AS status FROM memories"):
            return _FakeResult(row=None)
        if sql.startswith("INSERT INTO memories"):
            raise unique_violation("duplicate key")
        raise AssertionError(f"unexpected SQL: {sql}")

    conn = _FakeConn(handler)
    store = store_mod.PostgresStore(_FakePool(conn))

    with pytest.raises(MemdError, match="already exists"):
        asyncio.run(
            store.save_memory(
                name="dup",
                type="project",
                description="desc",
                body="body",
                scope="global",
                source="manual",
                tags=[],
                expires_at=None,
                supersedes=None,
                embedding=[0.1, 0.2],
                chunk_pairs=[],
                created_at=None,
                force=True,
                dedup_threshold=0.95,
            )
        )


def test_save_memory_rejects_existing_and_detects_duplicate(monkeypatch: pytest.MonkeyPatch):
    store_mod, _ = _load_store_module(monkeypatch)

    # Archived existing row gives revive hint
    conn_arch = _FakeConn(lambda sql, _p: _FakeResult(row={"status": "archived"}))
    store_arch = store_mod.PostgresStore(_FakePool(conn_arch))
    with pytest.raises(MemdError, match="archived"):
        asyncio.run(
            store_arch.save_memory(
                name="old",
                type="project",
                description="desc",
                body="body",
                scope="global",
                source="manual",
                tags=[],
                expires_at=None,
                supersedes=None,
                embedding=[0.1],
                chunk_pairs=[],
                created_at=None,
                force=False,
                dedup_threshold=0.95,
            )
        )

    # Semantic duplicate above threshold returns {"duplicate": ...}
    def dup_handler(sql: str, _p: Any):
        if sql.startswith("SELECT status::text AS status FROM memories"):
            return _FakeResult(row=None)
        if "1 - (embedding <=>" in sql:
            return _FakeResult(row={"name": "existing", "scope": "global", "description": "similar", "sim": 0.98})
        raise AssertionError(f"unexpected SQL: {sql}")

    store_dup = store_mod.PostgresStore(_FakePool(_FakeConn(dup_handler)))
    res = asyncio.run(
        store_dup.save_memory(
            name="new",
            type="project",
            description="desc",
            body="body",
            scope="global",
            source="manual",
            tags=[],
            expires_at=None,
            supersedes=None,
            embedding=[0.1],
            chunk_pairs=[],
            created_at=None,
            force=False,
            dedup_threshold=0.95,
        )
    )
    assert "duplicate" in res
    assert res["duplicate"]["name"] == "existing"


def test_update_memory_optimistic_conflict_returns_none(monkeypatch: pytest.MonkeyPatch):
    store_mod, _ = _load_store_module(monkeypatch)
    t1 = datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc)
    t2 = datetime(2026, 12, 1, 10, 5, tzinfo=timezone.utc)
    row = {
        "id": "mem-1",
        "name": "fact",
        "scope": "global",
        "type": "project",
        "description": "d",
        "body": "b",
        "status": "active",
        "source": "manual",
        "tags": [],
        "expires_at": None,
        "supersedes": None,
        "updated_at": t2,
    }

    def handler(sql: str, _p: Any):
        assert "FOR NO KEY UPDATE" in sql
        return _FakeResult(row=row)

    conn = _FakeConn(handler)
    store = store_mod.PostgresStore(_FakePool(conn))

    res = asyncio.run(
        store.update_memory(
            name="fact",
            scope="global",
            expected_updated_at=t1,
            description="new desc",
            body="new body",
            type=None,
            status=None,
            tags=None,
            expires_at=None,
            clear_expiry=False,
            supersedes=None,
            clear_supersedes=False,
            embedding=[0.1],
            chunk_pairs=[],
            reason="concurrent edit check",
        )
    )
    assert res is None
    assert not any(sql.startswith("UPDATE memories") for sql, _ in conn.executed)


def test_forget_memory_locks_snapshots_and_archives(monkeypatch: pytest.MonkeyPatch):
    store_mod, _ = _load_store_module(monkeypatch)
    now = datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc)
    row = {
        "id": "mem-1",
        "name": "obsolete",
        "scope": "project:demo",
        "type": "project",
        "description": "old",
        "body": "body",
        "status": "active",
        "source": "manual",
        "tags": ["tmp"],
        "expires_at": None,
        "supersedes": None,
        "updated_at": now,
    }

    def handler(sql: str, _p: Any):
        if "FROM memories" in sql:
            assert "FOR NO KEY UPDATE" in sql
            return _FakeResult(row=row)
        return _FakeResult(row=None)

    conn = _FakeConn(handler)
    store = store_mod.PostgresStore(_FakePool(conn))

    res = asyncio.run(store.forget_memory("obsolete", "no longer needed", "project:demo"))
    assert res == {"name": "obsolete", "scope": "project:demo"}
    assert any("FOR NO KEY UPDATE" in sql for sql, _ in conn.executed)
    assert any("INSERT INTO memory_history" in sql for sql, _ in conn.executed)
    assert any("SET status='archived'" in sql for sql, _ in conn.executed)


def test_document_crud_methods_on_postgres_store(monkeypatch: pytest.MonkeyPatch):
    store_mod, _ = _load_store_module(monkeypatch)
    now = datetime(2026, 12, 30, 12, 0, tzinfo=timezone.utc)
    doc_row = {
        "id": "doc-1",
        "url": "https://example.com/a",
        "final_url": "https://example.com/a",
        "title": "Doc A",
        "scope": "global",
        "content_type": "text/html",
        "fetched_at": now,
        "status": "active",
        "tags": ["ref"],
        "note": None,
        "redactions": 0,
        "parent_id": None,
        "nsub": 1,
        "nchunks": 2,
    }
    chunk_rows = [{"ord": 0, "heading_path": "Intro", "text": "hello"}]

    def handler(sql: str, _p: Any):
        if "FROM documents d WHERE id = %s::uuid" in sql:
            return _FakeResult(row=doc_row)
        if "FROM chunks WHERE document_id = %s" in sql:
            return _FakeResult(rows=chunk_rows)
        if "FROM documents d WHERE" in sql:
            return _FakeResult(rows=[doc_row])
        if sql.startswith("UPDATE documents SET status='archived'"):
            res = _FakeResult()
            res.rowcount = 1
            return res
        raise AssertionError(f"unexpected SQL: {sql}")

    store = store_mod.PostgresStore(_FakePool(_FakeConn(handler)))

    doc, chunks = asyncio.run(store.get_document("doc-1"))
    assert doc["id"] == "doc-1"
    assert chunks == chunk_rows

    doc2, empty_chunks = asyncio.run(store.get_document("doc-1", chunks=[]))
    assert doc2["id"] == "doc-1"
    assert empty_chunks == []

    listed = asyncio.run(store.list_documents(scope="project:demo", tag="ref"))
    assert len(listed) == 1
    assert listed[0]["title"] == "Doc A"

    forgotten = asyncio.run(store.forget_document("doc-1", include_subpages=True))
    assert forgotten == {"status": "archived", "document_id": "doc-1", "subpages_archived": 1}

    # Missing active document raises MemdError
    def missing_handler(sql: str, _p: Any):
        res = _FakeResult()
        res.rowcount = 0
        return res

    missing_store = store_mod.PostgresStore(_FakePool(_FakeConn(missing_handler)))
    with pytest.raises(MemdError, match="no active document"):
        asyncio.run(missing_store.forget_document("missing-id"))


def test_postgres_store_document_ingest_helpers(monkeypatch: pytest.MonkeyPatch):
    store_mod, _ = _load_store_module(monkeypatch)
    existing = {"id": "doc-1", "content_hash": "abc", "status": "active", "nchunks": 2}

    def handler(sql: str, _p: Any):
        if "FROM documents d WHERE final_url = %s AND scope = %s" in sql:
            return _FakeResult(row=existing)
        if "WITH prev AS" in sql:
            return _FakeResult(row={"old_status": "archived"})
        raise AssertionError(f"unexpected SQL: {sql}")

    store = store_mod.PostgresStore(_FakePool(_FakeConn(handler)))
    found = asyncio.run(store.lookup_document_by_final_url("https://example.com/a", "global"))
    assert found == existing

    res = asyncio.run(
        store.mark_document_unchanged(
            existing,
            title="Doc A",
            final_url="https://example.com/a",
            tags=["ref"],
            note="note",
        )
    )
    assert res["status"] == "restored"
    assert res["chunks"] == 2
