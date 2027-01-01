"""Regression tests for multi-skill audit and code-review fixes."""

from __future__ import annotations

import asyncio
import importlib
import json
import sys
import types
from pathlib import Path
from typing import Any

import pytest
from test_move import _load_service_module
from test_store import _FakeConn, _FakePool, _FakeResult, _load_store_module

from cli import memd_cli
from memd import dream, inbox
from memd.errors import MemdError
from memd.policy import BOOTSTRAP_ADMIN
from memd_fetch import policy as fetch_policy


def _load_hooks_inbox(monkeypatch: pytest.MonkeyPatch):
    anyio_mod = types.ModuleType("anyio")
    anyio_to_thread = types.ModuleType("anyio.to_thread")

    async def _run_sync(fn, *args, **kwargs):
        return fn(*args, **kwargs)

    anyio_to_thread.run_sync = _run_sync
    anyio_mod.to_thread = anyio_to_thread
    httpx_mod = types.ModuleType("httpx")
    httpx_mod.AsyncClient = object
    httpx_mod.HTTPError = Exception
    monkeypatch.setitem(sys.modules, "anyio", anyio_mod)
    monkeypatch.setitem(sys.modules, "anyio.to_thread", anyio_to_thread)
    monkeypatch.setitem(sys.modules, "httpx", httpx_mod)
    monkeypatch.delitem(sys.modules, "memd.ingest", raising=False)
    monkeypatch.delitem(sys.modules, "memd.hooks_inbox", raising=False)
    return importlib.import_module("memd.hooks_inbox")


def test_export_relpath_supports_user_and_team_scopes():
    assert memd_cli._export_relpath("global", "pref") == Path("global/pref.md")
    assert memd_cli._export_relpath("project:app", "arch") == Path("projects/app/arch.md")
    assert memd_cli._export_relpath("user:alice", "notes") == Path("users/alice/notes.md")
    assert memd_cli._export_relpath("team:core", "rfc") == Path("teams/core/rfc.md")
    with pytest.raises(memd_cli.CLIError, match="unsupported scope"):
        memd_cli._export_relpath("org:acme", "x")


def test_fetch_policy_blocks_nat64_prefixes():
    for addr in ("64:ff9b::7f00:1", "64:ff9b:1::1"):
        with pytest.raises(fetch_policy.PolicyError):
            fetch_policy.check_ip(fetch_policy.Policy(), fetch_policy.ipaddress.ip_address(addr), addr)


def test_dream_find_broken_links_respects_link_scopes_fn():
    rows = [{"name": "a", "scope": "project:app", "body": "See [[team-note]] and [[missing]]"}]
    active_keys = {("project:app", "a"), ("team:core", "team-note")}

    broken_default, _ = dream.find_broken_links(rows, active_keys)
    assert [b["missing_target"] for b in broken_default] == ["missing", "team-note"]

    broken_team, total = dream.find_broken_links(
        rows,
        active_keys,
        link_scopes_fn=lambda s: ("project:app", "team:core", "global") if s == "project:app" else (s, "global"),
    )
    assert total == 1
    assert [b["missing_target"] for b in broken_team] == ["missing"]


def test_inbox_excerpt_bounded_head_tail_and_boundaries(tmp_path: Path):
    p = tmp_path / "session.jsonl"
    lines = [
        json.dumps({"type": "user", "message": {"content": f"message {i} " + ("x" * 200)}})
        for i in range(40)
    ]
    p.write_text("\n".join(lines), encoding="utf-8")
    out = inbox.excerpt(p, max_chars=500)
    assert "[… middle of session omitted …]" in out
    assert out.startswith("[user] message 0 ")
    assert "message 39 " in out

    # Exact boundary: total_len == max_chars vs max_chars + 1
    single = tmp_path / "exact.jsonl"
    content = "a" * 93  # "[user] " (7) + 93 = 100
    single.write_text(json.dumps({"type": "user", "message": {"content": content}}), encoding="utf-8")
    assert len(inbox.excerpt(single, max_chars=100)) == 100
    assert "[… middle of session omitted …]" not in inbox.excerpt(single, max_chars=100)
    assert "[… middle of session omitted …]" in inbox.excerpt(single, max_chars=99)

    # Single huge line > max_chars stays bounded
    huge = tmp_path / "huge.jsonl"
    huge.write_text(json.dumps({"type": "user", "message": {"content": "A" * 5000 + "Z"}}), encoding="utf-8")
    huge_out = inbox.excerpt(huge, max_chars=200)
    assert "[… middle of session omitted …]" in huge_out
    assert huge_out.endswith("Z")
    assert len(huge_out) < 300


def test_inbox_map_path_enforces_user_subdir_after_symlink_resolution(tmp_path: Path):
    container = tmp_path / "transcripts"
    alice = container / "alice"
    bob = container / "bob"
    alice.mkdir(parents=True)
    bob.mkdir(parents=True)
    secret = bob / "secret.jsonl"
    secret.write_text("{}", encoding="utf-8")
    own = alice / "own.jsonl"
    own.write_text("{}", encoding="utf-8")
    escape = alice / "link_to_bob"
    escape.symlink_to(bob)

    assert inbox.map_path("/host/alice/own.jsonl", "/host", str(container), user_slug="alice") == own.resolve()
    with pytest.raises(inbox.TranscriptPathError, match="escapes user directory"):
        inbox.map_path("/host/alice/link_to_bob/secret.jsonl", "/host", str(container), user_slug="alice")


def test_resolve_key_read_only_does_not_insert(monkeypatch: pytest.MonkeyPatch):
    hooks_inbox = _load_hooks_inbox(monkeypatch)
    executed: list[str] = []

    def handler(sql: str, params: Any):
        executed.append(sql)
        if "SELECT repo_id, key FROM project_keys" in sql:
            return _FakeResult(rows=[])
        raise AssertionError(f"unexpected write SQL for read-only token: {sql}")

    conn = _FakeConn(handler)
    cache: dict[tuple[str, tuple[str, ...]], tuple[float, str]] = {}
    key = asyncio.run(hooks_inbox.resolve_key(conn, cache, "my-app", ["a" * 32], allow_register=False))
    assert key == "my-app"
    assert not any("INSERT" in s for s in executed)
    assert not any("advisory" in s for s in executed)
    assert cache == {}


def test_inbox_add_enforces_user_subdir_relative_guard_and_composite_conflict(monkeypatch: pytest.MonkeyPatch):
    hooks_inbox = _load_hooks_inbox(monkeypatch)
    executed: list[str] = []

    def handler(sql: str, params: Any):
        executed.append(sql)
        return _FakeResult(rowcount=1)

    conn = _FakeConn(handler)
    pool = _FakePool(conn)
    cache: dict[tuple[str, tuple[str, ...]], tuple[float, str]] = {}

    with pytest.raises(MemdError, match="must be an absolute path"):
        asyncio.run(
            hooks_inbox.inbox_add(
                pool,
                cache,
                "s1",
                "/host/transcripts/alice/session.jsonl",
                user_id="00000000-0000-0000-0000-000000000001",
                user_slug="alice",
                host_transcripts_dir="relative/transcripts",
            )
        )

    with pytest.raises(MemdError, match="forbidden: transcript_path must be inside"):
        asyncio.run(
            hooks_inbox.inbox_add(
                pool,
                cache,
                "s1",
                "/host/transcripts/bob/session.jsonl",
                user_id="00000000-0000-0000-0000-000000000001",
                user_slug="alice",
                host_transcripts_dir="/host/transcripts",
            )
        )
    assert not executed

    res = asyncio.run(
        hooks_inbox.inbox_add(
            pool,
            cache,
            "s1",
            "/host/transcripts/alice/session.jsonl",
            user_id="00000000-0000-0000-0000-000000000001",
            user_slug="alice",
            host_transcripts_dir="/host/transcripts",
        )
    )
    assert res == {"status": "queued", "session_id": "s1"}
    assert any("COALESCE(user_id" in s for s in executed)


def test_move_memory_admin_hides_private_backlinks_and_preserves_team_links(monkeypatch: pytest.MonkeyPatch):
    _load_hooks_inbox(monkeypatch)
    store_mod, _ = _load_store_module(monkeypatch)
    executed: list[tuple[str, Any]] = []

    def handler(sql: str, params: Any):
        executed.append((sql, params))
        if sql.startswith("SELECT id, name, scope") and "FOR NO KEY UPDATE" in sql:
            return _FakeResult(
                row={"id": "id-target", "scope": "global", "name": "shared", "body": "body", "status": "active",
                     "type": "reference", "description": "d", "tags": [], "expires_at": None, "supersedes": None,
                     "source": "mcp", "created_at": None, "updated_at": None}
            )
        if sql.startswith("SELECT status::text AS status FROM memories"):
            return _FakeResult(row=None)
        if sql.startswith("INSERT INTO memory_history"):
            return _FakeResult()
        if sql.startswith("UPDATE memories SET scope = %s"):
            return _FakeResult(
                row={"id": "id-target", "scope": "team:core", "name": "shared", "body": "body", "status": "active"}
            )
        if sql.startswith("DELETE FROM links"):
            return _FakeResult()
        if sql.startswith("SELECT m.id, m.scope, m.name, m.body FROM links"):
            return _FakeResult(
                rows=[
                    {"id": "id-priv", "scope": "user:alice", "name": "secret-note", "body": "[[shared]]"},
                    {"id": "id-proj", "scope": "project:app", "name": "pub-note", "body": "[[shared]]"},
                ]
            )
        if "FROM project_owners po JOIN teams tm" in sql:
            return _FakeResult(rows=[{"key": "app", "team_slug": "core"}])
        return _FakeResult()

    conn = _FakeConn(handler)
    st = store_mod.PostgresStore(_FakePool(conn))
    # Admin (allowed_scopes=None) moving global -> team:core:
    # - user:alice loses visibility, gets relinked, and is HIDDEN from affected_backlinks
    # - project:app (owned by team:core) retains visibility via team:core and is NOT relinked
    out = asyncio.run(
        st.move_memory(
            source_name="shared",
            reason="move to team",
            from_scope="global",
            to_scope="team:core",
            target_name=None,
            link_scopes=("team:core", "global"),
            allowed_scopes=None,
            owner_user_slug=None,
        )
    )
    assert out["affected_backlinks"] == []
    relink_deletes = [p for s, p in executed if s.startswith("DELETE FROM links")]
    assert relink_deletes == [("id-target",), ("id-priv",)]


def test_list_memories_intersects_scope_and_preserves_team_scopes(monkeypatch: pytest.MonkeyPatch):
    _load_hooks_inbox(monkeypatch)
    store_mod, _ = _load_store_module(monkeypatch)
    seen_sql: list[tuple[str, Any]] = []

    def handler(sql: str, params: Any):
        seen_sql.append((sql, params))
        return _FakeResult(rows=[])

    st = store_mod.PostgresStore(_FakePool(_FakeConn(handler)))
    asyncio.run(
        st.list_memories(
            scope="project:a",
            type=None,
            status="active",
            exact_scope=False,
            tags=None,
            tag_mode="any",
            include_expired=False,
            since_dt=None,
            until_dt=None,
            allowed_scopes=frozenset({"global", "project:a", "project:b"}),
            owner_user_slug=None,
        )
    )
    sql, params = seen_sql[0]
    assert "scope IN ('global', %s)" in sql
    assert "scope = ANY(%s::text[])" in sql
    assert "project:a" in params

    # Team-owned project query preserves owning team:core while excluding other projects/users
    asyncio.run(
        st.list_memories(
            scope="project:app",
            type=None,
            status="active",
            exact_scope=False,
            tags=None,
            tag_mode="any",
            include_expired=False,
            since_dt=None,
            until_dt=None,
            allowed_scopes=frozenset({"global", "project:app", "team:core"}),
            owner_user_slug=None,
        )
    )
    sql2, params2 = seen_sql[1]
    assert "scope = ANY(%s::text[])" in sql2
    assert params2[1] == ["global", "project:app", "team:core"]


def test_get_restore_snapshot_narrows_supersedes_to_link_scopes(monkeypatch: pytest.MonkeyPatch):
    _load_hooks_inbox(monkeypatch)
    store_mod, _ = _load_store_module(monkeypatch)
    seen: list[tuple[str, Any]] = []

    def handler(sql: str, params: Any):
        seen.append((sql, params))
        if sql.startswith("SELECT id, name, scope"):
            return _FakeResult(row={"id": "id-m", "name": "m", "scope": "project:app"})
        if "FROM memory_history" in sql:
            return _FakeResult(row={"snapshot": {"supersedes": "id-sup", "body": "b", "description": "d", "type": "project", "status": "active"}})
        if "FROM project_owners po JOIN teams tm" in sql:
            return _FakeResult(row={"team_slug": "core"})
        if sql.startswith("SELECT scope, name FROM memories WHERE id=%s"):
            return _FakeResult(row=None)
        return _FakeResult()

    st = store_mod.PostgresStore(_FakePool(_FakeConn(handler)))
    out = asyncio.run(
        st.get_restore_snapshot(
            "m",
            1,
            "project:app",
            allowed_scopes=frozenset({"global", "project:app", "team:core", "project:other"}),
            owner_user_slug=None,
        )
    )
    assert out["supersedes_ref"] == ""
    sup_sql, sup_params = next((s, p) for s, p in seen if s.startswith("SELECT scope, name FROM memories WHERE id=%s"))
    assert "scope = ANY(%s::text[])" in sup_sql
    assert set(sup_params[1]) == {"global", "project:app", "team:core"}


def test_bootstrap_admin_effective_link_scopes(monkeypatch: pytest.MonkeyPatch):
    svc_mod = _load_service_module(monkeypatch)

    class _TPStore:
        async def get_team_projects(self, conn=None):
            return {"shared": "core"}

    settings = types.SimpleNamespace(
        dedup_threshold=0.95,
        crawl_max_pages=10,
        crawl_depth=1,
        docs_dir="/tmp/nonexistent-docs",
        local_max_files=10,
        max_text_bytes=100_000,
        max_chunks=100,
    )
    svc = svc_mod.Memd(settings, object(), object(), store=_TPStore(), principal=BOOTSTRAP_ADMIN)
    assert asyncio.run(svc._effective_link_scopes("project:shared")) == ("project:shared", "team:core", "global")
    assert asyncio.run(svc._effective_link_scopes("project:solo")) == ("project:solo", "global")
