"""Direct unit tests for memd/hooks_inbox.py (resolve_key, inbox_review, hook_session_start)."""

from __future__ import annotations

import asyncio
import importlib
import sys
import types
from datetime import datetime, timezone
from typing import Any

import pytest


def _load_hooks_inbox(monkeypatch: pytest.MonkeyPatch):
    if "anyio" not in sys.modules:
        anyio_mod = types.ModuleType("anyio")
        to_thread = types.ModuleType("anyio.to_thread")

        async def _run_sync(fn, *args):
            return fn(*args)

        to_thread.run_sync = _run_sync
        anyio_mod.to_thread = to_thread
        monkeypatch.setitem(sys.modules, "anyio", anyio_mod)
        monkeypatch.setitem(sys.modules, "anyio.to_thread", to_thread)
    if "httpx" not in sys.modules:
        monkeypatch.setitem(sys.modules, "httpx", types.ModuleType("httpx"))
    monkeypatch.delitem(sys.modules, "memd.hooks_inbox", raising=False)
    return importlib.import_module("memd.hooks_inbox")


class _FakeResult:
    def __init__(self, row: Any = None, rows: list[Any] | None = None, rowcount: int = 0):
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
        self.executed.append((norm, params))
        return self._handler(norm, params)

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


def test_resolve_key_collision_suffix_and_memo(monkeypatch: pytest.MonkeyPatch):
    hi = _load_hooks_inbox(monkeypatch)
    memo: dict[tuple[str, tuple[str, ...]], tuple[float, str]] = {}
    rid = "a" * 32

    def handler(sql: str, params: Any):
        if "pg_advisory_xact_lock" in sql:
            return _FakeResult()
        if "SELECT repo_id, key FROM project_keys" in sql:
            return _FakeResult(rows=[])
        if "SELECT 1 FROM project_keys WHERE key=%s" in sql:
            return _FakeResult(row={"1": 1})  # name already taken by another repo
        if "INSERT INTO project_keys" in sql:
            return _FakeResult()
        raise AssertionError(f"unexpected SQL: {sql}")

    conn = _FakeConn(handler)
    key1 = asyncio.run(hi.resolve_key(conn, memo, "demo", [rid]))
    assert key1 == f"demo-{rid[:8]}"
    assert ("demo", (rid,)) in memo

    # Second call within TTL hits memo without touching the DB
    calls_before = len(conn.executed)
    key2 = asyncio.run(hi.resolve_key(conn, memo, "demo", [rid]))
    assert key2 == key1
    assert len(conn.executed) == calls_before


def test_inbox_review_parks_unreadable_retries_and_dismisses(monkeypatch: pytest.MonkeyPatch):
    hi = _load_hooks_inbox(monkeypatch)
    now = datetime(2026, 12, 30, 12, 0, tzinfo=timezone.utc)
    rows_state = [
        {"session_id": "s-bad", "transcript_path": "/missing.jsonl", "project_key": "demo", "scope_unknown": False, "queued_at": now, "unreadable_at": None, "reviewed_at": None, "last_error": None},
    ]

    def fake_read(settings, path, max_chars, *, user_slug=None):
        raise FileNotFoundError(f"missing {path}")

    monkeypatch.setattr(hi, "read_transcript", fake_read)

    def handler(sql: str, params: Any):
        if "WHERE reviewed_at IS NULL AND unreadable_at IS NOT NULL" in sql and sql.startswith("UPDATE inbox SET reviewed_at"):
            for r in rows_state:
                if r["reviewed_at"] is None and r["unreadable_at"] is not None:
                    r["reviewed_at"] = now
            return _FakeResult()
        if "SET unreadable_at = NULL, last_error = NULL" in sql:
            for r in rows_state:
                if r["reviewed_at"] is None and r["unreadable_at"] is not None:
                    r["unreadable_at"] = None
                    r["last_error"] = None
            return _FakeResult()
        if "SELECT session_id, transcript_path" in sql:
            pending = [r for r in rows_state if r["reviewed_at"] is None and r["unreadable_at"] is None]
            return _FakeResult(rows=pending)
        if "SET unreadable_at = now(), last_error = %s" in sql:
            err, sid = params
            for r in rows_state:
                if r["session_id"] == sid:
                    r["unreadable_at"] = now
                    r["last_error"] = err
            return _FakeResult()
        if "FILTER (WHERE unreadable_at IS NULL)" in sql:
            return _FakeResult(
                row={
                    "pending": sum(1 for r in rows_state if r["reviewed_at"] is None and r["unreadable_at"] is None),
                    "unreadable": sum(1 for r in rows_state if r["reviewed_at"] is None and r["unreadable_at"] is not None),
                }
            )
        if "SELECT session_id, last_error AS error FROM inbox" in sql:
            ex = [{"session_id": r["session_id"], "error": r["last_error"]} for r in rows_state if r["unreadable_at"] is not None and r["reviewed_at"] is None]
            return _FakeResult(rows=ex)
        raise AssertionError(f"unexpected SQL: {sql}")

    pool = _FakePool(_FakeConn(handler))
    settings = types.SimpleNamespace(host_transcripts_dir="", transcripts_dir="/transcripts")

    # First review parks unreadable session
    res = asyncio.run(hi.inbox_review(pool, settings, limit=2))
    assert res["sessions"] == []
    assert res["unreadable_sessions"] == 1
    assert "FileNotFoundError" in res["unreadable_examples"][0]["error"]

    # retry_unreadable clears unreadable_at, attempts again, and re-parks if still missing
    res_retry = asyncio.run(hi.inbox_review(pool, settings, limit=2, retry_unreadable=True))
    assert res_retry["unreadable_sessions"] == 1

    # dismiss_unreadable marks it reviewed and clears unreadable count
    res_dismiss = asyncio.run(hi.inbox_review(pool, settings, limit=2, dismiss_unreadable=True))
    assert "unreadable_sessions" not in res_dismiss


def test_hook_session_start_truncates_to_context_limit(monkeypatch: pytest.MonkeyPatch):
    hi = _load_hooks_inbox(monkeypatch)
    big_globals = [
        {"type": "feedback", "name": f"mem-{i}", "description": "x" * 200}
        for i in range(60)
    ]

    def handler(sql: str, params: Any):
        if "WHERE scope='global'" in sql:
            return _FakeResult(rows=big_globals)
        if "WHERE scope=%s" in sql:
            return _FakeResult(rows=[])
        if "FROM documents" in sql:
            return _FakeResult(row={"n": 0})
        if "FROM inbox" in sql:
            return _FakeResult(row={"pending": 0, "unreadable": 0})
        return _FakeResult()

    text = asyncio.run(hi.hook_session_start(_FakePool(_FakeConn(handler)), {}, "demo"))
    assert len(text) <= hi.CONTEXT_LIMIT
    assert text.endswith("</memd-context>")
    assert "truncated; use memd_list" in text


def test_hook_session_start_truncation_drops_globals_before_project_memories(monkeypatch: pytest.MonkeyPatch):
    hi = _load_hooks_inbox(monkeypatch)
    big_globals = [{"type": "feedback", "name": f"mem-{i}", "description": "x" * 200} for i in range(60)]

    def handler(sql: str, params: Any):
        if "WHERE scope='global'" in sql:
            return _FakeResult(rows=big_globals)
        if "WHERE scope=%s" in sql:
            return _FakeResult(rows=[{"type": "project", "name": "proj-mem", "description": "important"}])
        if "FROM documents" in sql:
            return _FakeResult(row={"n": 3})
        if "FROM inbox" in sql:
            return _FakeResult(row={"pending": 2, "unreadable": 1})
        return _FakeResult()

    text = asyncio.run(hi.hook_session_start(_FakePool(_FakeConn(handler)), {}, "demo"))
    assert len(text) <= hi.CONTEXT_LIMIT
    assert "truncated; use memd_list" in text
    assert "proj-mem: important" in text
    assert "3 ingested document(s)" in text
    assert "2 past session(s) await" in text
    assert "1 queued session transcript(s)" in text


def test_hook_session_start_keeps_global_rules_when_a_project_description_is_huge(monkeypatch: pytest.MonkeyPatch):
    hi = _load_hooks_inbox(monkeypatch)
    projects = [{"type": "project", "name": f"proj-{i}", "description": "x" * 9000} for i in range(60)]

    def handler(sql: str, params: Any):
        if "WHERE scope='global'" in sql:
            return _FakeResult(rows=[{"type": "feedback", "name": "never-push-to-prod", "description": "rule"}])
        if "WHERE scope=%s" in sql:
            return _FakeResult(rows=projects)
        if "FROM documents" in sql:
            return _FakeResult(row={"n": 0})
        if "FROM inbox" in sql:
            return _FakeResult(row={"pending": 0, "unreadable": 0})
        return _FakeResult()

    text = asyncio.run(hi.hook_session_start(_FakePool(_FakeConn(handler)), {}, "demo"))
    assert len(text) <= hi.CONTEXT_LIMIT
    assert "proj-0" in text
    assert all(line.endswith("…") for line in text.splitlines() if line.startswith("- [project]"))
    assert hi._fit("x" * 50, 10) == ""
    assert "never-push-to-prod: rule" in text
    assert "truncated; use memd_list" in text


def test_inbox_review_parks_a_transcript_that_raises_an_unexpected_error(monkeypatch: pytest.MonkeyPatch):
    hi = _load_hooks_inbox(monkeypatch)
    parked: list[str] = []

    def broken(*_a: Any, **_kw: Any) -> str:
        raise TypeError("odd shape")

    monkeypatch.setattr(hi, "read_transcript", broken)

    def handler(sql: str, params: Any):
        if "SELECT session_id, transcript_path" in sql:
            row = {"session_id": "s1", "transcript_path": "/t", "project_key": None, "scope_unknown": False, "queued_at": None}
            return _FakeResult(rows=[] if parked else [row])
        if "SET unreadable_at = now(), last_error = %s" in sql:
            parked.append(params[0])
            return _FakeResult()
        if "FILTER (WHERE unreadable_at IS NULL)" in sql:
            return _FakeResult(row={"pending": 0, "unreadable": len(parked)})
        return _FakeResult(rows=[])

    settings = types.SimpleNamespace(host_transcripts_dir="", transcripts_dir="/transcripts")
    res = asyncio.run(hi.inbox_review(_FakePool(_FakeConn(handler)), settings))
    assert res["sessions"] == []
    assert parked == ["TypeError: odd shape"]
