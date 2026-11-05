"""Connection pool and schema migrations."""

from __future__ import annotations

import logging
from importlib import resources

from pgvector.psycopg import register_vector_async
import psycopg
from psycopg import AsyncConnection
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

log = logging.getLogger(__name__)

_MIGRATION_LOCK = 0x6D656D64  # "memd": advisory lock key for migrations


async def migrate(dsn: str) -> list[str]:
    """Apply pending migrations in order, each in its own transaction. Returns applied names."""
    applied: list[str] = []
    files = sorted(
        (f for f in resources.files("memd.migrations").iterdir() if f.name.endswith(".sql")),
        key=lambda f: f.name,
    )
    async with await AsyncConnection.connect(dsn, autocommit=True) as conn:
        await conn.execute("SELECT pg_advisory_lock(%s)", (_MIGRATION_LOCK,))
        try:
            await conn.execute(
                "CREATE TABLE IF NOT EXISTS schema_migrations ("
                " version text PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT now())"
            )
            done = {r[0] for r in await (await conn.execute("SELECT version FROM schema_migrations")).fetchall()}
            for f in files:
                if f.name in done:
                    continue
                async with conn.transaction():
                    await conn.execute(f.read_text())
                    await conn.execute("INSERT INTO schema_migrations (version) VALUES (%s)", (f.name,))
                log.info("applied migration %s", f.name)
                applied.append(f.name)
        finally:
            await conn.execute("SELECT pg_advisory_unlock(%s)", (_MIGRATION_LOCK,))
    return applied


_warned_iterative = False


async def _configure(conn: AsyncConnection) -> None:
    await register_vector_async(conn)
    conn.row_factory = dict_row
    # Scope and status filters are applied after the HNSW scan; without iterative scans a
    # filtered query can get back far fewer than LIMIT rows, or none (pgvector >= 0.8).
    try:
        await conn.execute("SET hnsw.iterative_scan = strict_order")
    except psycopg.Error as exc:  # pgvector < 0.8: plain (non-iterative) scans still work
        await conn.rollback()
        global _warned_iterative
        if not _warned_iterative:
            log.warning("hnsw.iterative_scan unavailable (needs pgvector >= 0.8): %s", exc)
            _warned_iterative = True
    await conn.commit()


async def open_pool(dsn: str) -> AsyncConnectionPool:
    pool = AsyncConnectionPool(dsn, min_size=1, max_size=8, configure=_configure, open=False)
    await pool.open(wait=True, timeout=30)
    return pool
