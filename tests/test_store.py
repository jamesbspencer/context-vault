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
    def __init__(self, row: Any = None, rows: list[Any] | None = None, rowcount: int = 1):
        self._row = row
        self._rows = rows or []
        self.rowcount = rowcount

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
        if "pg_advisory_xact_lock" in norm:
            return _FakeResult()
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


def test_postgres_store_hybrid_search_filters_dedup_and_access_count(monkeypatch: pytest.MonkeyPatch):
    store_mod, _ = _load_store_module(monkeypatch)
    now = datetime(2026, 12, 1, tzinfo=timezone.utc)
    since_dt = datetime(2026, 11, 1, tzinfo=timezone.utc)
    until_dt = datetime(2026, 12, 31, tzinfo=timezone.utc)

    mem_row = {
        "id": "00000000-0000-0000-0000-000000000001",
        "name": "m1",
        "scope": "project:demo",
        "type": "project",
        "description": "parent memory",
        "body": "full body",
        "status": "active",
        "source": "manual",
        "tags": ["alpha"],
        "created_at": now,
        "updated_at": now,
        "expires_at": None,
        "access_count": 0,
        "last_accessed_at": None,
        "sim": 0.5,
    }
    mc_row = {
        **mem_row,
        "chunk_id": "00000000-0000-0000-0000-000000000011",
        "chunk_text": "winning chunk excerpt",
        "sim": 0.9,
    }
    doc_row = {
        "id": "00000000-0000-0000-0000-000000000021",
        "document_id": "00000000-0000-0000-0000-000000000099",
        "ord": 0,
        "heading_path": "Intro",
        "text": "doc chunk",
        "title": "Doc A",
        "final_url": "https://example.com/a",
        "scope": "project:demo",
        "sim": 0.7,
    }

    def handler(sql: str, _params: Any):
        if "SELECT id::text AS id FROM memories WHERE" in sql:
            return _FakeResult(rows=[{"id": mem_row["id"]}])
        if "SELECT mc.id::text AS id FROM memory_chunks mc" in sql:
            return _FakeResult(rows=[{"id": mc_row["chunk_id"]}])
        if "SELECT c.id::text AS id FROM chunks c" in sql:
            return _FakeResult(rows=[{"id": doc_row["id"]}])
        if "FROM memories WHERE id = ANY(" in sql:
            return _FakeResult(rows=[mem_row])
        if "FROM memory_chunks mc JOIN memories m" in sql:
            return _FakeResult(rows=[mc_row])
        if "FROM chunks c JOIN documents d" in sql:
            return _FakeResult(rows=[doc_row])
        if sql.startswith("WITH hit AS (SELECT id FROM memories"):
            return _FakeResult()
        raise AssertionError(f"unexpected SQL: {sql}")

    conn = _FakeConn(handler)
    store = store_mod.PostgresStore(_FakePool(conn))
    hits = asyncio.run(
        store.hybrid_search(
            query="demo query",
            scope="project:demo",
            kinds=("memory", "doc"),
            k=5,
            type="project",
            min_sim={"memory": 0.4, "doc": 0.6},
            exclude=set(),
            qvec=[0.0],
            count_access=True,
            tags=["alpha"],
            tag_mode="all",
            include_expired=False,
            since_dt=since_dt,
            until_dt=until_dt,
        )
    )

    assert len(hits) == 2
    mem_hit = next(h for h in hits if h.kind == "memory")
    doc_hit = next(h for h in hits if h.kind == "doc")
    assert mem_hit.excerpt == "winning chunk excerpt"
    assert mem_hit.similarity == pytest.approx(0.9)
    assert doc_hit.id == doc_row["id"]

    # Verify alias prefixing for memories (unprefixed), memory_chunks (m.), and chunks (d.)
    sqls = [sql for sql, _ in conn.executed]
    mem_cand_sql = next(s for s in sqls if "SELECT id::text AS id FROM memories WHERE" in s)
    mc_cand_sql = next(s for s in sqls if "SELECT mc.id::text AS id FROM memory_chunks mc" in s)
    doc_cand_sql = next(s for s in sqls if "SELECT c.id::text AS id FROM chunks c" in s)
    assert "AND type = %s::memory_type" in mem_cand_sql and "AND tags @>" in mem_cand_sql
    assert "AND m.type = %s::memory_type" in mc_cand_sql and "AND m.tags @>" in mc_cand_sql
    assert "AND d.tags @>" in doc_cand_sql and "AND d.fetched_at >=" in doc_cand_sql
    assert any(s.startswith("WITH hit AS (SELECT id FROM memories") for s in sqls)

    # Verify min_sim, exclude, and count_access=False suppress the UPDATE
    conn2 = _FakeConn(handler)
    store2 = store_mod.PostgresStore(_FakePool(conn2))
    filtered = asyncio.run(
        store2.hybrid_search(
            query="demo query",
            scope="project:demo",
            kinds=("memory", "doc"),
            k=5,
            type=None,
            min_sim={"memory": 0.95, "doc": 0.5},
            exclude={doc_row["id"]},
            qvec=[0.0],
            count_access=False,
            tags=None,
            tag_mode="any",
            include_expired=True,
            since_dt=None,
            until_dt=None,
        )
    )
    assert filtered == []
    assert not any(s.startswith("UPDATE memories SET access_count") for s, _ in conn2.executed)


def test_postgres_store_users_teams_tokens_and_project_owners(monkeypatch: pytest.MonkeyPatch):
    store_mod, unique_violation = _load_store_module(monkeypatch)
    now = datetime(2026, 12, 31, 12, 0, tzinfo=timezone.utc)
    uid = "11111111-1111-1111-1111-111111111111"
    tid = "22222222-2222-2222-2222-222222222222"
    tok_id = "33333333-3333-3333-3333-333333333333"

    # Users: create, duplicate UniqueViolation, list, get (slug/uuid), deactivate (revokes tokens)
    def user_handler(sql: str, params: Any):
        if sql.startswith("INSERT INTO users"):
            if params[0] == "dup":
                raise unique_violation("duplicate")
            return _FakeResult(row={"id": uid, "slug": params[0], "display_name": params[1], "role": params[2], "active": True, "created_at": now})
        if sql.startswith("SELECT id::text AS id, slug, display_name, role, active, created_at FROM users"):
            if "WHERE active = true" in sql or "ORDER BY slug" in sql:
                return _FakeResult(rows=[{"id": uid, "slug": "alice", "display_name": "Alice", "role": "member", "active": True, "created_at": now}])
            return _FakeResult(row={"id": uid, "slug": "alice", "display_name": "Alice", "role": "member", "active": True, "created_at": now})
        if sql.startswith("UPDATE users SET active = false"):
            return _FakeResult(row={"id": uid, "slug": "alice", "display_name": "Alice", "role": "member", "active": False, "created_at": now})
        if sql.startswith("UPDATE api_tokens SET revoked_at = now() WHERE user_id = %s::uuid"):
            return _FakeResult(rowcount=1)
        raise AssertionError(f"unexpected SQL: {sql}")

    uconn = _FakeConn(user_handler)
    store = store_mod.PostgresStore(_FakePool(uconn))
    created = asyncio.run(store.create_user(slug="alice", display_name="Alice", role="member"))
    assert created["slug"] == "alice"
    with pytest.raises(MemdError, match="already exists"):
        asyncio.run(store.create_user(slug="dup"))
    with pytest.raises(MemdError, match="control characters"):
        asyncio.run(store.create_user(slug="alice", display_name="bad\nname"))
    assert len(asyncio.run(store.list_users(include_inactive=False))) == 1
    assert any("WHERE active = true" in s for s, _ in uconn.executed)
    assert asyncio.run(store.get_user("alice"))["id"] == uid
    assert asyncio.run(store.get_user(uid))["slug"] == "alice"
    assert any("WHERE id = %s::uuid" in s for s, _ in uconn.executed)
    assert asyncio.run(store.deactivate_user("alice"))["active"] is False
    assert any("UPDATE api_tokens SET revoked_at = now() WHERE user_id = %s::uuid" in s for s, _ in uconn.executed)

    # Teams & memberships
    def team_handler(sql: str, params: Any):
        if sql.startswith("INSERT INTO teams"):
            if params[0] == "dup":
                raise unique_violation("duplicate")
            return _FakeResult(row={"id": tid, "slug": params[0], "display_name": params[1], "created_at": now})
        if sql.startswith("SELECT id::text AS id, slug, display_name, created_at FROM teams"):
            return _FakeResult(rows=[{"id": tid, "slug": "core", "display_name": "Core", "created_at": now}])
        if sql.startswith("SELECT id::text AS id FROM teams"):
            return _FakeResult(row={"id": tid})
        if sql.startswith("SELECT id::text AS id, active FROM users"):
            return _FakeResult(row={"id": uid, "active": True})
        if sql.startswith("SELECT id::text AS id FROM users"):
            return _FakeResult(row={"id": uid})
        if sql.startswith("INSERT INTO team_members"):
            return _FakeResult()
        if sql.startswith("DELETE FROM team_members"):
            return _FakeResult(rowcount=1)
        raise AssertionError(f"unexpected SQL: {sql}")

    tconn = _FakeConn(team_handler)
    tstore = store_mod.PostgresStore(_FakePool(tconn))
    assert asyncio.run(tstore.create_team(slug="core", display_name="Core"))["slug"] == "core"
    with pytest.raises(MemdError, match="already exists"):
        asyncio.run(tstore.create_team(slug="dup"))
    assert asyncio.run(tstore.list_teams())[0]["slug"] == "core"
    member = asyncio.run(tstore.add_team_member(team_slug="core", user_slug="alice", role="editor"))
    assert member["role"] == "editor"
    assert any("ON CONFLICT (team_id, user_id) DO UPDATE SET role" in s for s, _ in tconn.executed)
    assert asyncio.run(tstore.remove_team_member(team_slug="core", user_slug="alice")) is True

    # Tokens: issue stores hash & prefix (never raw), lookup updates last_used_at and loads grants
    lookup_role = {"role": "member"}

    def tok_handler(sql: str, params: Any):
        if sql.startswith("SELECT id::text AS id, active FROM users"):
            return _FakeResult(row={"id": uid, "active": params[0] != "inactive"})
        if sql.startswith("INSERT INTO api_tokens"):
            return _FakeResult(
                row={
                    "id": tok_id,
                    "user_id": params[0],
                    "token_prefix": params[2],
                    "label": params[3],
                    "read_only": params[4],
                    "expires_at": params[5],
                    "revoked_at": None,
                    "last_used_at": None,
                    "created_at": now,
                }
            )
        if sql.startswith("SELECT t.id::text AS token_id, u.id::text AS user_id"):
            return _FakeResult(
                row={
                    "token_id": tok_id,
                    "user_id": uid,
                    "slug": "alice",
                    "display_name": "Alice",
                    "instance_role": lookup_role["role"],
                    "read_only": True,
                    "token_prefix": "memd_1234567",
                    "label": "ci",
                    "expires_at": None,
                    "last_used_at": now,
                }
            )
        if sql.startswith("UPDATE api_tokens SET last_used_at = now()"):
            return _FakeResult(row={"last_used_at": now})
        if "FROM team_members m JOIN teams tm" in sql:
            return _FakeResult(rows=[{"team_slug": "core", "role": "viewer"}])
        if "SELECT key FROM project_owners WHERE owner_user_id = %s::uuid" in sql:
            return _FakeResult(rows=[{"key": "solo"}])
        if "FROM project_owners po JOIN teams tm" in sql:
            return _FakeResult(rows=[{"key": "shared", "team_slug": "core"}])
        if sql.startswith("SELECT t.id::text AS id, t.user_id::text AS user_id"):
            return _FakeResult(rows=[{"id": tok_id, "user_id": uid, "user_slug": "alice", "token_prefix": "memd_1234567"}])
        if sql.startswith("UPDATE api_tokens") and "SET revoked_at = now()" in sql:
            return _FakeResult(rowcount=1)
        raise AssertionError(f"unexpected SQL: {sql}")

    tok_conn = _FakeConn(tok_handler)
    tok_store = store_mod.PostgresStore(_FakePool(tok_conn))
    raw, meta = asyncio.run(tok_store.issue_token(user_slug="alice", label="ci", read_only=True))
    assert raw.startswith("memd_")
    assert meta["token_prefix"] == raw[:12]
    assert "token_hash" not in meta
    insert_params = next(p for s, p in tok_conn.executed if s.startswith("INSERT INTO api_tokens"))
    assert raw not in insert_params
    assert insert_params[1] == store_mod.hash_token(raw)
    assert any("FOR SHARE" in s for s, _ in tok_conn.executed if "SELECT id::text AS id, active FROM users" in s)

    with pytest.raises(MemdError, match="inactive"):
        asyncio.run(tok_store.issue_token(user_slug="inactive"))
    with pytest.raises(MemdError, match="timezone-aware"):
        asyncio.run(tok_store.issue_token(user_slug="alice", expires_at=datetime(2027, 1, 1)))

    # Non-memd_ token & lone surrogate fail fast without DB query
    before = len(tok_conn.executed)
    assert asyncio.run(tok_store.lookup_token("not-a-memd-token")) is None
    assert asyncio.run(tok_store.lookup_token("memd_\ud800")) is None
    assert len(tok_conn.executed) == before

    found = asyncio.run(tok_store.lookup_token(raw))
    assert found is not None
    assert found["team_roles"] == {"core": "viewer"}
    assert found["owned_projects"] == frozenset({"solo"})
    assert found["team_projects"] == {"shared": "core"}
    assert "token_hash" not in found
    lookup_sql, lookup_params = next((s, p) for s, p in tok_conn.executed if s.startswith("SELECT t.id::text AS token_id"))
    assert "u.active = true" in lookup_sql
    assert "t.revoked_at IS NULL" in lookup_sql
    assert "t.expires_at IS NULL OR t.expires_at > now()" in lookup_sql
    assert lookup_params == (store_mod.hash_token(raw),)
    update_sql, update_params = next((s, p) for s, p in tok_conn.executed if "SET last_used_at = now()" in s)
    assert "60 seconds" in update_sql
    assert update_params == (tok_id,)

    # Fresh token (conditional UPDATE returns no row) keeps original last_used_at
    prior_ts = datetime(2026, 1, 1, tzinfo=timezone.utc)

    def fresh_handler(sql: str, params: Any):
        if sql.startswith("SELECT t.id::text AS token_id, u.id::text AS user_id"):
            return _FakeResult(
                row={
                    "token_id": tok_id,
                    "user_id": uid,
                    "slug": "alice",
                    "display_name": "Alice",
                    "instance_role": "member",
                    "read_only": True,
                    "token_prefix": "memd_1234567",
                    "label": "ci",
                    "expires_at": None,
                    "last_used_at": prior_ts,
                }
            )
        if sql.startswith("UPDATE api_tokens SET last_used_at = now()"):
            return _FakeResult(row=None)
        return tok_handler(sql, params)

    fresh_store = store_mod.PostgresStore(_FakePool(_FakeConn(fresh_handler)))
    fresh_found = asyncio.run(fresh_store.lookup_token(raw))
    assert fresh_found is not None
    assert fresh_found["last_used_at"] == prior_ts

    # Admin lookup_token loads all team-owned projects (without JOIN team_members)
    lookup_role["role"] = "admin"
    admin_found = asyncio.run(tok_store.lookup_token(raw))
    assert admin_found is not None and admin_found["team_projects"] == {"shared": "core"}
    assert any(
        s == "SELECT po.key, tm.slug AS team_slug FROM project_owners po JOIN teams tm ON tm.id = po.team_id"
        for s, _ in tok_conn.executed
    )

    listed = asyncio.run(tok_store.list_tokens(user_slug="alice"))
    assert len(listed) == 1 and "token_hash" not in listed[0]
    assert len(asyncio.run(tok_store.list_tokens(include_revoked=True))) == 1
    assert asyncio.run(tok_store.revoke_token(tok_id, user_slug="alice")) is True
    assert asyncio.run(tok_store.revoke_token(tok_id)) is True
    with pytest.raises(MemdError, match="token id"):
        asyncio.run(tok_store.revoke_token("not-a-uuid"))

    # Project owners: assign user, assign team, reject both, clear
    def po_handler(sql: str, params: Any):
        if sql.startswith("SELECT id::text AS id, active FROM users"):
            return _FakeResult(row={"id": uid, "active": True})
        if sql.startswith("SELECT id::text AS id FROM teams"):
            return _FakeResult(row={"id": tid})
        if sql.startswith("INSERT INTO project_owners") or sql.startswith("DELETE FROM project_owners"):
            return _FakeResult(rowcount=1)
        raise AssertionError(f"unexpected SQL: {sql}")

    po_conn = _FakeConn(po_handler)
    po_store = store_mod.PostgresStore(_FakePool(po_conn))
    with pytest.raises(MemdError, match="at most one"):
        asyncio.run(po_store.assign_project_owner(project_key="app", owner_user_slug="alice", team_slug="core"))
    assert asyncio.run(po_store.assign_project_owner(project_key="app", owner_user_slug="alice"))["owner_user_slug"] == "alice"
    assert asyncio.run(po_store.assign_project_owner(project_key="app", team_slug="core"))["team_slug"] == "core"
    assert asyncio.run(po_store.assign_project_owner(project_key="app")) == {
        "project_key": "app",
        "owner_user_slug": None,
        "team_slug": None,
    }
    assert any(s.startswith("DELETE FROM project_owners WHERE key = %s") for s, _ in po_conn.executed)


def test_fake_store_multi_user_round_trip():
    from datetime import timedelta
    from tests.fake_store import FakeMemoryStore

    store = FakeMemoryStore()
    alice = asyncio.run(store.create_user(slug="alice", display_name="Alice", role="member"))
    asyncio.run(store.create_user(slug="bob", display_name="Bob", role="admin"))
    with pytest.raises(MemdError, match="already exists"):
        asyncio.run(store.create_user(slug="alice"))
    with pytest.raises(MemdError, match="must be a string"):
        asyncio.run(store.create_user(slug=123))  # type: ignore[arg-type]
    with pytest.raises(MemdError, match="scope must be"):
        asyncio.run(store.get_user("INVALID!"))
    assert asyncio.run(store.get_user(alice["id"].upper()))["slug"] == "alice"

    asyncio.run(store.create_team(slug="core", display_name="Core"))
    with pytest.raises(MemdError, match="already exists"):
        asyncio.run(store.create_team(slug="core"))
    asyncio.run(store.add_team_member(team_slug="core", user_slug="alice", role="editor"))
    asyncio.run(store.assign_project_owner(project_key="solo", owner_user_slug="alice"))
    asyncio.run(store.assign_project_owner(project_key="shared", team_slug="core"))

    raw, meta = asyncio.run(store.issue_token(user_slug="alice", label="dev"))
    assert raw.startswith("memd_")
    assert meta["token_prefix"] == raw[:12]
    assert "token_hash" not in meta

    with pytest.raises(MemdError, match="timezone-aware"):
        asyncio.run(store.issue_token(user_slug="alice", expires_at=datetime(2027, 1, 1)))

    # Non-memd_ token & lone surrogate return None
    assert asyncio.run(store.lookup_token("bad")) is None
    assert asyncio.run(store.lookup_token("memd_\ud800")) is None

    found = asyncio.run(store.lookup_token(raw))
    assert found is not None
    assert found["user_id"] == alice["id"]
    assert found["team_roles"] == {"core": "editor"}
    assert found["owned_projects"] == frozenset({"solo"})
    assert found["team_projects"] == {"shared": "core"}
    assert found["last_used_at"] is not None

    # Admin token loads team_projects across all teams even without membership
    bob_raw, _ = asyncio.run(store.issue_token(user_slug="bob", label="admin"))
    bob_found = asyncio.run(store.lookup_token(bob_raw))
    assert bob_found is not None and bob_found["team_projects"] == {"shared": "core"}

    # Expired token rejected
    past = datetime.now(timezone.utc) - timedelta(seconds=5)
    exp_raw, _ = asyncio.run(store.issue_token(user_slug="alice", expires_at=past))
    assert asyncio.run(store.lookup_token(exp_raw)) is None

    # Scoped revoke cannot revoke another user's token
    assert asyncio.run(store.revoke_token(meta["id"], user_slug="bob")) is False
    assert asyncio.run(store.revoke_token(meta["id"], user_slug="alice")) is True
    assert asyncio.run(store.lookup_token(raw)) is None
    assert len(asyncio.run(store.list_tokens(user_slug="alice", include_revoked=False))) == 1
    assert len(asyncio.run(store.list_tokens(user_slug="alice", include_revoked=True))) == 2

    # Deactivating user invalidates & revokes remaining active tokens
    tok2, _ = asyncio.run(store.issue_token(user_slug="alice"))
    assert asyncio.run(store.lookup_token(tok2)) is not None
    asyncio.run(store.deactivate_user("alice"))
    assert asyncio.run(store.lookup_token(tok2)) is None
    assert asyncio.run(store.list_tokens(user_slug="alice", include_revoked=False)) == []
    assert len(asyncio.run(store.list_users(include_inactive=False))) == 1
    with pytest.raises(MemdError, match="inactive"):
        asyncio.run(store.issue_token(user_slug="alice"))
    with pytest.raises(MemdError, match="inactive"):
        asyncio.run(store.add_team_member(team_slug="core", user_slug="alice", role="owner"))
    with pytest.raises(MemdError, match="inactive"):
        asyncio.run(store.assign_project_owner(project_key="other", owner_user_slug="alice"))

    # Remove membership & clear owner
    assert asyncio.run(store.remove_team_member(team_slug="core", user_slug="alice")) is True
    assert asyncio.run(store.remove_team_member(team_slug="core", user_slug="alice")) is False
    cleared = asyncio.run(store.assign_project_owner(project_key="solo"))
    assert cleared == {"project_key": "solo", "owner_user_slug": None, "team_slug": None}
