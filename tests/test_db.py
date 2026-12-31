"""Unit tests for memd.db migration runner and connection configuration."""

from __future__ import annotations

import asyncio
import importlib
import sys
import types
from typing import Any

import pytest


class _FakePsycopgError(Exception):
    pass


class _FakeResult:
    def __init__(self, row: Any = None, rows: list[Any] | None = None):
        self._row = row
        self._rows = rows if rows is not None else ([] if row is None else [row])

    async def fetchone(self) -> Any:
        return self._row

    async def fetchall(self) -> list[Any]:
        return list(self._rows)


class _FakeTx:
    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False


class _FakeConn:
    def __init__(self, handler):
        self._handler = handler
        self.executed: list[tuple[str, Any]] = []
        self.rolled_back = 0
        self.committed = 0
        self.closed = False
        self.row_factory = None

    def transaction(self):
        return _FakeTx()

    async def execute(self, sql: str, params: Any = None):
        norm = " ".join(sql.split())
        self.executed.append((norm, params))
        return self._handler(norm, params)

    async def rollback(self):
        self.rolled_back += 1

    async def commit(self):
        self.committed += 1

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False


class _FakeSqlFile:
    def __init__(self, name: str, sql: str):
        self.name = name
        self._sql = sql

    def read_text(self) -> str:
        return self._sql


def _load_db_module(monkeypatch: pytest.MonkeyPatch, conn: _FakeConn | None = None):
    psycopg_mod = types.ModuleType("psycopg")
    psycopg_mod.Error = _FakePsycopgError

    class _FakeAsyncConnection:
        @staticmethod
        async def connect(dsn: str, autocommit: bool = False):
            assert conn is not None
            return conn

    psycopg_mod.AsyncConnection = _FakeAsyncConnection
    psycopg_rows = types.ModuleType("psycopg.rows")
    psycopg_rows.dict_row = object()
    psycopg_pool = types.ModuleType("psycopg_pool")
    psycopg_pool.AsyncConnectionPool = object
    pgvector_mod = types.ModuleType("pgvector")
    pgvector_psycopg = types.ModuleType("pgvector.psycopg")
    pgvector_psycopg.register_vector_async = lambda c: asyncio.sleep(0)

    for name, mod in (
        ("psycopg", psycopg_mod),
        ("psycopg.rows", psycopg_rows),
        ("psycopg_pool", psycopg_pool),
        ("pgvector", pgvector_mod),
        ("pgvector.psycopg", pgvector_psycopg),
    ):
        monkeypatch.setitem(sys.modules, name, mod)
    monkeypatch.delitem(sys.modules, "memd.db", raising=False)
    return importlib.import_module("memd.db")


def test_migrate_applies_only_pending_in_order_and_releases_lock(monkeypatch):
    applied: list[str] = []

    def handler(sql: str, params: Any):
        if "SELECT version FROM schema_migrations" in sql:
            return _FakeResult(rows=[("001_first.sql",)])
        if sql.startswith("INSERT INTO schema_migrations"):
            applied.append(params[0])
        return _FakeResult()

    conn = _FakeConn(handler)
    db = _load_db_module(monkeypatch, conn)

    fake_dir = types.SimpleNamespace(
        iterdir=lambda: [
            _FakeSqlFile("003_third.sql", "CREATE TABLE c (id int);"),
            _FakeSqlFile("001_first.sql", "CREATE TABLE a (id int);"),
            _FakeSqlFile("002_second.sql", "CREATE TABLE b (id int);"),
            _FakeSqlFile("__init__.py", ""),
        ]
    )
    monkeypatch.setattr(db.resources, "files", lambda pkg: fake_dir)

    result = asyncio.run(db.migrate("postgresql://example"))
    assert result == ["002_second.sql", "003_third.sql"]
    assert applied == ["002_second.sql", "003_third.sql"]
    assert any("pg_advisory_lock" in s for s, _ in conn.executed)
    assert any("pg_advisory_unlock" in s for s, _ in conn.executed)


def test_migrate_releases_advisory_lock_on_error(monkeypatch):
    def handler(sql: str, params: Any):
        if "SELECT version FROM schema_migrations" in sql:
            return _FakeResult(rows=[])
        if sql == "BROKEN SQL;":
            raise RuntimeError("boom")
        return _FakeResult()

    conn = _FakeConn(handler)
    db = _load_db_module(monkeypatch, conn)

    fake_dir = types.SimpleNamespace(iterdir=lambda: [_FakeSqlFile("001_boom.sql", "BROKEN SQL;")])
    monkeypatch.setattr(db.resources, "files", lambda pkg: fake_dir)

    with pytest.raises(RuntimeError, match="boom"):
        asyncio.run(db.migrate("postgresql://example"))

    assert any("pg_advisory_unlock" in s for s, _ in conn.executed)


def test_configure_sets_hnsw_iterative_scan_only_on_pgvector_08(monkeypatch):
    db = _load_db_module(monkeypatch)

    conn08 = _FakeConn(
        lambda sql, params: _FakeResult(row={"extversion": "0.8.0"}) if "pg_available_extensions" in sql else _FakeResult()
    )
    asyncio.run(db._configure(conn08))
    assert any("hnsw.iterative_scan = strict_order" in s for s, _ in conn08.executed)
    assert conn08.rolled_back == 0
    assert conn08.committed == 1

    conn07 = _FakeConn(
        lambda sql, params: _FakeResult(row={"extversion": "0.7.4"}) if "pg_available_extensions" in sql else _FakeResult()
    )
    asyncio.run(db._configure(conn07))
    assert not any("hnsw.iterative_scan" in s for s, _ in conn07.executed)
    assert conn07.committed == 1

    def err_handler(sql: str, params: Any):
        if "SET hnsw.iterative_scan" in sql:
            raise _FakePsycopgError("no permission")
        if "pg_available_extensions" in sql:
            return _FakeResult(row={"extversion": "0.8.0"})
        return _FakeResult()

    conn_err = _FakeConn(err_handler)
    asyncio.run(db._configure(conn_err))
    assert conn_err.rolled_back == 1
    assert conn_err.committed == 1
