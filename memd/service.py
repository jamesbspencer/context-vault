"""memd business logic, shared by the MCP tools, the REST/RPC API and the hooks."""

from __future__ import annotations

import hashlib
import json
import logging
import re
import time
import uuid
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import anyio
import numpy as np
import psycopg
from mcp.server.mcpserver.exceptions import ToolError
from psycopg_pool import AsyncConnectionPool

from . import chunker, dream, guard, inbox, ingest, local_docs
from .client import sanitize_source
from .config import Settings
from .embed import Embedder
from .search import CANDIDATES, SIM_WEIGHT, Hit, boost, rrf, scope_filter, tsquery_from

log = logging.getLogger(__name__)

TYPES = ("user", "feedback", "project", "reference")
MEMORY_STATUSES = ("active", "archived", "pending_review")  # enum memory_status
DOC_STATUSES = ("active", "archived")  # enum doc_status
TAG_MODES = ("any", "all")
MAX_TAGS = 32
MAX_TAG_LEN = 64
PROMPT_MAX_CHARS = 2000  # of a prompt embedded for recall; hooks/memd_hook.py sends no more
RECALL_DOC_CHARS = 2000  # of a document chunk shown in recall
KEY_MEMO_TTL = 60.0  # seconds; lets hand edits of project_keys take effect without a restart
_REPO_ID = re.compile(r"^[0-9a-f]{16,64}$")
_SCOPE = re.compile(r"^(global|project:[A-Za-z0-9._-]{1,200})$")
_LINK = dream.LINK_RE
CRAWL_CONCURRENCY = 4  # sub-pages fetched and embedded at once
CONTEXT_LIMIT = 9_000  # Claude Code caps hook additionalContext at 10,000 chars


class MemdError(ToolError):
    """A request memd refuses. As a ToolError, MCP passes its message to Claude (other
    exceptions reach the model only as a generic "Error executing tool")."""


def slugify(name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", name.strip().lower()).strip("-")
    if not slug:
        raise MemdError("name must contain letters or digits")
    return slug[:100]


def normalize_tags(tags: list[str] | tuple[str, ...] | None) -> list[str] | None:
    """Validate and normalize memory tags to unique lowercase kebab-case slugs (preserving order)."""
    if tags is None:
        return None
    if not isinstance(tags, (list, tuple)) or not all(isinstance(t, str) for t in tags):
        raise MemdError("tags must be a list of strings")
    out: list[str] = []
    seen: set[str] = set()
    for raw in tags:
        slug = re.sub(r"[^a-z0-9]+", "-", raw.strip().lower()).strip("-")[:MAX_TAG_LEN]
        if not slug:
            raise MemdError("each tag must contain letters or digits")
        if slug not in seen:
            seen.add(slug)
            out.append(slug)
    if len(out) > MAX_TAGS:
        raise MemdError(f"at most {MAX_TAGS} tags are allowed per memory")
    return out


def _tag_filter(tags: list[str] | None, tag_mode: str, col: str = "tags") -> tuple[str, list[Any]]:
    if tag_mode not in TAG_MODES:
        raise MemdError(f"tag_mode must be one of {', '.join(TAG_MODES)}")
    norm = normalize_tags(tags)
    if not norm:
        return "", []
    op = "@>" if tag_mode == "all" else "&&"
    return f"{col} {op} %s::text[]", [norm]


def check_scope(scope: str) -> str:
    if not _SCOPE.match(scope or ""):
        raise MemdError("scope must be 'global' or 'project:<key>' (the key is in the memd session context)")
    return scope


def _vec(v: list[float]) -> np.ndarray:
    return np.asarray(v, dtype=np.float32)


def _hash(*parts: str) -> str:
    return hashlib.sha256("\x1f".join(parts).encode()).hexdigest()


async def _inbox_counts(conn) -> dict[str, int]:
    """Sessions awaiting review: `pending` (readable or not yet tried) and `unreadable` (parked)."""
    return await (await conn.execute(
        "SELECT count(*) FILTER (WHERE unreadable_at IS NULL) AS pending, "
        "count(*) FILTER (WHERE unreadable_at IS NOT NULL) AS unreadable FROM inbox WHERE reviewed_at IS NULL"
    )).fetchone()


def _check_uuid(value: str) -> str:
    try:
        return str(uuid.UUID(str(value)))
    except ValueError:
        raise MemdError(f"not a document id: {str(value)[:80]!r}") from None


def _clamp_int(value: Any, name: str, lo: int, hi: int | None = None) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise MemdError(f"{name} must be an integer")
    return max(lo, min(value, hi)) if hi is not None else max(lo, value)


def _iso(dt: datetime | None) -> str | None:
    return dt.isoformat() if dt else None


def parse_timestamptz(value: Any, field: str) -> datetime:
    """Parse a strict ISO-8601 timestamp with timezone into UTC."""
    if not isinstance(value, str):
        raise MemdError(f"{field} must be an ISO-8601 timestamp string with timezone")
    raw = value.strip()
    if not raw:
        raise MemdError(f"{field} must not be empty")
    if raw.endswith(("Z", "z")):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
        if dt.tzinfo is None or dt.utcoffset() is None:
            raise MemdError(f"{field} must include a timezone offset or 'Z'")
        return dt.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        raise MemdError(f"{field} must be a valid ISO-8601 timestamp with timezone (e.g. '2027-01-15T00:00:00Z')") from None


def _parse_date_range(since: str | None, until: str | None) -> tuple[datetime | None, datetime | None]:
    since_dt = parse_timestamptz(since, "since") if since is not None else None
    until_dt = parse_timestamptz(until, "until") if until is not None else None
    if since_dt is not None and until_dt is not None and since_dt > until_dt:
        raise MemdError("since must be earlier than or equal to until")
    return since_dt, until_dt


def _not_expired_sql(alias: str = "") -> str:
    if alias not in ("", "m."):
        raise ValueError(f"unexpected alias: {alias!r}")
    return f"({alias}expires_at IS NULL OR {alias}expires_at > now())"


def _check_bool(value: Any, field: str) -> bool:
    if not isinstance(value, bool):
        raise MemdError(f"{field} must be a boolean")
    return value


def _past_expiry_warning(expires_at: datetime | None, now: datetime | None = None) -> str | None:
    if expires_at is None:
        return None
    ref = now or datetime.now(timezone.utc)
    if expires_at <= ref:
        return (
            f"expires_at ({expires_at.isoformat()}) is in the past; "
            "this memory will be hidden from default search and hook recall."
        )
    return None


def _combine_warnings(*warnings: str | None) -> str | None:
    parts = [w for w in warnings if w]
    return " ".join(parts) if parts else None


def _memory_out(row: dict[str, Any], body: bool = True) -> dict[str, Any]:
    out = {
        "name": row["name"],
        "scope": row["scope"],
        "type": row["type"],
        "description": row["description"],
        "status": row["status"],
        "tags": list(row.get("tags") or []),
        "updated_at": _iso(row["updated_at"]),
    }
    if row.get("expires_at") is not None:
        out["expires_at"] = _iso(row["expires_at"])
    if body:
        out["body"] = row["body"]
        out["created_at"] = _iso(row["created_at"])
        out["source"] = row["source"]
    return out


_MEMORY_COLS = (
    "id, name, scope, type::text AS type, description, body, status::text AS status, source, tags, "
    "expires_at, supersedes, created_at, updated_at, access_count, last_accessed_at"
)
_MEMORY_COLS_M = (
    "m.id, m.name, m.scope, m.type::text AS type, m.description, m.body, m.status::text AS status, "
    "m.source, m.tags, m.expires_at, m.supersedes, m.created_at, m.updated_at, m.access_count, m.last_accessed_at"
)


class Memd:
    def __init__(self, settings: Settings, pool: AsyncConnectionPool, embedder: Embedder):
        self.s = settings
        self.pool = pool
        self.embedder = embedder
        self._key_memo: dict[tuple[str, tuple[str, ...]], tuple[float, str]] = {}

    # ── embeddings (CPU-bound: off the event loop) ─────────────────────────
    async def _embed_query(self, text: str) -> np.ndarray:
        return _vec(await anyio.to_thread.run_sync(self.embedder.query, text))

    async def _embed_passages(self, texts: list[str]) -> list[np.ndarray]:
        vecs = await anyio.to_thread.run_sync(self.embedder.passages, texts)
        return [_vec(v) for v in vecs]

    async def _prepare_memory_embeddings(
        self, description: str, body: str
    ) -> tuple[np.ndarray, list[tuple[chunker.Chunk, np.ndarray]]]:
        """Compute parent embedding and, for oversized memories, child chunk embeddings.

        Short memories (<= OVERSIZED_TOKENS) stay single-vector with zero child chunks.
        Oversized memories are split with `chunker.chunk_markdown` and each chunk is
        embedded with the parent description and heading path so it keeps context.
        """
        if dream.memory_token_count(description, body) > dream.OVERSIZED_TOKENS:
            chunks = chunker.chunk_markdown(body)
            if chunks:
                texts = [
                    f"{description}\n{c.heading_path}\n{c.text}" if c.heading_path else f"{description}\n\n{c.text}"
                    for c in chunks
                ]
                chunk_embs = await self._embed_passages(texts)
                return chunk_embs[0], list(zip(chunks, chunk_embs, strict=True))
        [emb] = await self._embed_passages([f"{description}\n\n{body}"])
        return emb, []

    async def _replace_memory_chunks(
        self, conn, memory_id, chunk_pairs: list[tuple[chunker.Chunk, np.ndarray]], *, clear: bool = True
    ) -> None:
        if clear:
            await conn.execute("DELETE FROM memory_chunks WHERE memory_id = %s", (memory_id,))
        if chunk_pairs:
            async with conn.cursor() as cur:
                await cur.executemany(
                    "INSERT INTO memory_chunks (memory_id, ord, heading_path, text, embedding) "
                    "VALUES (%s, %s, %s, %s, %s)",
                    [(memory_id, i, c.heading_path, c.text, e) for i, (c, e) in enumerate(chunk_pairs)],
                )

    # ── memories ───────────────────────────────────────────────────────────
    async def _find(
        self, conn, name: str, scope: str | None, lock: bool = False, scope_param: str = "scope"
    ) -> dict[str, Any]:
        name = slugify(name)
        lock_sql = " FOR NO KEY UPDATE" if lock else ""
        if scope:
            check_scope(scope)
            cur = await conn.execute(
                f"SELECT {_MEMORY_COLS} FROM memories WHERE name = %s AND scope = %s{lock_sql}", (name, scope)
            )
            row = await cur.fetchone()
            if not row:
                raise MemdError(f"no memory named '{name}' in scope {scope}")
            return row
        rows = await (
            await conn.execute(f"SELECT {_MEMORY_COLS} FROM memories WHERE name = %s ORDER BY scope{lock_sql}", (name,))
        ).fetchall()
        if not rows:
            raise MemdError(f"no memory named '{name}'")
        if len(rows) > 1:
            scopes = ", ".join(r["scope"] for r in rows)
            raise MemdError(f"'{name}' exists in several scopes ({scopes}); pass {scope_param}")
        return rows[0]

    async def _relink(self, conn, mem_id, scope: str, body: str) -> None:
        await conn.execute("DELETE FROM links WHERE src_id = %s", (mem_id,))
        targets = {
            slug for raw in _LINK.findall(body) if (slug := re.sub(r"[^a-z0-9]+", "-", raw.lower()).strip("-")[:100])
        }
        for target in targets:
            cur = await conn.execute(
                "SELECT id FROM memories WHERE name = %s AND scope IN (%s, 'global') "
                "ORDER BY (scope = %s) DESC LIMIT 1",
                (target, scope, scope),
            )
            row = await cur.fetchone()
            if row and row["id"] != mem_id:
                await conn.execute(
                    "INSERT INTO links (src_id, dst_id) VALUES (%s, %s) ON CONFLICT DO NOTHING", (mem_id, row["id"])
                )

    async def _resolve_supersedes(
        self, conn, ref: str, scope: str, self_id: Any | None = None
    ) -> Any:
        if not isinstance(ref, str) or not ref.strip():
            raise MemdError("supersedes must be a memory name or 'scope/name'")
        raw = ref.strip()
        if "/" in raw:
            ref_scope, ref_name = raw.split("/", 1)
            check_scope(ref_scope)
            target_slug = slugify(ref_name)
            row = await (
                await conn.execute(
                    "SELECT id FROM memories WHERE scope = %s AND name = %s", (ref_scope, target_slug)
                )
            ).fetchone()
            if not row:
                raise MemdError(f"supersedes target '{ref_scope}/{target_slug}' not found")
        else:
            target_slug = slugify(raw)
            row = await (
                await conn.execute(
                    "SELECT id FROM memories WHERE name = %s AND scope IN (%s, 'global') "
                    "ORDER BY (scope = %s) DESC LIMIT 1",
                    (target_slug, scope, scope),
                )
            ).fetchone()
            if not row:
                raise MemdError(f"supersedes target '{target_slug}' not found in scope {scope} or global")
        if self_id is not None and str(row["id"]) == str(self_id):
            raise MemdError("a memory cannot supersede itself")
        return row["id"]

    async def _snapshot(self, conn, row: dict[str, Any], reason: str) -> None:
        snap = {k: row[k] for k in ("name", "scope", "type", "description", "body", "status", "source")}
        snap["tags"] = list(row.get("tags") or [])
        snap["expires_at"] = _iso(row.get("expires_at"))
        snap["supersedes"] = str(row["supersedes"]) if row.get("supersedes") else None
        snap["updated_at"] = _iso(row["updated_at"])
        await conn.execute(
            "INSERT INTO memory_history (memory_id, snapshot, reason) VALUES (%s, %s, %s)",
            (row["id"], json.dumps(snap), reason),
        )

    @staticmethod
    def _guard(*texts: str) -> None:
        found = guard.find("\n".join(texts))
        if found:
            raise MemdError(
                "refused: the memory looks like it contains a secret (" + ", ".join(found) + "). "
                "Credentials belong in Vault; store where to find them, never the value."
            )

    async def save(
        self,
        name: str,
        type: str,
        description: str,
        body: str,
        scope: str,
        source: str = "manual",
        force: bool = False,
        created_at: str | None = None,
        tags: list[str] | None = None,
        expires_at: str | None = None,
        supersedes: str | None = None,
    ) -> dict[str, Any]:
        name = slugify(name)
        check_scope(scope)
        if source is not None and not isinstance(source, str):
            raise MemdError("source must be a string")
        if type not in TYPES:
            raise MemdError(f"type must be one of {', '.join(TYPES)}")
        if not isinstance(description, str) or not isinstance(body, str):
            raise MemdError("description and body must be strings")
        description, body = description.strip(), body.strip()
        if not description or not body:
            raise MemdError("description and body are required")
        norm_tags = normalize_tags(tags)
        created_dt = parse_timestamptz(created_at, "created_at") if created_at is not None else None
        exp_dt = parse_timestamptz(expires_at, "expires_at") if expires_at is not None else None
        if supersedes is not None and not isinstance(supersedes, str):
            raise MemdError("supersedes must be a memory name or 'scope/name'")
        self._guard(name, description, body, source or "", supersedes or "", *(tags or ()))
        source = sanitize_source(source, default="manual")
        emb, chunk_pairs = await self._prepare_memory_embeddings(description, body)
        async with self.pool.connection() as conn, conn.transaction():
            existing = await (
                await conn.execute("SELECT status::text AS status FROM memories WHERE name=%s AND scope=%s", (name, scope))
            ).fetchone()
            if existing:
                hint = "use memd_update" if existing["status"] != "archived" else "it is archived; use memd_update to revive it"
                raise MemdError(f"a memory named '{name}' already exists in {scope}; {hint}")
            if not force:
                sf, args = scope_filter(scope)
                dup = await (
                    await conn.execute(
                        f"SELECT name, scope, description, 1 - (embedding <=> %s) AS sim FROM memories "
                        f"WHERE status = 'active' AND {_not_expired_sql()} AND {sf} ORDER BY embedding <=> %s LIMIT 1",
                        [emb, *args, emb],
                    )
                ).fetchone()
                if dup and dup["sim"] >= self.s.dedup_threshold:
                    return {
                        "status": "duplicate",
                        "similarity": round(float(dup["sim"]), 3),
                        "existing": {"name": dup["name"], "scope": dup["scope"], "description": dup["description"]},
                        "hint": "A very similar memory exists. Update it with memd_update, or pass force=true if this is genuinely different.",
                    }
            sup_id = await self._resolve_supersedes(conn, supersedes, scope) if supersedes is not None else None
            row = await (
                await conn.execute(
                    f"INSERT INTO memories (name, scope, type, description, body, source, tags, expires_at, supersedes, "
                    f"content_hash, embedding, created_at, updated_at) "
                    f"VALUES (%s, %s, %s, %s, %s, %s, %s::text[], %s, %s, %s, %s, "
                    f"COALESCE(%s::timestamptz, now()), COALESCE(%s::timestamptz, now())) "
                    f"RETURNING {_MEMORY_COLS}",
                    (
                        name, scope, type, description, body, source, norm_tags or [], exp_dt, sup_id,
                        _hash(description, body), emb, created_dt, created_dt,
                    ),
                )
            ).fetchone()
            await self._replace_memory_chunks(conn, row["id"], chunk_pairs, clear=False)
            await self._relink(conn, row["id"], scope, body)
        out: dict[str, Any] = {"status": "saved", "memory": _memory_out(row, body=False)}
        if chunk_pairs:
            out["chunks"] = len(chunk_pairs)
        warn = _combine_warnings(
            dream.oversized_warning(description, body, chunks=len(chunk_pairs) or None),
            _past_expiry_warning(exp_dt),
        )
        if warn:
            out["warning"] = warn
        return out

    async def get(self, name: str, scope: str | None = None, count_access: bool = True) -> dict[str, Any]:
        async with self.pool.connection() as conn:
            row = await self._find(conn, name, scope)
            if count_access:
                await conn.execute(
                    "UPDATE memories SET access_count = access_count + 1, last_accessed_at = now() WHERE id = %s",
                    (row["id"],),
                )
            out_links = await (
                await conn.execute(
                    "SELECT m.name, m.scope FROM links l JOIN memories m ON m.id = l.dst_id "
                    "WHERE l.src_id = %s ORDER BY m.scope, m.name",
                    (row["id"],),
                )
            ).fetchall()
            in_links = await (
                await conn.execute(
                    "SELECT m.name, m.scope FROM links l JOIN memories m ON m.id = l.src_id "
                    "WHERE l.dst_id = %s ORDER BY m.scope, m.name",
                    (row["id"],),
                )
            ).fetchall()
            sup_row = None
            if row.get("supersedes"):
                sup_row = await (
                    await conn.execute("SELECT name, scope FROM memories WHERE id = %s", (row["supersedes"],))
                ).fetchone()
            sup_by = await (
                await conn.execute(
                    "SELECT name, scope FROM memories WHERE supersedes = %s ORDER BY scope, name",
                    (row["id"],),
                )
            ).fetchall()
        out = _memory_out(row)
        out["links_to"] = [f"{r['scope']}/{r['name']}" for r in out_links]
        out["linked_from"] = [f"{r['scope']}/{r['name']}" for r in in_links]
        if sup_row:
            out["supersedes"] = f"{sup_row['scope']}/{sup_row['name']}"
        if sup_by:
            out["superseded_by"] = [f"{r['scope']}/{r['name']}" for r in sup_by]
        return out

    async def update(
        self,
        name: str,
        scope: str | None = None,
        description: str | None = None,
        body: str | None = None,
        type: str | None = None,
        status: str | None = None,
        tags: list[str] | None = None,
        expires_at: str | None = None,
        supersedes: str | None = None,
        reason: str = "update",
    ) -> dict[str, Any]:
        if type is not None and type not in TYPES:
            raise MemdError(f"type must be one of {', '.join(TYPES)}")
        if status is not None and status not in MEMORY_STATUSES:
            raise MemdError(f"status must be one of {', '.join(MEMORY_STATUSES)}")
        if not isinstance(reason, str):
            raise MemdError("reason must be a string")
        self._guard(reason)
        if description is not None and not isinstance(description, str):
            raise MemdError("description must be a string")
        if body is not None and not isinstance(body, str):
            raise MemdError("body must be a string")
        norm_tags = normalize_tags(tags)
        if tags is not None:
            self._guard(*tags)
        clear_expiry = False
        exp_dt: datetime | None = None
        if expires_at is not None:
            if not isinstance(expires_at, str):
                raise MemdError("expires_at must be an ISO-8601 timestamp string or '' to clear")
            if expires_at.strip() == "":
                clear_expiry = True
            else:
                exp_dt = parse_timestamptz(expires_at, "expires_at")
        clear_supersedes = False
        if supersedes is not None:
            if not isinstance(supersedes, str):
                raise MemdError("supersedes must be a memory name, 'scope/name', or '' to clear")
            if supersedes.strip() == "":
                clear_supersedes = True
            else:
                self._guard(supersedes)
        # Embed without holding a connection, then apply under a row lock. If the memory changed
        # meanwhile (a concurrent update), start over from the new version so no edit is lost.
        for _attempt in range(3):
            async with self.pool.connection() as conn:
                row = await self._find(conn, name, scope)
            new_desc = (description if description is not None else row["description"]).strip()
            new_body = (body if body is not None else row["body"]).strip()
            if not new_desc or not new_body:
                raise MemdError("description and body cannot be empty")
            self._guard(new_desc, new_body)
            emb, chunk_pairs = await self._prepare_memory_embeddings(new_desc, new_body)
            async with self.pool.connection() as conn, conn.transaction():
                locked = await self._find(conn, row["name"], row["scope"], lock=True)
                if locked["updated_at"] != row["updated_at"]:
                    continue
                new_exp = None if clear_expiry else (exp_dt if expires_at is not None else locked.get("expires_at"))
                if clear_supersedes:
                    new_sup = None
                elif supersedes is not None:
                    new_sup = await self._resolve_supersedes(conn, supersedes, locked["scope"], self_id=locked["id"])
                else:
                    new_sup = locked.get("supersedes")
                row = await self._apply_update(
                    conn, locked, new_desc, new_body, type, status, norm_tags, new_exp, new_sup, emb, reason, chunk_pairs
                )
            out: dict[str, Any] = {"status": "updated", "memory": _memory_out(row, body=False)}
            if chunk_pairs:
                out["chunks"] = len(chunk_pairs)
            warn = _combine_warnings(
                dream.oversized_warning(new_desc, new_body, chunks=len(chunk_pairs) or None),
                _past_expiry_warning(exp_dt) if exp_dt is not None else None,
            )
            if warn:
                out["warning"] = warn
            return out
        raise MemdError(f"'{name}' kept changing during the update; try again")

    async def _apply_update(
        self, conn, row, new_desc, new_body, type, status, tags, new_exp, new_sup, emb, reason, chunk_pairs=()
    ) -> dict[str, Any]:
        await self._snapshot(conn, row, reason)
        new_tags = list(row.get("tags") or []) if tags is None else tags
        row = await (
            await conn.execute(
                f"UPDATE memories SET description=%s, body=%s, type=COALESCE(%s::memory_type, type), "
                f"status=COALESCE(%s::memory_status, status), tags=%s::text[], expires_at=%s, supersedes=%s, "
                f"content_hash=%s, embedding=%s, updated_at=now() "
                f"WHERE id=%s RETURNING {_MEMORY_COLS}",
                (new_desc, new_body, type, status, new_tags, new_exp, new_sup, _hash(new_desc, new_body), emb, row["id"]),
            )
        ).fetchone()
        await self._replace_memory_chunks(conn, row["id"], list(chunk_pairs))
        await self._relink(conn, row["id"], row["scope"], new_body)
        return row

    async def forget(self, name: str, reason: str, scope: str | None = None) -> dict[str, Any]:
        if not isinstance(reason, str):
            raise MemdError("reason must be a string")
        self._guard(reason)
        async with self.pool.connection() as conn, conn.transaction():
            row = await self._find(conn, name, scope)
            await self._snapshot(conn, row, f"forget: {reason}")
            await conn.execute("UPDATE memories SET status='archived', updated_at=now() WHERE id=%s", (row["id"],))
        return {"status": "archived", "name": row["name"], "scope": row["scope"]}

    async def move(
        self,
        name: str,
        reason: str,
        from_scope: str | None = None,
        to_scope: str | None = None,
        new_name: str | None = None,
    ) -> dict[str, Any]:
        """Atomically re-scope and/or rename a memory in place, preserving id, history, and in-scope backlinks."""
        if not isinstance(name, str) or not name.strip():
            raise MemdError("name is required")
        source_name = slugify(name)
        if not isinstance(reason, str) or not reason.strip():
            raise MemdError("reason is required")
        reason = reason.strip()
        if to_scope is None and new_name is None:
            raise MemdError("provide to_scope and/or new_name")
        if from_scope is not None:
            if not isinstance(from_scope, str):
                raise MemdError("from_scope must be a string")
            check_scope(from_scope)
        if to_scope is not None:
            if not isinstance(to_scope, str):
                raise MemdError("to_scope must be a string")
            check_scope(to_scope)
        target_name: str | None = None
        if new_name is not None:
            if not isinstance(new_name, str):
                raise MemdError("new_name must be a string")
            target_name = slugify(new_name)
        self._guard(reason, to_scope or "", new_name or "", target_name or "")

        async with self.pool.connection() as conn, conn.transaction():
            row = await self._find(conn, source_name, from_scope, lock=True, scope_param="from_scope")
            final_scope = to_scope if to_scope is not None else row["scope"]
            final_name = target_name if target_name is not None else row["name"]
            if (final_scope, final_name) == (row["scope"], row["name"]):
                raise MemdError(f"no change: '{row['name']}' is already at {row['scope']}/{row['name']}")
            conflict = await (
                await conn.execute(
                    "SELECT status::text AS status FROM memories WHERE scope = %s AND name = %s AND id <> %s",
                    (final_scope, final_name, row["id"]),
                )
            ).fetchone()
            if conflict:
                extra = f" (status: {conflict['status']})" if conflict["status"] != "active" else ""
                raise MemdError(f"a memory named '{final_name}' already exists in scope {final_scope}{extra}")
            await self._snapshot(conn, row, f"move to {final_scope}/{final_name}: {reason}")
            try:
                updated = await (
                    await conn.execute(
                        f"UPDATE memories SET scope = %s, name = %s, updated_at = now() "
                        f"WHERE id = %s RETURNING {_MEMORY_COLS}",
                        (final_scope, final_name, row["id"]),
                    )
                ).fetchone()
            except psycopg.errors.UniqueViolation:
                raise MemdError(f"a memory named '{final_name}' already exists in scope {final_scope}") from None
            await self._relink(conn, updated["id"], final_scope, updated["body"])
            incoming = await (
                await conn.execute(
                    "SELECT m.id, m.scope, m.name, m.body "
                    "FROM links l JOIN memories m ON m.id = l.src_id "
                    "WHERE l.dst_id = %s ORDER BY m.scope, m.name",
                    (updated["id"],),
                )
            ).fetchall()
            affected_backlinks: list[str] = []
            scope_changed = final_scope != row["scope"]
            name_changed = final_name != row["name"]
            for src in incoming:
                lost_visibility = scope_changed and final_scope != "global" and src["scope"] != final_scope
                if lost_visibility:
                    await self._relink(conn, src["id"], src["scope"], src["body"])
                if lost_visibility or name_changed:
                    affected_backlinks.append(f"{src['scope']}/{src['name']}")
        result: dict[str, Any] = {
            "status": "moved",
            "from": {"scope": row["scope"], "name": row["name"]},
            "memory": _memory_out(updated, body=False),
        }
        if affected_backlinks:
            result["affected_backlinks"] = affected_backlinks
        return result

    async def list(
        self,
        scope: str | None = None,
        type: str | None = None,
        status: str = "active",
        exact_scope: bool = False,
        tags: list[str] | None = None,
        tag_mode: str = "any",
        include_expired: bool = False,
        since: str | None = None,
        until: str | None = None,
    ) -> list[dict[str, Any]]:
        if status not in MEMORY_STATUSES:
            raise MemdError(f"status must be one of {', '.join(MEMORY_STATUSES)}")
        _check_bool(include_expired, "include_expired")
        since_dt, until_dt = _parse_date_range(since, until)
        conds, args = ["status = %s::memory_status"], [status]
        if not include_expired and status == "active":
            conds.append(_not_expired_sql())
        if scope:
            check_scope(scope)
            if exact_scope:
                conds.append("scope = %s")
                args.append(scope)
            else:
                sf, sargs = scope_filter(scope)
                conds.append(sf)
                args += sargs
        if type is not None:
            if type not in TYPES:
                raise MemdError(f"type must be one of {', '.join(TYPES)}")
            conds.append("type = %s::memory_type")
            args.append(type)
        tf, targs = _tag_filter(tags, tag_mode)
        if tf:
            conds.append(tf)
            args += targs
        if since_dt is not None:
            conds.append("updated_at >= %s")
            args.append(since_dt)
        if until_dt is not None:
            conds.append("updated_at <= %s")
            args.append(until_dt)
        async with self.pool.connection() as conn:
            rows = await (
                await conn.execute(
                    f"SELECT {_MEMORY_COLS} FROM memories WHERE {' AND '.join(conds)} ORDER BY scope, type, name", args
                )
            ).fetchall()
        return [_memory_out(r, body=False) for r in rows]

    async def history(self, name: str, scope: str | None = None) -> dict[str, Any]:
        async with self.pool.connection() as conn:
            row = await self._find(conn, name, scope)
            hist = await (
                await conn.execute(
                    "SELECT id, changed_at, reason, snapshot FROM memory_history WHERE memory_id=%s ORDER BY id DESC",
                    (row["id"],),
                )
            ).fetchall()
        return {
            "current": _memory_out(row),
            "versions": [
                {"version": h["id"], "changed_at": _iso(h["changed_at"]), "reason": h["reason"], "snapshot": h["snapshot"]}
                for h in hist
            ],
        }

    async def restore(self, name: str, version: int, scope: str | None = None) -> dict[str, Any]:
        sup_ref: str | None = None
        async with self.pool.connection() as conn:
            row = await self._find(conn, name, scope)
            h = await (
                await conn.execute(
                    "SELECT snapshot FROM memory_history WHERE id=%s AND memory_id=%s", (version, row["id"])
                )
            ).fetchone()
            if not h:
                raise MemdError(f"version {version} does not belong to '{row['name']}'")
            snap = h["snapshot"]
            if "supersedes" in snap:
                if snap["supersedes"]:
                    srow = await (
                        await conn.execute("SELECT scope, name FROM memories WHERE id=%s", (snap["supersedes"],))
                    ).fetchone()
                    sup_ref = f"{srow['scope']}/{srow['name']}" if srow else ""
                else:
                    sup_ref = ""
        exp_arg: str | None = None
        if "expires_at" in snap:
            exp_arg = snap["expires_at"] if snap["expires_at"] is not None else ""
        return await self.update(
            row["name"],
            row["scope"],
            description=snap["description"],
            body=snap["body"],
            type=snap["type"],
            status=snap["status"],
            tags=snap.get("tags"),
            expires_at=exp_arg,
            supersedes=sup_ref,
            reason=f"restore of version {version}",
        )

    # ── search ─────────────────────────────────────────────────────────────
    async def _candidates(self, conn, table: str, qvec, tsq: str, scope: str | None, extra: str, eargs: list):
        """Vector and FTS rankings (ID lists) for one table."""
        scope_col = "d.scope" if table == "chunks" else ("m.scope" if table == "memory_chunks" else "scope")
        sf, sargs = scope_filter(scope, scope_col)
        if table == "memories":
            base = f"FROM memories WHERE status = 'active' AND {sf} {extra}"
            id_col = "id"
            emb, tsv = "embedding", "tsv"
        elif table == "memory_chunks":
            base = f"FROM memory_chunks mc JOIN memories m ON m.id = mc.memory_id WHERE m.status = 'active' AND {sf} {extra}"
            id_col = "mc.id"
            emb, tsv = "mc.embedding", "mc.tsv"
        else:
            base = f"FROM chunks c JOIN documents d ON d.id = c.document_id WHERE d.status = 'active' AND {sf} {extra}"
            id_col = "c.id"
            emb, tsv = "c.embedding", "c.tsv"
        vec = await (
            await conn.execute(
                f"SELECT {id_col}::text AS id {base} ORDER BY {emb} <=> %s LIMIT {CANDIDATES}", [*sargs, *eargs, qvec]
            )
        ).fetchall()
        fts: list = []
        if tsq:
            fts = await (
                await conn.execute(
                    f"SELECT {id_col}::text AS id {base} AND {tsv} @@ to_tsquery('english', %s) "
                    f"ORDER BY ts_rank_cd({tsv}, to_tsquery('english', %s)) DESC LIMIT {CANDIDATES}",
                    [*sargs, *eargs, tsq, tsq],
                )
            ).fetchall()
        return [r["id"] for r in vec], [r["id"] for r in fts]

    async def _search(
        self,
        query: str,
        scope: str | None,
        kinds: tuple[str, ...],
        k: int,
        type: str | None = None,
        min_sim: dict[str, float] | None = None,
        exclude: set[str] | None = None,
        conn=None,
        qvec: np.ndarray | None = None,
        count_access: bool = True,
        tags: list[str] | None = None,
        tag_mode: str = "any",
        include_expired: bool = False,
        since: str | None = None,
        until: str | None = None,
    ) -> list[Hit]:
        """Hybrid search. Pass `conn` to run on a connection the caller already holds, `qvec`
        if the query is already embedded, and count_access=False for automatic recall."""
        if scope:
            check_scope(scope)
        if type is not None and type not in TYPES:
            raise MemdError(f"type must be one of {', '.join(TYPES)}")
        _check_bool(include_expired, "include_expired")
        since_dt, until_dt = _parse_date_range(since, until)
        mem_tf, mem_targs = _tag_filter(tags, tag_mode, "tags")
        doc_tf, doc_targs = _tag_filter(tags, tag_mode, "d.tags")
        if qvec is None:
            qvec = await self._embed_query(query)
        if conn is None:
            async with self.pool.connection() as own:
                return await self._search(
                    query,
                    scope,
                    kinds,
                    k,
                    type,
                    min_sim,
                    exclude,
                    conn=own,
                    qvec=qvec,
                    count_access=count_access,
                    tags=tags,
                    tag_mode=tag_mode,
                    include_expired=include_expired,
                    since=since,
                    until=until,
                )
        tsq = tsquery_from(query)
        hits: list[Hit] = []
        project_scope = scope if scope and scope != "global" else None
        if "memory" in kinds:
            mconds: list[str] = []
            eargs: list[Any] = []
            mc_conds: list[str] = []
            mc_eargs: list[Any] = []
            if not include_expired:
                mconds.append(f"AND {_not_expired_sql()}")
                mc_conds.append(f"AND {_not_expired_sql('m.')}")
            if type:
                mconds.append("AND type = %s::memory_type")
                eargs.append(type)
                mc_conds.append("AND m.type = %s::memory_type")
                mc_eargs.append(type)
            if mem_tf:
                mconds.append(f"AND {mem_tf}")
                eargs += mem_targs
                mc_tf, mc_targs = _tag_filter(tags, tag_mode, "m.tags")
                mc_conds.append(f"AND {mc_tf}")
                mc_eargs += mc_targs
            if since_dt is not None:
                mconds.append("AND updated_at >= %s")
                eargs.append(since_dt)
                mc_conds.append("AND m.updated_at >= %s")
                mc_eargs.append(since_dt)
            if until_dt is not None:
                mconds.append("AND updated_at <= %s")
                eargs.append(until_dt)
                mc_conds.append("AND m.updated_at <= %s")
                mc_eargs.append(until_dt)
            extra = " ".join(mconds)
            mc_extra = " ".join(mc_conds)
            vec_ids, fts_ids = await self._candidates(conn, "memories", qvec, tsq, scope, extra, eargs)
            mc_vec_ids, mc_fts_ids = await self._candidates(conn, "memory_chunks", qvec, tsq, scope, mc_extra, mc_eargs)
            best_by_mem: dict[str, Hit] = {}
            fused = rrf([vec_ids, fts_ids])
            if fused:
                rows = await (
                    await conn.execute(
                        f"SELECT {_MEMORY_COLS}, 1 - (embedding <=> %s) AS sim FROM memories WHERE id = ANY(%s::uuid[])",
                        (qvec, list(fused)),
                    )
                ).fetchall()
                for r in rows:
                    mid = str(r["id"])
                    score = boost("memory", fused[mid], r, project_scope) + SIM_WEIGHT * float(r["sim"])
                    best_by_mem[mid] = Hit("memory", mid, score, float(r["sim"]), r)
            mc_fused = rrf([mc_vec_ids, mc_fts_ids])
            if mc_fused:
                mc_rows = await (
                    await conn.execute(
                        f"SELECT {_MEMORY_COLS_M}, mc.id AS chunk_id, mc.text AS chunk_text, "
                        f"1 - (mc.embedding <=> %s) AS sim "
                        f"FROM memory_chunks mc JOIN memories m ON m.id = mc.memory_id "
                        f"WHERE mc.id = ANY(%s::uuid[])",
                        (qvec, list(mc_fused)),
                    )
                ).fetchall()
                for r in mc_rows:
                    mid = str(r["id"])
                    cid = str(r["chunk_id"])
                    score = boost("memory", mc_fused[cid], r, project_scope) + SIM_WEIGHT * float(r["sim"])
                    prev = best_by_mem.get(mid)
                    if prev is None or score > prev.score:
                        best_by_mem[mid] = Hit("memory", mid, score, float(r["sim"]), r, excerpt=r["chunk_text"])
            hits.extend(best_by_mem.values())
        if "doc" in kinds:
            dconds: list[str] = []
            deargs: list[Any] = []
            if doc_tf:
                dconds.append(f"AND {doc_tf}")
                deargs += doc_targs
            if since_dt is not None:
                dconds.append("AND d.fetched_at >= %s")
                deargs.append(since_dt)
            if until_dt is not None:
                dconds.append("AND d.fetched_at <= %s")
                deargs.append(until_dt)
            dextra = " ".join(dconds)
            vec_ids, fts_ids = await self._candidates(conn, "chunks", qvec, tsq, scope, dextra, deargs)
            fused = rrf([vec_ids, fts_ids])
            if fused:
                rows = await (
                    await conn.execute(
                        "SELECT c.id, c.document_id, c.ord, c.heading_path, c.text, d.title, d.final_url, d.scope, "
                        "1 - (c.embedding <=> %s) AS sim FROM chunks c JOIN documents d ON d.id = c.document_id "
                        "WHERE c.id = ANY(%s::uuid[])",
                        (qvec, list(fused)),
                    )
                ).fetchall()
                for r in rows:
                    hits.append(Hit("doc", str(r["id"]), boost("doc", fused[str(r["id"])], r, project_scope) + SIM_WEIGHT * float(r["sim"]), float(r["sim"]), r))
        if min_sim:
            hits = [h for h in hits if h.similarity >= min_sim.get(h.kind, 0.0)]
        if exclude:
            hits = [h for h in hits if h.id not in exclude]
        hits.sort(key=lambda h: h.score, reverse=True)
        hits = hits[:k]
        mem_ids = [h.id for h in hits if h.kind == "memory"]
        if mem_ids and count_access:
            await conn.execute(
                "UPDATE memories SET access_count = access_count + 1, last_accessed_at = now() WHERE id = ANY(%s::uuid[])",
                (mem_ids,),
            )
        return hits

    @staticmethod
    def _hit_out(h: Hit, excerpt_chars: int = 400) -> dict[str, Any]:
        r = h.row
        if h.kind == "memory":
            out = {
                "kind": "memory",
                "name": r["name"],
                "scope": r["scope"],
                "type": r["type"],
                "description": r["description"],
                "tags": list(r.get("tags") or []),
                "excerpt": (h.excerpt if h.excerpt is not None else r["body"])[:excerpt_chars],
                "score": round(h.score, 5),
                "similarity": round(h.similarity, 3),
            }
            if r.get("expires_at") is not None:
                out["expires_at"] = _iso(r["expires_at"])
            return out
        return {
            "kind": "doc",
            "document_id": str(r["document_id"]),
            "chunk": r["ord"],
            "title": r["title"],
            "url": r["final_url"],
            "section": r["heading_path"],
            "content": ingest.wrap_untrusted(r["final_url"], r["title"], r["heading_path"], r["text"]),
            "score": round(h.score, 5),
            "similarity": round(h.similarity, 3),
        }

    async def search(
        self,
        query: str,
        scope: str | None = None,
        type: str | None = None,
        k: int = 5,
        kinds: list[str] | None = None,
        tags: list[str] | None = None,
        tag_mode: str = "any",
        include_expired: bool = False,
        since: str | None = None,
        until: str | None = None,
        count_access: bool = True,
    ) -> list[dict[str, Any]]:
        norm_tags = normalize_tags(tags)
        _check_bool(include_expired, "include_expired")
        _check_bool(count_access, "count_access")
        if tag_mode not in TAG_MODES:
            raise MemdError(f"tag_mode must be one of {', '.join(TAG_MODES)}")
        if kinds is not None:
            if not isinstance(kinds, (list, tuple)) or not kinds or not all(isinstance(x, str) for x in kinds) or not (set(kinds) <= {"memory", "doc"}):
                raise MemdError("kinds must be a non-empty list of 'memory' and/or 'doc'")
            kinds_t = tuple(kinds)
        else:
            kinds_t = ("memory",) if (type is not None or norm_tags or since is not None or until is not None) else ("memory", "doc")
        hits = await self._search(
            query,
            scope,
            kinds_t,
            _clamp_int(k, "k", 1, 25),
            type=type,
            tags=norm_tags,
            tag_mode=tag_mode,
            include_expired=include_expired,
            since=since,
            until=until,
            count_access=count_access,
        )
        return [self._hit_out(h) for h in hits]

    # ── hooks ──────────────────────────────────────────────────────────────
    async def _resolve_key(self, conn, project_key: str | None, repo_ids: list[str] | None) -> str | None:
        """Map the hook's directory-name key to a key unique to the repository.

        repo_ids identify one repository (hashes of its origin URL and its path). A key whose
        registry rows match any of them is that repository's, and ids not yet registered are
        added to it, so a changed remote or a moved checkout keeps its key. Otherwise the first
        repository registered under a name keeps the plain name, and another repository with
        the same name gets `<name>-<first 8 chars of its first id>` (hook_session_start tells
        the user). Without repo_ids (`git config memd.key`), the key is used as given.
        """
        if not project_key:
            return None
        check_scope(f"project:{project_key}")  # before anything is registered under it
        if not repo_ids:
            return project_key
        if not isinstance(repo_ids, list) or not all(isinstance(r, str) and _REPO_ID.match(r) for r in repo_ids):
            raise MemdError("repo_ids must be a list of 16-64 hex character ids")
        repo_ids = list(dict.fromkeys(repo_ids))[:4]
        memo_key = (project_key, tuple(repo_ids))
        memo = self._key_memo.get(memo_key)
        if memo and time.monotonic() - memo[0] < KEY_MEMO_TTL:  # saves the registry round trip per prompt
            return memo[1]
        async with conn.transaction():
            # Serialise registrations of one name, so two new repositories can't both take it.
            await conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (project_key,))
            known = await (
                await conn.execute("SELECT repo_id, key FROM project_keys WHERE repo_id = ANY(%s)", (repo_ids,))
            ).fetchall()
            by_id = {r["repo_id"]: r["key"] for r in known}
            key = next((by_id[r] for r in repo_ids if r in by_id), None)
            if key is None:
                taken = await (
                    await conn.execute("SELECT 1 FROM project_keys WHERE key=%s LIMIT 1", (project_key,))
                ).fetchone()
                key = f"{project_key[:191]}-{repo_ids[0][:8]}" if taken else project_key
            for rid in repo_ids:
                if rid not in by_id:
                    await conn.execute(
                        "INSERT INTO project_keys (key, repo_id) VALUES (%s, %s) ON CONFLICT DO NOTHING", (key, rid)
                    )
        if len(self._key_memo) > 2000:
            self._key_memo.clear()
        self._key_memo[memo_key] = (time.monotonic(), key)
        return key

    async def _key_note(self, conn, requested: str | None, key: str | None) -> str | None:
        """A note for the user when the key needs their attention, shown at every session start
        until it no longer applies (so it can't be missed when an earlier hook call registered it)."""
        if not requested or not key:
            return None
        if key != requested:
            # Renamed because another repository has the name; worth saying until this scope is in use.
            used = await (await conn.execute(
                "SELECT 1 FROM memories WHERE scope=%s LIMIT 1", (f"project:{key}",)
            )).fetchone()
            if used:
                return None
            return (
                f"project:{requested} belongs to another repository with the same name, so this one uses "
                f"project:{key}. If it is the same project (a moved or re-cloned checkout), run "
                f"`git config memd.key {requested}` in it to share project:{requested}."
            )
        # Plain key: warn while another repository with the same name has a renamed scope that
        # isn't in use yet: if the name existed before registration, this repository may have
        # taken over memories that belong to the other one.
        other = await (await conn.execute(
            "SELECT k.key FROM project_keys k WHERE length(k.key) = length(%s) + 9 AND left(k.key, length(%s) + 1) = %s || '-' "
            "AND k.key ~ '-[0-9a-f]{8}$' "
            "AND NOT EXISTS (SELECT 1 FROM memories m WHERE m.scope = 'project:' || k.key) LIMIT 1",
            (requested, requested, requested),
        )).fetchone()
        if other:
            return (
                f"another repository named {requested!r} uses project:{other['key']}. If project:{requested}'s "
                f"memories belong to that one instead of this one, run `git config memd.key <new name>` here and "
                f"`git config memd.key {requested}` there."
            )
        return None

    async def hook_session_start(
        self,
        project_key: str | None,
        session_id: str | None = None,
        repo_ids: list[str] | None = None,
        source: str | None = None,
        scope_unknown: bool = False,
    ) -> str:
        async with self.pool.connection() as conn:
            requested = project_key
            project_key = await self._resolve_key(conn, project_key, repo_ids)
            key_note = await self._key_note(conn, requested, project_key) if repo_ids else None
            scope = f"project:{project_key}" if project_key else None
            if session_id:
                await conn.execute("DELETE FROM session_injections WHERE injected_at < now() - interval '7 days'")
                if source in ("compact", "clear"):
                    # The earlier recall injections are gone from the model's context, so let
                    # hook_prompt offer them again.
                    await conn.execute("DELETE FROM session_injections WHERE session_id=%s", (session_id,))
            glob = await (
                await conn.execute(
                    f"SELECT name, type::text AS type, description FROM memories WHERE scope='global' AND status='active' "
                    f"AND {_not_expired_sql()} AND type IN ('user','feedback') ORDER BY type, updated_at DESC"
                )
            ).fetchall()
            proj = []
            if scope:
                proj = await (
                    await conn.execute(
                        f"SELECT name, type::text AS type, description FROM memories WHERE scope=%s AND status='active' "
                        f"AND {_not_expired_sql()} ORDER BY type, updated_at DESC",
                        (scope,),
                    )
                ).fetchall()
            ndocs = (await (await conn.execute(
                "SELECT count(*) AS n FROM documents WHERE status='active' AND scope IN ('global', %s)", (scope or "global",)
            )).fetchone())["n"]
            inbox_counts = await _inbox_counts(conn)
        lines = ["<memd-context>"]
        if scope:
            lines.append(f"memd scope for this project: {scope}  (pass it as `scope` when saving project memories)")
        elif scope_unknown:
            lines.append(
                "memd couldn't determine this project's scope (git was too slow to answer). Search without a scope, "
                "and ask the user which scope to use before saving project memories."
            )
        else:
            lines.append("memd: no project scope for this directory; save memories with scope 'global'.")
        if key_note:
            lines.append(f"Note for the user: {key_note}")
        lines.append("Use the memd MCP tools (memd_search, memd_get, memd_save, …) for memory; do not write memory files.")
        if glob:
            lines.append("\nGlobal memories (user / feedback):")
            lines += [f"- [{r['type']}] {r['name']}: {r['description']}" for r in glob]
        if proj:
            lines.append(f"\nProject memories ({scope}):")
            lines += [f"- [{r['type']}] {r['name']}: {r['description']}" for r in proj]
        if ndocs:
            lines.append(f"\n{ndocs} ingested document(s) are searchable with memd_doc_search.")
        if inbox_counts["pending"]:
            lines.append(f"\n{inbox_counts['pending']} past session(s) await memory review: run /mcp__memd__daydream when convenient.")
        if inbox_counts["unreadable"]:
            lines.append(
                f"\n{inbox_counts['unreadable']} queued session transcript(s) could not be read (memd_review_inbox shows "
                "why); tell the user, since it usually means the transcripts mount is misconfigured."
            )
        lines.append("</memd-context>")
        text = "\n".join(lines)
        if len(text) > CONTEXT_LIMIT:
            text = text[: CONTEXT_LIMIT - 60] + "\n… (truncated; use memd_list)\n</memd-context>"
        return text

    async def hook_prompt(
        self,
        prompt: str,
        project_key: str | None,
        session_id: str | None,
        repo_ids: list[str] | None = None,
        scope_unknown: bool = False,
    ) -> str:
        prompt = (prompt or "").strip()
        # hooks/memd_hook.py applies the same rule (MIN_PROMPT_CHARS) before calling: keep in step.
        if len(prompt) < 15 or prompt.startswith("/"):
            return ""
        # Embed before taking a connection, then do everything on one connection.
        prompt = prompt[:PROMPT_MAX_CHARS]
        qvec = await self._embed_query(prompt)
        async with self.pool.connection() as conn:
            project_key = await self._resolve_key(conn, project_key, repo_ids)
            exclude: set[str] = set()
            if session_id:
                rows = await (
                    await conn.execute("SELECT item_id::text AS id FROM session_injections WHERE session_id=%s", (session_id,))
                ).fetchall()
                exclude = {r["id"] for r in rows}
            # No key normally means "not in a project" (search everything); when the hook couldn't
            # tell, stay in global scope so another repository's project memories don't leak in.
            scope = f"project:{project_key}" if project_key else ("global" if scope_unknown else None)
            hits = await self._search(
                prompt,
                scope,
                ("memory", "doc"),
                k=10,
                min_sim={"memory": self.s.hook_min_sim_memory, "doc": self.s.hook_min_sim_doc},
                exclude=exclude,
                conn=conn,
                qvec=qvec,
                count_access=False,  # automatic recall isn't use; counting it would feed back into ranking
            )
            mems = [h for h in hits if h.kind == "memory"][:3]
            docs = [h for h in hits if h.kind == "doc"][:1]
            if not mems and not docs:
                return ""
            closing = "</memd-recall>"
            parts = ["<memd-recall>"]
            used = len(parts[0]) + len(closing) + 4
            shown: list[Hit] = []
            for h in mems + docs:
                r = h.row
                if h.kind == "memory":
                    src_body = h.excerpt if h.excerpt is not None else r["body"]
                    body = src_body if len(src_body) <= 1200 else src_body[:1200] + " …"
                    part = f"[{r['type']}] {r['name']} ({r['scope']}): {r['description'][:500]}\n{body}"
                else:
                    text = r["text"] if len(r["text"]) <= RECALL_DOC_CHARS else r["text"][:RECALL_DOC_CHARS] + " …"
                    part = ingest.wrap_untrusted(r["final_url"], r["title"], r["heading_path"], text)
                # Leave out a part that doesn't fit rather than cutting it: a cut could drop the
                # closing tag that marks where untrusted text ends.
                if used + len(part) + 2 > CONTEXT_LIMIT:
                    continue
                parts.append(part)
                used += len(part) + 2
                shown.append(h)
            if not shown:
                return ""
            parts.append(closing)
            if session_id:
                async with conn.cursor() as cur:
                    await cur.executemany(
                        "INSERT INTO session_injections (session_id, item_id) VALUES (%s, %s) ON CONFLICT DO NOTHING",
                        [(session_id, h.id) for h in shown],
                    )
        return "\n\n".join(parts)

    # ── inbox ──────────────────────────────────────────────────────────────
    async def inbox_add(
        self,
        session_id: str,
        transcript_path: str,
        project_key: str | None = None,
        repo_ids: list[str] | None = None,
        scope_unknown: bool = False,
    ) -> dict[str, Any]:
        if not session_id or not transcript_path:
            raise MemdError("session_id and transcript_path are required")
        if not transcript_path.startswith("/"):
            raise MemdError("transcript_path must be an absolute path")
        async with self.pool.connection() as conn:
            project_key = await self._resolve_key(conn, project_key, repo_ids)
            await conn.execute(
                "INSERT INTO inbox (session_id, transcript_path, project_key, scope_unknown) VALUES (%s, %s, %s, %s) "
                "ON CONFLICT (session_id) DO UPDATE SET transcript_path = EXCLUDED.transcript_path, "
                "project_key = COALESCE(EXCLUDED.project_key, inbox.project_key), "
                "scope_unknown = (EXCLUDED.project_key IS NULL AND (EXCLUDED.scope_unknown OR inbox.scope_unknown)), "
                "queued_at = now(), reviewed_at = NULL, unreadable_at = NULL, last_error = NULL",
                (session_id, transcript_path, project_key, bool(scope_unknown and not project_key)),
            )
        return {"status": "queued", "session_id": session_id}

    def _read_transcript(self, transcript_path: str, max_chars: int) -> str:
        """Blocking (path resolution and file reads): call through a worker thread."""
        path = inbox.map_path(transcript_path, self.s.host_transcripts_dir, self.s.transcripts_dir)
        return inbox.excerpt(path, max_chars)

    async def inbox_review(
        self,
        limit: int = 2,
        max_chars: int = 30_000,
        min_chars: int = 1_500,
        retry_unreadable: bool = False,
        dismiss_unreadable: bool = False,
    ) -> dict[str, Any]:
        limit = _clamp_int(limit, "limit", 1, 5)
        max_chars = _clamp_int(max_chars, "max_chars", 1, 500_000)
        min_chars = _clamp_int(min_chars, "min_chars", 0)
        if max_chars < min_chars:
            raise MemdError("max_chars must be >= min_chars")
        items: list[dict[str, Any]] = []
        skipped = 0
        async with self.pool.connection() as conn:
            if dismiss_unreadable:
                await conn.execute(
                    "UPDATE inbox SET reviewed_at = now() WHERE reviewed_at IS NULL AND unreadable_at IS NOT NULL"
                )
            elif retry_unreadable:
                await conn.execute(
                    "UPDATE inbox SET unreadable_at = NULL, last_error = NULL WHERE reviewed_at IS NULL AND unreadable_at IS NOT NULL"
                )
            # Keep going through batches until `limit` sessions are found or the inbox runs out:
            # a batch made only of short or unreadable sessions must not end daydream's phase 1.
            while len(items) < limit:
                rows = await (
                    await conn.execute(
                        "SELECT session_id, transcript_path, project_key, scope_unknown, queued_at FROM inbox "
                        "WHERE reviewed_at IS NULL AND unreadable_at IS NULL AND NOT (session_id = ANY(%s)) "
                        "ORDER BY queued_at LIMIT 50",
                        ([i["session_id"] for i in items],),
                    )
                ).fetchall()
                if not rows:
                    break
                for r in rows:
                    if len(items) >= limit:
                        break
                    try:
                        text = await anyio.to_thread.run_sync(self._read_transcript, r["transcript_path"], max_chars)
                    except (OSError, ValueError) as exc:  # inbox.TranscriptPathError is a ValueError
                        # Never drop a session on a guess: a missing file may be pruned or may be a
                        # wrong mount or MEMD_HOST_TRANSCRIPTS_DIR. Park it with the reason; the
                        # user retries after a fix or dismisses (memd_review_inbox).
                        log.warning("inbox %s unreadable: %s", r["session_id"], exc)
                        await conn.execute(
                            "UPDATE inbox SET unreadable_at = now(), last_error = %s WHERE session_id = %s",
                            (f"{type(exc).__name__}: {exc}"[:500], r["session_id"]),
                        )
                        continue
                    if len(text) < min_chars:
                        await conn.execute("UPDATE inbox SET reviewed_at = now() WHERE session_id = %s", (r["session_id"],))
                        skipped += 1
                        continue
                    items.append(
                        {
                            "session_id": r["session_id"],
                            "scope": (
                                f"project:{r['project_key']}" if r["project_key"]
                                else "unknown" if r["scope_unknown"] else "global"
                            ),
                            "queued_at": _iso(r["queued_at"]),
                            "transcript": text,
                        }
                    )
            counts = await _inbox_counts(conn)
            examples = []
            if counts["unreadable"]:
                examples = await (await conn.execute(
                    "SELECT session_id, last_error AS error FROM inbox WHERE reviewed_at IS NULL AND unreadable_at IS NOT NULL "
                    "ORDER BY unreadable_at DESC LIMIT 3"
                )).fetchall()
        out: dict[str, Any] = {
            "sessions": items,
            "auto_skipped_short_sessions": skipped,
            "pending_after_these": max(0, counts["pending"] - len(items)),
            "next_step": "Extract durable user/feedback/project/reference facts, save or update them, then call memd_inbox_done with these session_ids.",
        }
        if counts["unreadable"]:
            out["unreadable_sessions"] = counts["unreadable"]
            out["unreadable_examples"] = [dict(e) for e in examples]
            out["unreadable_hint"] = (
                "These transcripts could not be read and are parked, not lost. Tell the user: the files may "
                "have been deleted, or the transcripts mount or MEMD_HOST_TRANSCRIPTS_DIR may be wrong. After a fix, call "
                "memd_review_inbox(retry_unreadable=true); if the user doesn't want them, "
                "memd_review_inbox(dismiss_unreadable=true)."
            )
        return out

    async def inbox_done(self, session_ids: list[str]) -> dict[str, Any]:
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "UPDATE inbox SET reviewed_at = now() WHERE session_id = ANY(%s) AND reviewed_at IS NULL", (session_ids,)
            )
        return {"status": "done", "marked": cur.rowcount}

    # ── documents ──────────────────────────────────────────────────────────
    def _validate_doc_metadata(self, tags: list[str] | None, note: str | None) -> tuple[list[str] | None, str | None]:
        if note is not None:
            if not isinstance(note, str):
                raise MemdError("note must be a string")
            if len(note) > 2000:
                raise MemdError("note must be at most 2000 characters")
            self._guard(note)
        if tags is not None:
            if not isinstance(tags, list) or not all(isinstance(t, str) for t in tags):
                raise MemdError("tags must be a list of strings")
            if len(tags) > MAX_TAGS:
                raise MemdError(f"at most {MAX_TAGS} tags are allowed")
            if any(len(t) > MAX_TAG_LEN for t in tags):
                raise MemdError(f"each tag must be at most {MAX_TAG_LEN} characters")
            if tags:
                self._guard(*tags)
            return normalize_tags(tags), note
        return None, note

    async def ingest_url(
        self,
        url: str,
        scope: str = "global",
        tags: list[str] | None = None,
        note: str | None = None,
        refresh: bool = False,
        follow: bool = True,
        max_pages: int | None = None,
        depth: int | None = None,
    ) -> dict[str, Any]:
        """Ingest `url` and, unless follow=False, the sub-pages it links to.

        A sub-page is a link on the same scheme and host whose path is below the start
        page's path (see ingest.subpage_base). Each one is fetched through memd-fetch,
        so the address policy applies to it exactly as to the start page.
        """
        tags, note = self._validate_doc_metadata(tags, note)
        if follow:
            max_pages = _clamp_int(self.s.crawl_max_pages if max_pages is None else max_pages, "max_pages", 0, 500)
            depth = _clamp_int(self.s.crawl_depth if depth is None else depth, "depth", 0, 3)
        root, links = await self._ingest_one(url, scope, tags, note, refresh, want_links=follow)
        if not follow:
            return root
        try:
            root_url = ingest.normalize_url(root["url"])
        except ingest.IngestError:
            root_url = root["url"]
        seen = {ingest.normalize_url(url), root_url}
        # Links are compared after normalize_url (lower-cased host), so derive the base from the
        # normalized URL too, or a mixed-case or explicit-port redirect target matches nothing.
        base = ingest.subpage_base(root_url)
        # A section's landing page (e.g. /v2.15/rancher-manager) often links only to its
        # siblings (/v2.15/getting-started/...). With nothing below it, look one level up.
        if not any(self._is_candidate(link, base, seen) for link in links):
            up = ingest.parent_base(base)
            if up and any(self._is_candidate(link, up, seen) for link in links):
                base = up
        counts: Counter[str] = Counter()
        pages: list[dict[str, Any]] = []
        failed: list[dict[str, str]] = []
        over_limit = 0
        # Breadth-first, one level at a time; pages within a level are fetched and embedded
        # concurrently (bounded), since one slow host would otherwise serialise the whole crawl.
        limiter = anyio.CapacityLimiter(CRAWL_CONCURRENCY)
        reported: dict[str, int | None] = {root["url"]: None}  # final URL -> index in pages
        level_links = list(links) if depth else []
        for level in range(1, depth + 1):
            batch: list[str] = []
            for link in level_links:
                try:
                    link = ingest.normalize_url(link)
                except ingest.IngestError:
                    continue
                if link in seen or link in reported or not ingest.is_subpage(link, base):
                    continue
                seen.add(link)
                if len(pages) + len(failed) + len(batch) >= max_pages:
                    over_limit += 1
                    continue
                batch.append(link)
            results: list[Any] = [None] * len(batch)

            async def one(i: int, link: str, want_links: bool, out: list[Any]) -> None:
                async with limiter:
                    try:
                        out[i] = await self._ingest_one(
                            link, scope, tags, None, refresh, parent_id=root["document_id"], want_links=want_links
                        )
                    except MemdError as exc:
                        out[i] = exc
                    except Exception as exc:  # one bad page must not abort the others
                        log.exception("sub-page %s failed", link)
                        out[i] = exc

            async with anyio.create_task_group() as tg:
                for i, link in enumerate(batch):
                    tg.start_soon(one, i, link, level < depth, results)
            level_links = []
            for link, res in zip(batch, results, strict=True):
                if isinstance(res, BaseException):
                    failed.append({"url": link, "error": f"{str(res) or type(res).__name__}"[:300]})
                    continue
                page, sub = res
                entry = {"title": page["title"], "url": page["url"], "status": page["status"], "chunks": page["chunks"]}
                if page["url"] in reported:
                    # Another link in this crawl redirected to the same page. Report it once,
                    # with the status of the run that stored it.
                    idx = reported[page["url"]]
                    if idx is not None and pages[idx]["status"] == "unchanged" and page["status"] != "unchanged":
                        counts[pages[idx]["status"]] -= 1
                        counts[page["status"]] += 1
                        pages[idx] = entry
                    continue
                reported[page["url"]] = len(pages)
                counts[page["status"]] += 1
                pages.append(entry)
                level_links.extend(sub)
        root["subpages"] = {
            "under": base,
            "depth": depth,
            "limit": max_pages,
            "count": len(pages),
            "by_status": {k: v for k, v in counts.items() if v},
            "failed": failed,
            "not_followed_over_limit": over_limit,
            "pages": pages,
        }
        return root

    @staticmethod
    def _is_candidate(link: str, base: str, seen: set[str]) -> bool:
        try:
            link = ingest.normalize_url(link)
        except ingest.IngestError:
            return False
        return link not in seen and ingest.is_subpage(link, base)

    async def _ingest_one(
        self,
        url: str,
        scope: str,
        tags: list[str] | None,
        note: str | None,
        refresh: bool,
        parent_id: str | None = None,
        want_links: bool = False,
    ) -> tuple[dict[str, Any], list[str]]:
        """Ingest a single page. Returns its result and the links found on it."""
        try:
            url = ingest.normalize_url(url)
        except ingest.IngestError as exc:
            raise MemdError(str(exc)) from exc
        check_scope(scope)
        async with self.pool.connection() as conn:
            existing = await (
                await conn.execute(
                    "SELECT id, title, final_url, etag, last_modified, content_hash, content_type, links, "
                    "status::text AS status, (SELECT count(*) FROM chunks c WHERE c.document_id = d.id) AS nchunks "
                    "FROM documents d WHERE (url = %s OR final_url = %s) AND scope = %s "
                    "ORDER BY (status = 'active') DESC, fetched_at DESC LIMIT 1",
                    (url, url, scope),
                )
            ).fetchone()
        # Pages ingested before links were recorded have NULL links: fetch them again
        # (unconditionally, since a 304 carries no links) when their links are needed.
        need_links = bool(
            want_links and existing and existing["links"] is None
            and existing["content_type"] in ("text/html", "application/xhtml+xml")
        )
        if existing and not refresh and existing["status"] == "active" and not need_links:
            return {
                "status": "exists",
                "document_id": str(existing["id"]),
                "title": existing["title"],
                "url": existing["final_url"],
                "chunks": existing["nchunks"],
                "hint": "Already ingested. Pass refresh=true to re-fetch.",
            }, existing["links"] or []
        conditional = existing and refresh and not need_links
        try:
            fetched = await ingest.fetch(
                self.s.fetch_url,
                url,
                etag=existing["etag"] if conditional else None,
                last_modified=existing["last_modified"] if conditional else None,
            )
        except ingest.IngestError as exc:
            raise MemdError(f"could not ingest {url}: {exc}") from exc

        if fetched.get("status") == "not_modified" and existing:
            async with self.pool.connection() as conn:
                await conn.execute("UPDATE documents SET fetched_at = now(), status='active' WHERE id = %s", (existing["id"],))
            return {
                "status": "unchanged", "document_id": str(existing["id"]), "title": existing["title"],
                "url": existing["final_url"], "chunks": existing["nchunks"],
            }, existing["links"] or []

        links = [str(x) for x in (fetched.get("links") or [])][:1000]
        text, redactions = guard.redact(chunker.clean(fetched["text"]))
        if len(text.encode()) > self.s.max_text_bytes:
            raise MemdError(f"refused: extracted text is over {self.s.max_text_bytes:,} bytes")
        if not text.strip():
            raise MemdError("refused: no readable text was extracted from the page")
        content_hash = hashlib.sha256(text.encode()).hexdigest()
        final_url = fetched["final_url"]
        title, title_redactions = guard.redact((fetched.get("title") or final_url).strip()[:500])
        redactions += title_redactions

        async with self.pool.connection() as conn:
            if not existing:
                existing = await (
                    await conn.execute(
                        "SELECT id, content_hash, (SELECT count(*) FROM chunks c WHERE c.document_id = d.id) AS nchunks "
                        "FROM documents d WHERE final_url = %s AND scope = %s",
                        (final_url, scope),
                    )
                ).fetchone()
            if existing and existing["content_hash"] == content_hash:
                await conn.execute(
                    "UPDATE documents SET fetched_at = now(), status='active', etag=%s, last_modified=%s, links=%s WHERE id = %s",
                    (fetched.get("etag"), fetched.get("last_modified"), links, existing["id"]),
                )
                return {
                    "status": "unchanged", "document_id": str(existing["id"]), "title": title,
                    "url": final_url, "chunks": existing["nchunks"],
                }, links

        chunks = chunker.chunk_markdown(text)
        if not chunks:
            raise MemdError("refused: the page produced no indexable text")
        if len(chunks) > self.s.max_chunks:
            raise MemdError(f"refused: the page splits into {len(chunks)} chunks (limit {self.s.max_chunks})")
        embs = await self._embed_passages([f"{c.heading_path}\n{c.text}" if c.heading_path else c.text for c in chunks])

        meta = (final_url, title, fetched.get("content_type", ""), content_hash, fetched.get("etag"), fetched.get("last_modified"), text, redactions, links)
        try:
            doc_id, status = await self._store_document(existing, meta, url, scope, tags, note, parent_id, chunks, embs)
        except psycopg.errors.UniqueViolation:
            # Another document already holds final_url: a concurrent ingest stored the page first
            # (two links redirecting to it), or this document's URL now redirects to a page that
            # is ingested as another document.
            async with self.pool.connection() as conn:
                other = await (await conn.execute(
                    "SELECT id, (SELECT count(*) FROM chunks c WHERE c.document_id = d.id) AS nchunks "
                    "FROM documents d WHERE final_url = %s AND scope = %s",
                    (final_url, scope),
                )).fetchone()
                if not other:
                    raise
                if existing and existing["id"] != other["id"]:
                    # The old copy is superseded: archive it so search and recall don't serve its
                    # stale chunks, and so the next ingest of its URL lands on the other document.
                    await conn.execute(
                        "UPDATE documents SET status='archived' WHERE id = %s", (existing["id"],)
                    )
            out = {
                "status": "redirected" if existing else "unchanged",
                "document_id": str(other["id"]), "title": title, "url": final_url, "chunks": other["nchunks"],
            }
            if existing:
                out["hint"] = f"{url} now resolves to {final_url}, which is ingested as this document; the old copy was archived."
            return out, links
        return {
            "status": status,
            "document_id": str(doc_id),
            "title": title,
            "url": final_url,
            "content_type": fetched.get("content_type"),
            "chunks": len(chunks),
            "redactions": redactions,
            "excerpt": ingest.wrap_untrusted(final_url, title, chunks[0].heading_path, chunks[0].text[:400]),
            "suggestion": "Offer to save a short `reference` memory (what the page covers and why it matters) that names this URL.",
        }, links

    async def _store_document(self, existing, meta, url, scope, tags, note, parent_id, chunks, embs):
        async with self.pool.connection() as conn, conn.transaction():
            if existing:
                doc_id = existing["id"]
                # Serialise concurrent refreshes of one document (its chunks are replaced below).
                await conn.execute("SELECT 1 FROM documents WHERE id = %s FOR UPDATE", (doc_id,))
                await conn.execute(
                    "INSERT INTO document_versions (document_id, text, content_hash, fetched_at) "
                    "SELECT id, text, content_hash, fetched_at FROM documents WHERE id = %s",
                    (doc_id,),
                )
                await conn.execute("DELETE FROM chunks WHERE document_id = %s", (doc_id,))
                await conn.execute(
                    "UPDATE documents SET final_url=%s, title=%s, content_type=%s, content_hash=%s, etag=%s, last_modified=%s, "
                    "text=%s, redactions=%s, links=%s, fetched_at=now(), status='active', "
                    "tags = CASE WHEN %s::text[] IS NULL THEN tags ELSE %s::text[] END, note = COALESCE(%s, note) WHERE id=%s",
                    (*meta, tags, tags, note, doc_id),
                )
                status = "refreshed"
            else:
                doc_id = (
                    await (
                        await conn.execute(
                            "INSERT INTO documents (final_url, title, content_type, content_hash, etag, last_modified, text, "
                            "redactions, links, url, scope, tags, note, parent_id) "
                            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::uuid) RETURNING id",
                            (*meta, url, scope, tags or [], note, parent_id),
                        )
                    ).fetchone()
                )["id"]
                status = "ingested"
            async with conn.cursor() as cur:
                await cur.executemany(
                    "INSERT INTO chunks (document_id, ord, heading_path, text, embedding) VALUES (%s, %s, %s, %s, %s)",
                    [(doc_id, i, c.heading_path, c.text, e) for i, (c, e) in enumerate(zip(chunks, embs, strict=True))],
                )
        return doc_id, status

    async def ingest_local(
        self,
        path: str = "",
        scope: str = "global",
        tags: list[str] | None = None,
        note: str | None = None,
        refresh: bool = False,
        recursive: bool = True,
        max_files: int | None = None,
    ) -> dict[str, Any]:
        """Ingest a local file or directory from the read-only docs mount (`MEMD_DOCS_DIR`).

        Supported files are UTF-8 text/markup (`.md`, `.markdown`, `.txt`, `.rst`, `.adoc`).
        All paths are strictly contained within `MEMD_DOCS_DIR`; traversal, dotfiles, and
        symlinks are refused. Content is cleaned, secret-redacted, and wrapped as untrusted.
        """
        check_scope(scope)
        _check_bool(refresh, "refresh")
        _check_bool(recursive, "recursive")
        tags, note = self._validate_doc_metadata(tags, note)

        try:
            target, rel_path = await anyio.to_thread.run_sync(
                local_docs.resolve_doc_path, path, self.s.docs_dir
            )
            is_file = await anyio.to_thread.run_sync(target.is_file)
            is_dir = False if is_file else await anyio.to_thread.run_sync(target.is_dir)
        except local_docs.LocalDocError as exc:
            raise MemdError(str(exc)) from None
        except OSError as exc:
            raise MemdError(f"cannot access {path or '.'}: {exc.strerror or type(exc).__name__}") from None

        if is_file:
            return await self._ingest_local_one(target, rel_path, scope, tags, note, refresh)
        if not is_dir:
            raise MemdError(f"not a regular file or directory: {rel_path or '.'}")

        limit = _clamp_int(self.s.local_max_files if max_files is None else max_files, "max_files", 1, 500)
        docs_root = Path(self.s.docs_dir)
        try:
            entries, skipped_over_limit = await anyio.to_thread.run_sync(
                lambda: local_docs.iter_local_files(target, docs_root, recursive=recursive, max_files=limit)
            )
        except local_docs.LocalDocError as exc:
            raise MemdError(str(exc)) from None

        counts: Counter[str] = Counter()
        files: list[dict[str, Any]] = []
        failed: list[dict[str, str]] = []
        for fp, rel in entries:
            try:
                res = await self._ingest_local_one(fp, rel, scope, tags, note, refresh)
            except MemdError as exc:
                failed.append({"path": rel, "error": str(exc)[:300]})
                continue
            except Exception as exc:
                log.exception("local document %s failed", rel)
                failed.append({"path": rel, "error": f"{str(exc) or type(exc).__name__}"[:300]})
                continue
            counts[res["status"]] += 1
            files.append({
                "document_id": res["document_id"],
                "path": rel,
                "url": res["url"],
                "title": res["title"],
                "status": res["status"],
                "chunks": res["chunks"],
            })
        return {
            "path": rel_path or ".",
            "recursive": recursive,
            "limit": limit,
            "count": len(files),
            "by_status": {k: v for k, v in counts.items() if v},
            "failed": failed,
            "skipped_over_limit": skipped_over_limit,
            "files": files,
        }

    async def _ingest_local_one(
        self,
        file_path: Path,
        rel_path: str,
        scope: str,
        tags: list[str] | None,
        note: str | None,
        refresh: bool,
    ) -> dict[str, Any]:
        local_uri = local_docs.to_local_uri(rel_path)
        async with self.pool.connection() as conn:
            existing = await (
                await conn.execute(
                    "SELECT id, title, final_url, content_hash, content_type, status::text AS status, "
                    "(SELECT count(*) FROM chunks c WHERE c.document_id = d.id) AS nchunks "
                    "FROM documents d WHERE (url = %s OR final_url = %s) AND scope = %s "
                    "ORDER BY (status = 'active') DESC, fetched_at DESC LIMIT 1",
                    (local_uri, local_uri, scope),
                )
            ).fetchone()
        if existing and not refresh and existing["status"] == "active":
            return {
                "status": "exists",
                "document_id": str(existing["id"]),
                "title": existing["title"],
                "url": existing["final_url"],
                "chunks": existing["nchunks"],
                "hint": "Already ingested. Pass refresh=true to re-read.",
            }

        try:
            raw_title, content_type, raw_text = await anyio.to_thread.run_sync(
                lambda: local_docs.read_local_file(
                    file_path, Path(self.s.docs_dir), self.s.max_text_bytes, rel_posix_path=rel_path
                )
            )
        except local_docs.LocalDocError as exc:
            raise MemdError(str(exc)) from None

        def _prepare(r_title: str, r_text: str):
            cleaned, red = guard.redact(chunker.clean(r_text))
            cleaned_title, title_red = guard.redact(chunker.clean(r_title).strip())
            return cleaned, cleaned_title[:500], red + title_red

        text, title, redactions = await anyio.to_thread.run_sync(_prepare, raw_title, raw_text)
        if len(text.encode()) > self.s.max_text_bytes:
            raise MemdError(f"refused: extracted text is over {self.s.max_text_bytes:,} bytes")
        if not text.strip():
            raise MemdError("refused: no readable text was found in the file")
        content_hash = hashlib.sha256(text.encode()).hexdigest()

        if existing and existing["content_hash"] == content_hash:
            was_archived = existing["status"] == "archived"
            async with self.pool.connection() as conn:
                await conn.execute(
                    "UPDATE documents SET fetched_at = now(), status='active', "
                    "tags = CASE WHEN %s::text[] IS NULL THEN tags ELSE %s::text[] END, "
                    "note = COALESCE(%s, note) WHERE id = %s",
                    (tags, tags, note, existing["id"]),
                )
            out: dict[str, Any] = {
                "status": "restored" if was_archived else "unchanged",
                "document_id": str(existing["id"]),
                "title": title,
                "url": local_uri,
                "chunks": existing["nchunks"],
            }
            if was_archived:
                out["hint"] = "Previously archived; restored to active."
            return out

        chunks = await anyio.to_thread.run_sync(chunker.chunk_markdown, text)
        if not chunks:
            raise MemdError("refused: the file produced no indexable text")
        if len(chunks) > self.s.max_chunks:
            raise MemdError(f"refused: the file splits into {len(chunks)} chunks (limit {self.s.max_chunks})")
        embs = await self._embed_passages([f"{c.heading_path}\n{c.text}" if c.heading_path else c.text for c in chunks])

        meta = (local_uri, title, content_type, content_hash, None, None, text, redactions, None)
        try:
            doc_id, status = await self._store_document(existing, meta, local_uri, scope, tags, note, None, chunks, embs)
        except psycopg.errors.UniqueViolation:
            async with self.pool.connection() as conn:
                other = await (
                    await conn.execute(
                        "SELECT id, title, (SELECT count(*) FROM chunks c WHERE c.document_id = d.id) AS nchunks "
                        "FROM documents d WHERE final_url = %s AND scope = %s",
                        (local_uri, scope),
                    )
                ).fetchone()
                if not other:
                    raise
            return {
                "status": "exists" if existing is None else "unchanged",
                "document_id": str(other["id"]),
                "title": other["title"],
                "url": local_uri,
                "chunks": other["nchunks"],
            }
        return {
            "status": status,
            "document_id": str(doc_id),
            "title": title,
            "url": local_uri,
            "content_type": content_type,
            "chunks": len(chunks),
            "redactions": redactions,
            "excerpt": ingest.wrap_untrusted(local_uri, title, chunks[0].heading_path, chunks[0].text[:400]),
        }

    async def doc_search(self, query: str, scope: str | None = None, k: int = 5) -> list[dict[str, Any]]:
        hits = await self._search(query, scope, ("doc",), _clamp_int(k, "k", 1, 25))
        return [self._hit_out(h, 0) for h in hits]

    async def doc_get(self, document_id: str, chunks: list[int] | None = None) -> dict[str, Any]:
        document_id = _check_uuid(document_id)
        if chunks is not None:
            if not isinstance(chunks, list) or not all(isinstance(c, int) and not isinstance(c, bool) for c in chunks):
                raise MemdError("chunks must be a list of integers")
        async with self.pool.connection() as conn:
            doc = await (
                await conn.execute(
                    "SELECT id, url, final_url, title, scope, content_type, fetched_at, status::text AS status, tags, note, redactions, "
                    "parent_id, (SELECT count(*) FROM documents s WHERE s.parent_id = d.id AND s.status = 'active') AS nsub "
                    "FROM documents d WHERE id = %s::uuid",
                    (document_id,),
                )
            ).fetchone()
            if not doc:
                raise MemdError(f"no document {document_id}")
            if chunks == []:
                rows = []
            else:
                q = "SELECT ord, heading_path, text FROM chunks WHERE document_id = %s"
                args: list[Any] = [doc["id"]]
                if chunks is not None:
                    q += " AND ord = ANY(%s::int[])"
                    args.append(chunks)
                rows = await (await conn.execute(q + " ORDER BY ord", args)).fetchall()
        return {
            "document_id": str(doc["id"]),
            "title": doc["title"],
            "url": doc["final_url"],
            "scope": doc["scope"],
            "status": doc["status"],
            "fetched_at": _iso(doc["fetched_at"]),
            "tags": doc["tags"],
            "note": doc["note"],
            "redactions": doc["redactions"],
            "parent_id": str(doc["parent_id"]) if doc["parent_id"] else None,
            "subpages": doc["nsub"],
            "chunks": [
                {"chunk": r["ord"], "section": r["heading_path"], "content": ingest.wrap_untrusted(doc["final_url"], doc["title"], r["heading_path"], r["text"])}
                for r in rows
            ],
        }

    async def doc_list(self, scope: str | None = None, tag: str | None = None, status: str = "active") -> list[dict[str, Any]]:
        if status not in DOC_STATUSES:
            raise MemdError(f"status must be one of {', '.join(DOC_STATUSES)}")
        conds, args = ["d.status = %s::doc_status"], [status]
        if scope:
            check_scope(scope)
            sf, sargs = scope_filter(scope, "d.scope")
            conds.append(sf)
            args += sargs
        if tag:
            conds.append("%s = ANY(d.tags)")
            args.append(tag)
        async with self.pool.connection() as conn:
            rows = await (
                await conn.execute(
                    "SELECT d.id, d.title, d.final_url, d.scope, d.fetched_at, d.tags, d.parent_id, "
                    "(SELECT count(*) FROM chunks c WHERE c.document_id = d.id) AS nchunks "
                    f"FROM documents d WHERE {' AND '.join(conds)} ORDER BY d.fetched_at DESC",
                    args,
                )
            ).fetchall()
        return [
            {"document_id": str(r["id"]), "title": r["title"], "url": r["final_url"], "scope": r["scope"],
             "fetched_at": _iso(r["fetched_at"]), "tags": r["tags"], "chunks": r["nchunks"],
             "parent_id": str(r["parent_id"]) if r["parent_id"] else None}
            for r in rows
        ]

    async def doc_forget(self, document_id: str, include_subpages: bool = True) -> dict[str, Any]:
        document_id = _check_uuid(document_id)
        async with self.pool.connection() as conn, conn.transaction():
            cur = await conn.execute(
                "UPDATE documents SET status='archived' WHERE id = %s::uuid AND status='active'", (document_id,)
            )
            if not cur.rowcount:
                raise MemdError(f"no active document {document_id}")
            subs = 0
            if include_subpages:
                cur = await conn.execute(
                    "UPDATE documents SET status='archived' WHERE parent_id = %s::uuid AND status='active'", (document_id,)
                )
                subs = cur.rowcount
        return {"status": "archived", "document_id": document_id, "subpages_archived": subs}

    async def stats(self) -> dict[str, Any]:
        async with self.pool.connection() as conn:
            row = await (
                await conn.execute(
                    "SELECT (SELECT count(*) FROM memories WHERE status='active') AS memories, "
                    "(SELECT count(*) FROM memories WHERE status='archived') AS archived, "
                    "(SELECT count(*) FROM documents WHERE status='active') AS documents, "
                    "(SELECT count(*) FROM chunks) AS chunks, "
                    "(SELECT max(version) FROM schema_migrations) AS schema"
                )
            ).fetchone()
            counts = await _inbox_counts(conn)
        return {**row, "inbox_pending": counts["pending"], "inbox_unreadable": counts["unreadable"]}

    async def backfill_memory_chunks(self, scope: str | None = None) -> dict[str, Any]:
        """Populate `memory_chunks` for pre-existing oversized active memories that have none yet."""
        if scope is not None:
            if not isinstance(scope, str):
                raise MemdError("scope must be a string")
            check_scope(scope)
        sf, sargs = scope_filter(scope, "m.scope")
        async with self.pool.connection() as conn:
            rows = await (
                await conn.execute(
                    "SELECT m.id, m.name, m.scope, m.description, m.body, m.updated_at, "
                    "(SELECT count(*) FROM memory_chunks mc WHERE mc.memory_id = m.id) AS nchunks "
                    f"FROM memories m WHERE m.status = 'active' AND {sf} ORDER BY m.scope, m.name",
                    sargs,
                )
            ).fetchall()
        chunked = 0
        chunks_created = 0
        skipped_already_chunked = 0
        skipped_concurrent = 0
        for row in rows:
            if dream.memory_token_count(row["description"], row["body"]) <= dream.OVERSIZED_TOKENS:
                continue
            if row["nchunks"]:
                skipped_already_chunked += 1
                continue
            emb, chunk_pairs = await self._prepare_memory_embeddings(row["description"], row["body"])
            if not chunk_pairs:
                continue
            async with self.pool.connection() as conn, conn.transaction():
                locked = await (
                    await conn.execute(
                        "SELECT id, updated_at FROM memories WHERE id = %s FOR NO KEY UPDATE", (row["id"],)
                    )
                ).fetchone()
                if not locked or locked["updated_at"] != row["updated_at"]:
                    skipped_concurrent += 1
                    continue
                await conn.execute("UPDATE memories SET embedding = %s WHERE id = %s", (emb, row["id"]))
                await self._replace_memory_chunks(conn, row["id"], chunk_pairs)
            chunked += 1
            chunks_created += len(chunk_pairs)
        return {
            "scope": scope or "all",
            "scanned": len(rows),
            "chunked": chunked,
            "chunks_created": chunks_created,
            "skipped_already_chunked": skipped_already_chunked,
            "skipped_concurrent": skipped_concurrent,
        }

    async def dream_report(
        self,
        scope: str | None = None,
        similarity_threshold: float = 0.82,
        max_pairs: int = 20,
        stale_days: int = 90,
        expiring_soon_days: int = 14,
    ) -> dict[str, Any]:
        """Read-only consolidation pre-scan: near-duplicate pairs, broken [[links]], expired/expiring, oversized, and stale memories."""
        if scope is not None:
            if not isinstance(scope, str):
                raise MemdError("scope must be a string")
            check_scope(scope)
        try:
            threshold = dream.validate_similarity_threshold(similarity_threshold)
        except ValueError as exc:
            raise MemdError(str(exc)) from None
        max_pairs = _clamp_int(max_pairs, "max_pairs", 1, 100)
        stale_days = _clamp_int(stale_days, "stale_days", 1, 3650)
        expiring_soon_days = _clamp_int(expiring_soon_days, "expiring_soon_days", 1, 365)

        sf, sargs = scope_filter(scope)
        sfm, sm_args = scope_filter(scope, "m.scope")
        sfa, sa_args = scope_filter(scope, "a.scope")
        sfb, sb_args = scope_filter(scope, "b.scope")
        max_dist = max(0.0, 1.0 - threshold)

        async with self.pool.connection() as conn, conn.transaction():
            await conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            await conn.execute("SET LOCAL statement_timeout = '10s'")
            active_rows = await (
                await conn.execute(
                    "SELECT m.name, m.scope, m.type::text AS type, m.description, m.body, m.expires_at, "
                    "(SELECT count(*) FROM memory_chunks mc WHERE mc.memory_id = m.id) AS nchunks "
                    f"FROM memories m WHERE m.status = 'active' AND {sfm} ORDER BY m.scope, m.name",
                    sm_args,
                )
            ).fetchall()
            # Use a LATERAL top-10 HNSW neighbor lookup per active memory (O(N log N)) and
            # deduplicate unordered pairs with a.id < b.id outside the LATERAL.
            pair_rows = await (
                await conn.execute(
                    "SELECT a.name AS a_name, a.scope AS a_scope, a.type::text AS a_type, a.description AS a_description, "
                    "b.name AS b_name, b.scope AS b_scope, b.type::text AS b_type, b.description AS b_description, "
                    "1 - b.dist AS sim "
                    "FROM memories a "
                    "CROSS JOIN LATERAL ("
                    "  SELECT b.id, b.name, b.scope, b.type, b.description, (b.embedding <=> a.embedding) AS dist "
                    f"  FROM memories b WHERE b.status = 'active' AND {sfb} AND b.id <> a.id "
                    "  ORDER BY b.embedding <=> a.embedding ASC LIMIT 10"
                    ") b "
                    f"WHERE a.status = 'active' AND {sfa} AND a.id < b.id AND b.dist <= %s "
                    "ORDER BY b.dist ASC, a.scope, a.name, b.scope, b.name LIMIT %s",
                    [*sb_args, *sa_args, max_dist, max_pairs],
                )
            ).fetchall()
            stale_rows = await (
                await conn.execute(
                    "SELECT name, scope, type::text AS type, description, updated_at, last_accessed_at, access_count "
                    f"FROM memories WHERE status = 'active' AND {sf} "
                    "AND updated_at < now() - make_interval(days => %s) "
                    "AND (last_accessed_at IS NULL OR last_accessed_at < now() - make_interval(days => %s)) "
                    "ORDER BY updated_at ASC, scope, name LIMIT %s",
                    [*sargs, stale_days, stale_days, max_pairs],
                )
            ).fetchall()

        active_keys = {(r["scope"], r["name"]) for r in active_rows}
        broken_links, broken_total = dream.find_broken_links(active_rows, active_keys, limit=max_pairs)
        oversized_memories, oversized_total = dream.find_oversized_memories(active_rows, limit=max_pairs)
        expired_memories, expired_total, expiring_memories, expiring_total = dream.find_expiring_memories(
            active_rows, expiring_soon_days=expiring_soon_days, limit=max_pairs
        )
        return {
            "scope": scope or "all",
            "active_memories": len(active_rows),
            "similarity_threshold": threshold,
            "stale_days": stale_days,
            "expiring_soon_days": expiring_soon_days,
            "oversized_token_limit": dream.OVERSIZED_TOKENS,
            "duplicate_pairs": [
                {
                    "a": {
                        "name": r["a_name"],
                        "scope": r["a_scope"],
                        "type": r["a_type"],
                        "description": r["a_description"],
                    },
                    "b": {
                        "name": r["b_name"],
                        "scope": r["b_scope"],
                        "type": r["b_type"],
                        "description": r["b_description"],
                    },
                    "similarity": round(float(r["sim"]), 3),
                }
                for r in pair_rows
            ],
            "broken_links": broken_links,
            "broken_link_count": broken_total,
            "oversized_memories": oversized_memories,
            "oversized_memory_count": oversized_total,
            "expired_memories": expired_memories,
            "expired_memory_count": expired_total,
            "expiring_memories": expiring_memories,
            "expiring_memory_count": expiring_total,
            "stale_memories": [
                {
                    "name": r["name"],
                    "scope": r["scope"],
                    "type": r["type"],
                    "description": r["description"],
                    "updated_at": _iso(r["updated_at"]),
                    "last_accessed_at": _iso(r["last_accessed_at"]),
                    "access_count": r["access_count"],
                }
                for r in stale_rows
            ],
        }
