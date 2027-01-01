"""Internal storage seam for memd (memories, hooks/inbox, documents, multi-user) and its Postgres adapter."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
import json
from datetime import datetime
from typing import Any, Protocol

import psycopg

from . import chunker, documents, dream, hooks_inbox, temporal
from .errors import MemdError
from .hooks_inbox import inbox_counts
from .policy import (
    INSTANCE_ROLES,
    TEAM_ROLES,
    TOKEN_PREFIX,
    check_display_text,
    check_entity_slug,
    check_expires_at,
    check_role,
    generate_token,
    hash_token,
    is_uuid,
    resolve_link_scopes,
    scope_visible,
    visible_history,
)
from .search import (
    CANDIDATES,
    SIM_WEIGHT,
    Hit,
    boost_detail,
    build_explain,
    rrf,
    scope_allow_sql,
    scope_filter,
    tsquery_from,
)
from .validation import (
    check_scope,
    check_uuid,
    not_expired_sql,
    slugify,
    tag_filter,
)
from .validation import hash_parts as _hash
from .validation import iso as _iso


_LINK_LOCK = 0x6D656D6C  # "meml": advisory lock key for transactions that write links


def _user_where(slug_or_id: str) -> tuple[str, str]:
    """Resolve a user identifier to ``(sql_predicate, validated_value)``."""
    if not isinstance(slug_or_id, str) or not slug_or_id:
        raise MemdError("user identifier must be a non-empty string")
    if is_uuid(slug_or_id):
        return "id = %s::uuid", slug_or_id
    return "slug = %s", check_entity_slug("user", slug_or_id)


MEMORY_COLS = (
    "id, name, scope, type::text AS type, description, body, status::text AS status, source, tags, "
    "expires_at, supersedes, created_by::text AS created_by, updated_by::text AS updated_by, "
    "created_at, updated_at, access_count, last_accessed_at"
)
MEMORY_COLS_M = (
    "m.id, m.name, m.scope, m.type::text AS type, m.description, m.body, m.status::text AS status, "
    "m.source, m.tags, m.expires_at, m.supersedes, m.created_by::text AS created_by, m.updated_by::text AS updated_by, "
    "m.created_at, m.updated_at, m.access_count, m.last_accessed_at"
)


class MemoryStore(Protocol):
    """Atomic domain-level persistence seam for memories, links, and history."""

    async def find_memory(
        self,
        name: str,
        scope: str | None,
        *,
        scope_param: str = "scope",
        allowed_scopes: frozenset[str] | None = None,
        owner_user_slug: str | None = None,
    ) -> dict[str, Any]: ...

    async def save_memory(
        self,
        *,
        name: str,
        type: str,
        description: str,
        body: str,
        scope: str,
        source: str,
        tags: list[str],
        expires_at: datetime | None,
        supersedes: str | None,
        embedding: Any,
        chunk_pairs: list[tuple[chunker.Chunk, Any]],
        created_at: datetime | None,
        force: bool,
        dedup_threshold: float,
        created_by: str | None = None,
        link_scopes: tuple[str, ...] | None = None,
        status: str = "active",
    ) -> dict[str, Any]: ...

    async def get_memory(
        self,
        name: str,
        scope: str | None,
        *,
        count_access: bool = True,
        allowed_scopes: frozenset[str] | None = None,
        owner_user_slug: str | None = None,
    ) -> dict[str, Any]: ...

    async def get_memory_as_of(
        self,
        name: str,
        scope: str | None,
        as_of: datetime,
        *,
        allowed_scopes: frozenset[str] | None = None,
        owner_user_slug: str | None = None,
    ) -> dict[str, Any]: ...

    async def get_neighbors(
        self,
        name: str,
        scope: str | None,
        *,
        depth: int = 1,
        relations: list[str] | None = None,
        direction: str = "both",
        limit: int = 50,
        allowed_scopes: frozenset[str] | None = None,
        owner_user_slug: str | None = None,
    ) -> dict[str, Any]: ...

    async def list_memories_as_of(
        self,
        *,
        as_of: datetime,
        qvec: Any,
        scope: str | None,
        type: str | None,
        tags: list[str] | None,
        tag_mode: str,
        include_expired: bool,
        since_dt: datetime | None,
        until_dt: datetime | None,
        allowed_scopes: frozenset[str] | None = None,
        owner_user_slug: str | None = None,
    ) -> list[dict[str, Any]]:
        """Memories as they were at ``as_of``. Rows whose text is unchanged carry ``sim``
        (cosine similarity to ``qvec``); the caller embeds and scores the rest."""
        ...

    async def update_memory(
        self,
        *,
        name: str,
        scope: str,
        expected_updated_at: datetime,
        description: str,
        body: str,
        type: str | None,
        status: str | None,
        tags: list[str] | None,
        expires_at: datetime | None,
        clear_expiry: bool,
        supersedes: str | None,
        clear_supersedes: bool,
        embedding: Any,
        chunk_pairs: list[tuple[chunker.Chunk, Any]],
        reason: str,
        updated_by: str | None = None,
        link_scopes: tuple[str, ...] | None = None,
    ) -> dict[str, Any] | None: ...

    async def forget_memory(
        self,
        name: str,
        reason: str,
        scope: str | None,
        *,
        updated_by: str | None = None,
    ) -> dict[str, Any]: ...

    async def move_memory(
        self,
        *,
        source_name: str,
        reason: str,
        from_scope: str | None,
        to_scope: str | None,
        target_name: str | None,
        updated_by: str | None = None,
        link_scopes: tuple[str, ...] | None = None,
        allowed_scopes: frozenset[str] | None = None,
        owner_user_slug: str | None = None,
    ) -> dict[str, Any]: ...

    async def list_memories(
        self,
        *,
        scope: str | None,
        type: str | None,
        status: str,
        exact_scope: bool,
        tags: list[str] | None,
        tag_mode: str,
        include_expired: bool,
        since_dt: datetime | None,
        until_dt: datetime | None,
        allowed_scopes: frozenset[str] | None = None,
        owner_user_slug: str | None = None,
    ) -> list[dict[str, Any]]: ...

    async def get_history(
        self,
        name: str,
        scope: str | None,
        *,
        allowed_scopes: frozenset[str] | None = None,
        owner_user_slug: str | None = None,
    ) -> tuple[dict[str, Any], list[dict[str, Any]]]: ...

    async def get_restore_snapshot(
        self,
        name: str,
        version: int,
        scope: str | None,
        *,
        allowed_scopes: frozenset[str] | None = None,
        owner_user_slug: str | None = None,
    ) -> dict[str, Any]: ...

    async def get_stats(
        self,
        *,
        allowed_scopes: frozenset[str] | None = None,
        owner_user_slug: str | None = None,
        user_id: str | None = None,
    ) -> dict[str, Any]: ...

    async def list_active_for_backfill(
        self,
        scope: str | None,
        *,
        allowed_scopes: frozenset[str] | None = None,
        owner_user_slug: str | None = None,
    ) -> list[dict[str, Any]]: ...

    async def apply_memory_chunks(
        self,
        memory_id: Any,
        expected_updated_at: datetime,
        embedding: Any,
        chunk_pairs: list[tuple[chunker.Chunk, Any]],
    ) -> bool: ...

    async def fetch_dream_snapshot(
        self,
        *,
        scope: str | None,
        max_dist: float,
        max_pairs: int,
        stale_days: int,
        allowed_scopes: frozenset[str] | None = None,
        owner_user_slug: str | None = None,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]: ...

    async def hybrid_search(
        self,
        *,
        query: str,
        scope: str | None,
        kinds: tuple[str, ...],
        k: int,
        type: str | None,
        min_sim: dict[str, float] | None,
        exclude: set[str] | None,
        qvec: Any,
        count_access: bool,
        tags: list[str] | None,
        tag_mode: str,
        include_expired: bool,
        since_dt: datetime | None,
        until_dt: datetime | None,
        conn: Any = None,
        allowed_scopes: frozenset[str] | None = None,
        owner_user_slug: str | None = None,
        candidate_limit: int | None = None,
    ) -> list[Hit]: ...

    async def record_access(self, mem_ids: list[str], conn: Any = None) -> None: ...

    # ── hooks & inbox ──────────────────────────────────────────────────────


class HooksInboxStore(Protocol):
    """Persistence seam for lifecycle hooks and transcript inbox workflows."""

    async def hook_session_start(
        self,
        memo_cache: dict[tuple[str, tuple[str, ...]], tuple[float, str]],
        project_key: str | None,
        *,
        session_id: str | None = None,
        repo_ids: list[str] | None = None,
        source: str | None = None,
        scope_unknown: bool = False,
        user_id: str | None = None,
        allowed_scopes: frozenset[str] | None = None,
        owner_user_slug: str | None = None,
        read_only: bool = False,
    ) -> str: ...

    async def hook_prompt(
        self,
        memo_cache: dict[tuple[str, tuple[str, ...]], tuple[float, str]],
        embed_query: Any,
        search_fn: Any,
        settings: Any,
        prompt: str,
        project_key: str | None,
        session_id: str | None,
        *,
        repo_ids: list[str] | None = None,
        scope_unknown: bool = False,
        user_id: str | None = None,
        allowed_scopes: frozenset[str] | None = None,
        read_only: bool = False,
    ) -> str: ...

    async def inbox_add(
        self,
        memo_cache: dict[tuple[str, tuple[str, ...]], tuple[float, str]],
        session_id: str,
        transcript_path: str,
        *,
        project_key: str | None = None,
        repo_ids: list[str] | None = None,
        scope_unknown: bool = False,
        user_id: str | None = None,
    ) -> dict[str, Any]: ...

    async def inbox_review(
        self,
        settings: Any,
        *,
        limit: int = 2,
        max_chars: int = 30_000,
        min_chars: int = 1_500,
        retry_unreadable: bool = False,
        dismiss_unreadable: bool = False,
        user_id: str | None = None,
    ) -> dict[str, Any]: ...

    async def inbox_done(self, session_ids: list[str], *, user_id: str | None = None) -> dict[str, Any]: ...


class DocumentStore(Protocol):
    """Persistence seam for document ingestion and CRUD operations."""

    async def lookup_existing_document(self, uri: str, scope: str) -> dict[str, Any] | None: ...

    async def lookup_document_by_final_url(self, final_url: str, scope: str) -> dict[str, Any] | None: ...

    async def mark_document_unchanged(
        self,
        existing: dict[str, Any],
        *,
        title: str,
        final_url: str,
        tags: list[str] | None,
        note: str | None,
        etag: str | None = None,
        last_modified: str | None = None,
        links: list[str] | None = None,
        update_http_meta: bool = False,
        updated_by: str | None = None,
    ) -> dict[str, Any]: ...

    async def store_document(
        self,
        existing: dict[str, Any] | None,
        meta: tuple[Any, ...],
        url: str,
        scope: str,
        tags: list[str] | None,
        note: str | None,
        parent_id: str | None,
        chunks: list[chunker.Chunk],
        embs: list[Any],
        *,
        updated_by: str | None = None,
    ) -> tuple[Any, str]: ...

    async def handle_document_unique_violation(
        self,
        existing: dict[str, Any] | None,
        final_url: str,
        title: str,
        scope: str,
        url: str,
    ) -> dict[str, Any] | None: ...

    async def get_document(
        self, document_id: str, chunks: list[int] | None = None
    ) -> tuple[dict[str, Any], list[dict[str, Any]]]: ...

    async def list_documents(
        self,
        *,
        scope: str | None = None,
        tag: str | None = None,
        status: str = "active",
        allowed_scopes: frozenset[str] | None = None,
        owner_user_slug: str | None = None,
    ) -> list[dict[str, Any]]: ...

    async def forget_document(
        self,
        document_id: str,
        *,
        include_subpages: bool = True,
        expected_scope: str | None = None,
        updated_by: str | None = None,
    ) -> dict[str, Any]: ...


class MemdStore(MemoryStore, HooksInboxStore, DocumentStore, Protocol):
    """Combined persistence seam covering memories, hooks/inbox, documents, and multi-user entities."""

    # ── users, teams, tokens & project ownership ───────────────────────────

    async def create_user(
        self, *, slug: str, display_name: str = "", role: str = "member"
    ) -> dict[str, Any]: ...

    async def list_users(self, *, include_inactive: bool = True) -> list[dict[str, Any]]: ...

    async def get_user(self, slug_or_id: str) -> dict[str, Any]: ...

    async def deactivate_user(self, slug_or_id: str) -> dict[str, Any]: ...

    async def create_team(self, *, slug: str, display_name: str = "") -> dict[str, Any]: ...

    async def list_teams(self) -> list[dict[str, Any]]: ...

    async def add_team_member(
        self, *, team_slug: str, user_slug: str, role: str = "viewer"
    ) -> dict[str, Any]: ...

    async def remove_team_member(self, *, team_slug: str, user_slug: str) -> bool: ...

    async def issue_token(
        self,
        *,
        user_slug: str,
        label: str = "",
        read_only: bool = False,
        expires_at: datetime | None = None,
    ) -> tuple[str, dict[str, Any]]:
        """Issue a new hashed token; raw token is returned once and never persisted."""
        ...

    async def lookup_token(self, raw_token: str) -> dict[str, Any] | None:
        """Resolve an active, unrevoked, unexpired token, bumping ``last_used_at`` and loading grants."""
        ...

    async def list_tokens(
        self, *, user_slug: str | None = None, include_revoked: bool = False
    ) -> list[dict[str, Any]]:
        """List token metadata (never hashes/raw tokens). ``user_slug=None`` is admin-only."""
        ...

    async def revoke_token(self, token_id: str, *, user_slug: str | None = None) -> bool:
        """Revoke a live token; returns ``False`` if absent, revoked, or wrong owner. ``user_slug=None`` is admin-only."""
        ...

    async def assign_project_owner(
        self,
        *,
        project_key: str,
        owner_user_slug: str | None = None,
        team_slug: str | None = None,
    ) -> dict[str, Any]:
        """Assign ``project_key`` to a user or team (rejects both); clears ownership when both are ``None``."""
        ...


def _scope_where(
    scope: str | None,
    col: str,
    allowed_scopes: frozenset[str] | None,
    owner_user_slug: str | None,
) -> tuple[str, list[Any]]:
    """Intersect an optional requested scope with caller RBAC visibility.

    For a ``project:<key>`` query where ``allowed_scopes`` includes owning
    ``team:<slug>`` scope(s) (as supplied by ``Memd._effective_link_scopes``),
    preserve those team scopes while still excluding other projects and users.
    """
    parts: list[str] = []
    args: list[Any] = []
    if scope is not None:
        team_in_allowed = (
            sorted(s for s in allowed_scopes if s.startswith("team:"))
            if (allowed_scopes is not None and scope.startswith("project:"))
            else []
        )
        if team_in_allowed:
            parts.append(f"{col} = ANY(%s::text[])")
            args.append(["global", scope, *team_in_allowed])
        else:
            p, pa = scope_filter(scope, col)
            parts.append(p)
            args += pa
    if allowed_scopes is not None or scope is None:
        p, pa = scope_allow_sql(allowed_scopes, col, owner_user_slug=owner_user_slug)
        parts.append(p)
        args += pa
    return " AND ".join(parts), args


class PostgresStore:
    """Postgres/pgvector adapter implementing MemdStore."""

    def __init__(self, pool: Any):
        self.pool = pool
        self._link_writer = asyncio.Lock()

    async def _find(
        self,
        conn: Any,
        name: str,
        scope: str | None,
        *,
        lock: bool = False,
        scope_param: str = "scope",
        allowed_scopes: frozenset[str] | None = None,
        owner_user_slug: str | None = None,
    ) -> dict[str, Any]:
        name = slugify(name)
        lock_sql = " FOR NO KEY UPDATE" if lock else ""
        if scope:
            check_scope(scope)
            cur = await conn.execute(
                f"SELECT {MEMORY_COLS} FROM memories WHERE name = %s AND scope = %s{lock_sql}", (name, scope)
            )
            row = await cur.fetchone()
            if not row:
                raise MemdError(f"no memory named '{name}' in scope {scope}")
            return row
        allow_sql, allow_args = scope_allow_sql(allowed_scopes, "scope", owner_user_slug=owner_user_slug)
        rows = await (
            await conn.execute(
                f"SELECT {MEMORY_COLS} FROM memories WHERE name = %s AND {allow_sql} ORDER BY scope{lock_sql}",
                [name, *allow_args],
            )
        ).fetchall()
        if not rows:
            raise MemdError(f"no memory named '{name}'")
        if len(rows) > 1:
            scopes = ", ".join(r["scope"] for r in rows)
            raise MemdError(f"'{name}' exists in several scopes ({scopes}); pass {scope_param}")
        return rows[0]

    async def _replace_chunks(
        self, conn: Any, memory_id: Any, chunk_pairs: list[tuple[chunker.Chunk, Any]], *, clear: bool = True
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

    async def _relink(
        self,
        conn: Any,
        mem_id: Any,
        scope: str,
        body: str,
        *,
        link_scopes: tuple[str, ...] | None = None,
    ) -> None:
        await conn.execute("DELETE FROM links WHERE src_id = %s", (mem_id,))
        target_map = dream.parse_links(body)
        if not target_map:
            return
        targets = sorted(target_map)
        allowed = list(link_scopes) if link_scopes is not None else [scope, "global"]
        rows = await (
            await conn.execute(
                "SELECT DISTINCT ON (name) id, name FROM memories "
                "WHERE name = ANY(%s::text[]) AND scope = ANY(%s::text[]) "
                "ORDER BY name, array_position(%s::text[], scope)",
                (targets, allowed, allowed),
            )
        ).fetchall()
        edges = [(mem_id, r["id"], target_map[r["name"]]) for r in rows if r["id"] != mem_id]
        if edges:
            async with conn.cursor() as cur:
                await cur.executemany(
                    "INSERT INTO links (src_id, dst_id, relation) VALUES (%s, %s, %s) "
                    "ON CONFLICT (src_id, dst_id) DO UPDATE SET relation = EXCLUDED.relation",
                    edges,
                )

    @asynccontextmanager
    async def _link_transaction(self) -> AsyncIterator[Any]:
        """A transaction that may write links; these run one at a time.

        They touch the rows of other memories, so two at once could deadlock, or miss each
        other's uncommitted memory and lose a link. Writers queue on the asyncio lock first, so
        that waiting ones don't use up the pool; the advisory lock covers other processes.
        Embedding happens earlier, which keeps this short.
        """
        async with self._link_writer, self.pool.connection() as conn, conn.transaction():
            await conn.execute("SELECT pg_advisory_xact_lock(%s)", (_LINK_LOCK,))
            yield conn

    async def _link_mentions(self, conn: Any, mem_id: Any, scope: str, name: str) -> None:
        """Link memories that already mention ``[[name]]`` now that ``mem_id`` has that name.

        Each source gets the closest visible match, as if it were saved again. Its other links,
        including ones kept from an earlier rename, stay as they are.
        """
        # Names are slugs, so this pattern matches every spelling link_slug() accepts.
        pattern = r"\[\[[^]]*" + "[^a-z0-9]+".join(name.split("-"))
        rows = await (
            await conn.execute(
                "SELECT m.id, m.scope, m.body, tm.slug AS team_slug FROM memories m "
                "LEFT JOIN project_owners po ON m.scope = 'project:' || po.key "
                "LEFT JOIN teams tm ON tm.id = po.team_id "
                "WHERE m.id <> %s AND m.body ~* %s "
                "AND (%s = 'global' OR m.scope = %s OR 'team:' || tm.slug = %s)",
                (mem_id, pattern, scope, scope, scope),
            )
        ).fetchall()
        same_name = {
            r["scope"]: r["id"]
            for r in await (await conn.execute("SELECT id, scope FROM memories WHERE name = %s", (name,))).fetchall()
        }
        sources: list[Any] = []
        edges: list[tuple[Any, Any, str]] = []
        for src in rows:
            relation = dream.parse_links(src["body"]).get(name)
            if relation is None:
                continue
            owner = {src["scope"].removeprefix("project:"): src["team_slug"]} if src["team_slug"] else {}
            closest = next(same_name[s] for s in resolve_link_scopes(src["scope"], owner) if s in same_name)
            sources.append(src["id"])
            if closest != src["id"]:
                edges.append((src["id"], closest, relation))
        if not sources:
            return
        await conn.execute(
            "DELETE FROM links l USING memories d WHERE l.src_id = ANY(%s::uuid[]) AND d.id = l.dst_id AND d.name = %s",
            (sources, name),
        )
        if edges:
            src_ids, dst_ids, relations = (list(col) for col in zip(*edges, strict=True))
            await conn.execute(
                "INSERT INTO links (src_id, dst_id, relation) "
                "SELECT * FROM unnest(%s::uuid[], %s::uuid[], %s::text[])",
                (src_ids, dst_ids, relations),
            )

    async def _resolve_supersedes(
        self,
        conn: Any,
        ref: str,
        scope: str,
        self_id: Any | None = None,
        *,
        link_scopes: tuple[str, ...] | None = None,
    ) -> Any:
        if not isinstance(ref, str) or not ref.strip():
            raise MemdError("supersedes must be a memory name or 'scope/name'")
        raw = ref.strip()
        allowed = list(link_scopes) if link_scopes is not None else [scope, "global"]
        if "/" in raw:
            ref_scope, ref_name = raw.split("/", 1)
            check_scope(ref_scope)
            if link_scopes is not None and ref_scope not in link_scopes:
                raise MemdError(f"forbidden: supersedes target scope {ref_scope!r} is outside scope visibility")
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
                    "SELECT id FROM memories WHERE name = %s AND scope = ANY(%s::text[]) "
                    "ORDER BY array_position(%s::text[], scope) LIMIT 1",
                    (target_slug, allowed, allowed),
                )
            ).fetchone()
            if not row:
                raise MemdError(f"supersedes target '{target_slug}' not found in visible scopes ({', '.join(allowed)})")
        if self_id is not None and str(row["id"]) == str(self_id):
            raise MemdError("a memory cannot supersede itself")
        return row["id"]

    async def _snapshot(
        self, conn: Any, row: dict[str, Any], reason: str, *, changed_by: str | None = None
    ) -> None:
        snap = {k: row[k] for k in ("name", "scope", "type", "description", "body", "status", "source")}
        snap["tags"] = list(row.get("tags") or [])
        snap["expires_at"] = _iso(row.get("expires_at"))
        snap["supersedes"] = str(row["supersedes"]) if row.get("supersedes") else None
        snap["updated_at"] = _iso(row["updated_at"])
        snap["updated_by"] = str(row["updated_by"]) if row.get("updated_by") else None
        snap["changed_by"] = changed_by
        await conn.execute(
            "INSERT INTO memory_history (memory_id, snapshot, reason) VALUES (%s, %s, %s)",
            (row["id"], json.dumps(snap), reason),
        )

    async def find_memory(
        self,
        name: str,
        scope: str | None,
        *,
        scope_param: str = "scope",
        allowed_scopes: frozenset[str] | None = None,
        owner_user_slug: str | None = None,
    ) -> dict[str, Any]:
        async with self.pool.connection() as conn:
            return await self._find(
                conn,
                name,
                scope,
                scope_param=scope_param,
                allowed_scopes=allowed_scopes,
                owner_user_slug=owner_user_slug,
            )

    async def save_memory(
        self,
        *,
        name: str,
        type: str,
        description: str,
        body: str,
        scope: str,
        source: str,
        tags: list[str],
        expires_at: datetime | None,
        supersedes: str | None,
        embedding: Any,
        chunk_pairs: list[tuple[chunker.Chunk, Any]],
        created_at: datetime | None,
        force: bool,
        dedup_threshold: float,
        created_by: str | None = None,
        link_scopes: tuple[str, ...] | None = None,
        status: str = "active",
    ) -> dict[str, Any]:
        async with self._link_transaction() as conn:
            existing = await (
                await conn.execute(
                    "SELECT status::text AS status FROM memories WHERE name=%s AND scope=%s", (name, scope)
                )
            ).fetchone()
            if existing:
                hint = (
                    "use memd_update"
                    if existing["status"] != "archived"
                    else "it is archived; use memd_update to revive it"
                )
                raise MemdError(f"a memory named '{name}' already exists in {scope}; {hint}")
            if not force:
                if link_scopes is not None:
                    sf, args = scope_allow_sql(frozenset(link_scopes), "scope")
                else:
                    sf, args = scope_filter(scope)
                dup = await (
                    await conn.execute(
                        f"SELECT name, scope, description, 1 - (embedding <=> %s) AS sim FROM memories "
                        f"WHERE status = 'active' AND {not_expired_sql()} AND {sf} ORDER BY embedding <=> %s LIMIT 1",
                        [embedding, *args, embedding],
                    )
                ).fetchone()
                if dup and dup["sim"] >= dedup_threshold:
                    return {"duplicate": dup}
            sup_id = (
                await self._resolve_supersedes(conn, supersedes, scope, link_scopes=link_scopes)
                if supersedes is not None
                else None
            )
            try:
                row = await (
                    await conn.execute(
                        f"INSERT INTO memories (name, scope, type, description, body, source, tags, expires_at, supersedes, status, "
                        f"created_by, updated_by, content_hash, embedding, created_at, updated_at) "
                        f"VALUES (%s, %s, %s, %s, %s, %s, %s::text[], %s, %s, %s::memory_status, %s::uuid, %s::uuid, %s, %s, "
                        f"COALESCE(%s::timestamptz, now()), COALESCE(%s::timestamptz, now())) "
                        f"RETURNING {MEMORY_COLS}",
                        (
                            name, scope, type, description, body, source, tags, expires_at, sup_id, status,
                            created_by, created_by, _hash(description, body), embedding, created_at, created_at,
                        ),
                    )
                ).fetchone()
            except psycopg.errors.UniqueViolation:
                raise MemdError(f"a memory named '{name}' already exists in {scope}; use memd_update") from None
            await self._replace_chunks(conn, row["id"], chunk_pairs, clear=False)
            await self._relink(conn, row["id"], scope, body, link_scopes=link_scopes)
            await self._link_mentions(conn, row["id"], scope, name)
        return {"memory": row}

    async def get_memory(
        self,
        name: str,
        scope: str | None,
        *,
        count_access: bool = True,
        allowed_scopes: frozenset[str] | None = None,
        owner_user_slug: str | None = None,
    ) -> dict[str, Any]:
        async with self.pool.connection() as conn:
            row = await self._find(
                conn,
                name,
                scope,
                allowed_scopes=allowed_scopes,
                owner_user_slug=owner_user_slug,
            )
            if count_access:
                await conn.execute(
                    "UPDATE memories SET access_count = access_count + 1, last_accessed_at = now() WHERE id = %s",
                    (row["id"],),
                )
            allow_sql, allow_args = scope_allow_sql(
                allowed_scopes, "m.scope", owner_user_slug=owner_user_slug
            )
            out_links = await (
                await conn.execute(
                    f"SELECT m.name, m.scope, l.relation FROM links l JOIN memories m ON m.id = l.dst_id "
                    f"WHERE l.src_id = %s AND {allow_sql} ORDER BY m.scope, m.name",
                    [row["id"], *allow_args],
                )
            ).fetchall()
            in_links = await (
                await conn.execute(
                    f"SELECT m.name, m.scope, l.relation FROM links l JOIN memories m ON m.id = l.src_id "
                    f"WHERE l.dst_id = %s AND {allow_sql} ORDER BY m.scope, m.name",
                    [row["id"], *allow_args],
                )
            ).fetchall()
            sup_row = None
            if row.get("supersedes"):
                sup_allow, sup_args = scope_allow_sql(
                    allowed_scopes, "scope", owner_user_slug=owner_user_slug
                )
                sup_row = await (
                    await conn.execute(
                        f"SELECT name, scope FROM memories WHERE id = %s AND {sup_allow}",
                        [row["supersedes"], *sup_args],
                    )
                ).fetchone()
            sup_by_allow, sup_by_args = scope_allow_sql(
                allowed_scopes, "scope", owner_user_slug=owner_user_slug
            )
            sup_by = await (
                await conn.execute(
                    f"SELECT name, scope FROM memories WHERE supersedes = %s AND {sup_by_allow} ORDER BY scope, name",
                    [row["id"], *sup_by_args],
                )
            ).fetchall()
        root_ref = f"{row['scope']}/{row['name']}"
        out_items = [(f"{r['scope']}/{r['name']}", r.get("relation") or "related") for r in out_links]
        in_items = [(f"{r['scope']}/{r['name']}", r.get("relation") or "related") for r in in_links]
        return {
            "memory": row,
            "links_to": [ref for ref, _ in out_items],
            "linked_from": [ref for ref, _ in in_items],
            "link_edges": dream.build_link_edges(root_ref, out_items, in_items),
            "supersedes": f"{sup_row['scope']}/{sup_row['name']}" if sup_row else None,
            "superseded_by": [f"{r['scope']}/{r['name']}" for r in sup_by],
        }

    async def _fetch_hop_edges(
        self,
        conn: Any,
        frontier_ids: list[Any],
        *,
        allow_out: bool,
        allow_in: bool,
        relations: list[str] | None,
        allow_sql: str,
        allow_args: list[Any],
        exclude_ids: list[Any],
        row_cap: int,
    ) -> list[dict[str, Any]]:
        rel_sql = " AND l.relation = ANY(%s::text[])" if relations else ""
        rel_args = [relations] if relations else []
        branches: list[str] = []
        args: list[Any] = []
        if allow_out:
            branches.append(
                "SELECT m.id, m.name, m.scope, m.type::text AS type, m.description, m.status::text AS status, "
                "       src.scope AS src_scope, src.name AS src_name, "
                "       m.scope AS dst_scope, m.name AS dst_name, l.relation "
                "FROM links l "
                "JOIN memories src ON src.id = l.src_id "
                "JOIN memories m ON m.id = l.dst_id "
                f"WHERE l.src_id = ANY(%s::uuid[]) AND NOT (m.id = ANY(%s::uuid[])) AND {allow_sql}{rel_sql}"
            )
            args.extend([frontier_ids, exclude_ids, *allow_args, *rel_args])
        if allow_in:
            branches.append(
                "SELECT m.id, m.name, m.scope, m.type::text AS type, m.description, m.status::text AS status, "
                "       m.scope AS src_scope, m.name AS src_name, "
                "       dst.scope AS dst_scope, dst.name AS dst_name, l.relation "
                "FROM links l "
                "JOIN memories dst ON dst.id = l.dst_id "
                "JOIN memories m ON m.id = l.src_id "
                f"WHERE l.dst_id = ANY(%s::uuid[]) AND NOT (m.id = ANY(%s::uuid[])) AND {allow_sql}{rel_sql}"
            )
            args.extend([frontier_ids, exclude_ids, *allow_args, *rel_args])
        if not branches:
            return []
        sql = f"SELECT * FROM ({' UNION ALL '.join(branches)}) e ORDER BY e.scope ASC, e.name ASC, e.relation ASC LIMIT %s"
        args.append(row_cap)
        return await (await conn.execute(sql, args)).fetchall()

    async def get_neighbors(
        self,
        name: str,
        scope: str | None,
        *,
        depth: int = 1,
        relations: list[str] | None = None,
        direction: str = "both",
        limit: int = 50,
        allowed_scopes: frozenset[str] | None = None,
        owner_user_slug: str | None = None,
    ) -> dict[str, Any]:
        # Bounded set-based hop queries (no OR join across src_id/dst_id, no unbounded path explosion).
        row_cap = max(limit * 4, 200)
        allow_out = direction in ("out", "both")
        allow_in = direction in ("in", "both")
        allow_sql, allow_args = scope_allow_sql(
            allowed_scopes, "m.scope", owner_user_slug=owner_user_slug
        )
        node_edges: list[tuple[int, dict[str, Any], str, str, str]] = []
        async with self.pool.connection() as conn:
            root = await self._find(
                conn,
                name,
                scope,
                allowed_scopes=allowed_scopes,
                owner_user_slug=owner_user_slug,
            )
            hop1 = await self._fetch_hop_edges(
                conn,
                [root["id"]],
                allow_out=allow_out,
                allow_in=allow_in,
                relations=relations,
                allow_sql=allow_sql,
                allow_args=allow_args,
                exclude_ids=[root["id"]],
                row_cap=row_cap,
            )
            hop1_ids: list[Any] = []
            seen_hop1: set[str] = set()
            for r in hop1:
                node_edges.append(
                    (1, r, f"{r['src_scope']}/{r['src_name']}", f"{r['dst_scope']}/{r['dst_name']}", r["relation"])
                )
                rid = str(r["id"])
                if rid not in seen_hop1:
                    seen_hop1.add(rid)
                    hop1_ids.append(r["id"])
            if depth >= 2 and hop1_ids:
                hop2 = await self._fetch_hop_edges(
                    conn,
                    hop1_ids[:limit],
                    allow_out=allow_out,
                    allow_in=allow_in,
                    relations=relations,
                    allow_sql=allow_sql,
                    allow_args=allow_args,
                    exclude_ids=[root["id"]],
                    row_cap=row_cap,
                )
                for r in hop2:
                    node_edges.append(
                        (2, r, f"{r['src_scope']}/{r['src_name']}", f"{r['dst_scope']}/{r['dst_name']}", r["relation"])
                    )
        return dream.assemble_neighbors(
            root, node_edges, depth=depth, direction=direction, relations=relations, limit=limit
        )

    async def _fetch_as_of_rows(
        self,
        conn: Any,
        as_of: datetime,
        *,
        allowed_scopes: frozenset[str] | None = None,
        owner_user_slug: str | None = None,
        extra: str = "",
        extra_args: tuple[Any, ...] = (),
    ) -> list[dict[str, Any]]:
        """Rows as they were at ``as_of``; ``extra`` narrows on ``m`` (now) and ``h`` (then, if changed since)."""
        allow_sql, allow_args = scope_allow_sql(
            allowed_scopes, "m.scope", owner_user_slug=owner_user_slug
        )
        sql = (
            f"SELECT {MEMORY_COLS_M}, "
            "h.id AS h_id, h.changed_at AS h_changed_at, h.reason AS h_reason, h.snapshot AS h_snapshot "
            "FROM memories m "
            "LEFT JOIN LATERAL ("
            "  SELECT id, changed_at, reason, snapshot FROM memory_history "
            "  WHERE memory_id = m.id AND changed_at > %s "
            "  ORDER BY changed_at ASC, id ASC LIMIT 1"
            ") h ON true "
            f"WHERE m.created_at <= %s AND {allow_sql} {extra}"
        )
        rows = await (await conn.execute(sql, [as_of, as_of, *allow_args, *extra_args])).fetchall()
        resolved: list[dict[str, Any]] = []
        for r in rows:
            hist = (
                [{"id": r["h_id"], "changed_at": r["h_changed_at"], "reason": r["h_reason"], "snapshot": r["h_snapshot"]}]
                if r.get("h_id") is not None
                else []
            )
            state = temporal.resolve_memory_as_of(r, hist, as_of)
            # Always re-check historical scope (including user:<other> isolation for admins).
            if state is not None and scope_visible(state["scope"], allowed_scopes, owner_user_slug):
                resolved.append(state)
        return resolved

    async def get_memory_as_of(
        self,
        name: str,
        scope: str | None,
        as_of: datetime,
        *,
        allowed_scopes: frozenset[str] | None = None,
        owner_user_slug: str | None = None,
    ) -> dict[str, Any]:
        slug = slugify(name)
        async with self.pool.connection() as conn:
            named = await self._fetch_as_of_rows(
                conn,
                as_of,
                allowed_scopes=allowed_scopes,
                owner_user_slug=owner_user_slug,
                extra="AND COALESCE(h.snapshot->>'name', m.name) = %s",
                extra_args=(slug,),
            )
            # Then only what the matches supersede, and what superseded them at the time.
            lineage = await self._fetch_as_of_rows(
                conn,
                as_of,
                allowed_scopes=allowed_scopes,
                owner_user_slug=owner_user_slug,
                extra=(
                    "AND (m.id::text = ANY(%s::text[]) OR CASE WHEN h.id IS NULL THEN m.supersedes::text "
                    "ELSE h.snapshot->>'supersedes' END = ANY(%s::text[]))"
                ),
                extra_args=(
                    [str(r["supersedes"]) for r in named if r.get("supersedes")],
                    [str(r["id"]) for r in named],
                ),
            ) if named else []
        resolved = list({str(r["id"]): r for r in [*named, *lineage]}.values())
        return temporal.select_memory_as_of(resolved, name, scope, as_of)

    async def list_memories_as_of(
        self,
        *,
        as_of: datetime,
        qvec: Any,
        scope: str | None,
        type: str | None,
        tags: list[str] | None,
        tag_mode: str,
        include_expired: bool,
        since_dt: datetime | None,
        until_dt: datetime | None,
        allowed_scopes: frozenset[str] | None = None,
        owner_user_slug: str | None = None,
    ) -> list[dict[str, Any]]:
        async with self.pool.connection() as conn:
            resolved = await self._fetch_as_of_rows(
                conn,
                as_of,
                allowed_scopes=allowed_scopes,
                owner_user_slug=owner_user_slug,
            )
            filtered = temporal.filter_memories_as_of(
                resolved,
                as_of=as_of,
                scope=scope,
                allowed_scopes=allowed_scopes,
                type=type,
                tags=tags,
                tag_mode=tag_mode,
                include_expired=include_expired,
                since_dt=since_dt,
                until_dt=until_dt,
            )
            # Postgres scores rows whose description/body are unchanged with their stored vectors.
            reuse_ids = [r["id"] for r in filtered if not r.get("needs_embedding")]
            if reuse_ids:
                sim_rows = await (
                    await conn.execute(
                        "SELECT id, 1 - (embedding <=> %s) AS sim FROM memories WHERE id = ANY(%s::uuid[])",
                        (qvec, reuse_ids),
                    )
                ).fetchall()
                sims = {str(s["id"]): float(s["sim"]) for s in sim_rows}
                for r in filtered:
                    if not r.get("needs_embedding"):
                        r["sim"] = sims.get(str(r["id"]))
        return filtered

    async def update_memory(
        self,
        *,
        name: str,
        scope: str,
        expected_updated_at: datetime,
        description: str,
        body: str,
        type: str | None,
        status: str | None,
        tags: list[str] | None,
        expires_at: datetime | None,
        clear_expiry: bool,
        supersedes: str | None,
        clear_supersedes: bool,
        embedding: Any,
        chunk_pairs: list[tuple[chunker.Chunk, Any]],
        reason: str,
        updated_by: str | None = None,
        link_scopes: tuple[str, ...] | None = None,
    ) -> dict[str, Any] | None:
        async with self._link_transaction() as conn:
            locked = await self._find(conn, name, scope, lock=True)
            if locked["updated_at"] != expected_updated_at:
                return None
            new_exp = None if clear_expiry else (expires_at if expires_at is not None else locked.get("expires_at"))
            if clear_supersedes:
                new_sup = None
            elif supersedes is not None:
                new_sup = await self._resolve_supersedes(
                    conn, supersedes, locked["scope"], self_id=locked["id"], link_scopes=link_scopes
                )
            else:
                new_sup = locked.get("supersedes")
            await self._snapshot(conn, locked, reason, changed_by=updated_by)
            new_tags = list(locked.get("tags") or []) if tags is None else tags
            row = await (
                await conn.execute(
                    f"UPDATE memories SET description=%s, body=%s, type=COALESCE(%s::memory_type, type), "
                    f"status=COALESCE(%s::memory_status, status), tags=%s::text[], expires_at=%s, supersedes=%s, "
                    f"updated_by=%s::uuid, content_hash=%s, embedding=%s, updated_at=now() "
                    f"WHERE id=%s RETURNING {MEMORY_COLS}",
                    (
                        description, body, type, status, new_tags, new_exp, new_sup,
                        updated_by, _hash(description, body), embedding, locked["id"],
                    ),
                )
            ).fetchone()
            await self._replace_chunks(conn, row["id"], list(chunk_pairs))
            await self._relink(conn, row["id"], row["scope"], body, link_scopes=link_scopes)
            return row

    async def forget_memory(
        self,
        name: str,
        reason: str,
        scope: str | None,
        *,
        updated_by: str | None = None,
    ) -> dict[str, Any]:
        async with self.pool.connection() as conn, conn.transaction():
            row = await self._find(conn, name, scope, lock=True)
            await self._snapshot(conn, row, f"forget: {reason}", changed_by=updated_by)
            await conn.execute(
                "UPDATE memories SET status='archived', updated_by=%s::uuid, updated_at=now() WHERE id=%s",
                (updated_by, row["id"]),
            )
        return {"name": row["name"], "scope": row["scope"]}

    async def move_memory(
        self,
        *,
        source_name: str,
        reason: str,
        from_scope: str | None,
        to_scope: str | None,
        target_name: str | None,
        updated_by: str | None = None,
        link_scopes: tuple[str, ...] | None = None,
        allowed_scopes: frozenset[str] | None = None,
        owner_user_slug: str | None = None,
    ) -> dict[str, Any]:
        async with self._link_transaction() as conn:
            row = await self._find(
                conn,
                source_name,
                from_scope,
                lock=True,
                scope_param="from_scope",
                allowed_scopes=allowed_scopes,
                owner_user_slug=owner_user_slug,
            )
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
            await self._snapshot(conn, row, f"move to {final_scope}/{final_name}: {reason}", changed_by=updated_by)
            try:
                updated = await (
                    await conn.execute(
                        f"UPDATE memories SET scope = %s, name = %s, updated_by = %s::uuid, updated_at = now() "
                        f"WHERE id = %s RETURNING {MEMORY_COLS}",
                        (final_scope, final_name, updated_by, row["id"]),
                    )
                ).fetchone()
            except psycopg.errors.UniqueViolation:
                raise MemdError(f"a memory named '{final_name}' already exists in scope {final_scope}") from None
            await self._relink(conn, updated["id"], final_scope, updated["body"], link_scopes=link_scopes)
            incoming = await (
                await conn.execute(
                    "SELECT m.id, m.scope, m.name, m.body "
                    "FROM links l JOIN memories m ON m.id = l.src_id "
                    "WHERE l.dst_id = %s ORDER BY m.scope, m.name",
                    (updated["id"],),
                )
            ).fetchall()
            owner_teams: dict[str, str] = {}
            proj_keys = sorted({
                src["scope"].removeprefix("project:")
                for src in incoming
                if src["scope"].startswith("project:")
            })
            if proj_keys:
                po_rows = await (
                    await conn.execute(
                        "SELECT po.key, tm.slug AS team_slug "
                        "FROM project_owners po JOIN teams tm ON tm.id = po.team_id "
                        "WHERE po.key = ANY(%s::text[])",
                        (proj_keys,),
                    )
                ).fetchall()
                owner_teams = {r["key"]: r["team_slug"] for r in po_rows}

            def _backlink_visible(s: str) -> bool:
                if allowed_scopes is not None:
                    return s in allowed_scopes
                return not s.startswith("user:") or (owner_user_slug is not None and s == f"user:{owner_user_slug}")

            affected_backlinks: list[str] = []
            scope_changed = final_scope != row["scope"]
            name_changed = final_name != row["name"]
            for src in incoming:
                src_scope = src["scope"]
                src_link_scopes = resolve_link_scopes(src_scope, owner_teams)
                lost_visibility = scope_changed and final_scope not in src_link_scopes
                if lost_visibility:
                    await self._relink(conn, src["id"], src_scope, src["body"], link_scopes=src_link_scopes)
                if (lost_visibility or name_changed) and _backlink_visible(src_scope):
                    affected_backlinks.append(f"{src_scope}/{src['name']}")
            await self._link_mentions(conn, updated["id"], final_scope, final_name)
        return {
            "from": {"scope": row["scope"], "name": row["name"]},
            "memory": updated,
            "affected_backlinks": affected_backlinks,
        }

    async def list_memories(
        self,
        *,
        scope: str | None,
        type: str | None,
        status: str,
        exact_scope: bool,
        tags: list[str] | None,
        tag_mode: str,
        include_expired: bool,
        since_dt: datetime | None,
        until_dt: datetime | None,
        allowed_scopes: frozenset[str] | None = None,
        owner_user_slug: str | None = None,
    ) -> list[dict[str, Any]]:
        conds, args = ["status = %s::memory_status"], [status]
        if not include_expired and status == "active":
            conds.append(not_expired_sql())
        if scope:
            check_scope(scope)
            if exact_scope:
                conds.append("scope = %s")
                args.append(scope)
                if allowed_scopes is not None:
                    sf, sargs = scope_allow_sql(allowed_scopes, "scope", owner_user_slug=owner_user_slug)
                    conds.append(sf)
                    args += sargs
            else:
                sf, sargs = _scope_where(scope, "scope", allowed_scopes, owner_user_slug)
                conds.append(sf)
                args += sargs
        else:
            sf, sargs = scope_allow_sql(allowed_scopes, "scope", owner_user_slug=owner_user_slug)
            conds.append(sf)
            args += sargs
        if type is not None:
            conds.append("type = %s::memory_type")
            args.append(type)
        tf, targs = tag_filter(tags, tag_mode)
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
            return await (
                await conn.execute(
                    f"SELECT {MEMORY_COLS} FROM memories WHERE {' AND '.join(conds)} ORDER BY scope, type, name", args
                )
            ).fetchall()

    async def get_history(
        self,
        name: str,
        scope: str | None,
        *,
        allowed_scopes: frozenset[str] | None = None,
        owner_user_slug: str | None = None,
    ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        async with self.pool.connection() as conn:
            row = await self._find(
                conn,
                name,
                scope,
                allowed_scopes=allowed_scopes,
                owner_user_slug=owner_user_slug,
            )
            hist = await (
                await conn.execute(
                    "SELECT id, changed_at, reason, snapshot FROM memory_history WHERE memory_id=%s ORDER BY id DESC",
                    (row["id"],),
                )
            ).fetchall()
        return row, visible_history(row["scope"], hist, allowed_scopes, owner_user_slug)

    async def get_restore_snapshot(
        self,
        name: str,
        version: int,
        scope: str | None,
        *,
        allowed_scopes: frozenset[str] | None = None,
        owner_user_slug: str | None = None,
    ) -> dict[str, Any]:
        sup_ref: str | None = None
        async with self.pool.connection() as conn:
            row = await self._find(
                conn,
                name,
                scope,
                allowed_scopes=allowed_scopes,
                owner_user_slug=owner_user_slug,
            )
            h = await (
                await conn.execute(
                    "SELECT snapshot FROM memory_history WHERE id=%s AND memory_id=%s", (version, row["id"])
                )
            ).fetchone()
            if not h or not scope_visible(h["snapshot"].get("scope", row["scope"]), allowed_scopes, owner_user_slug):
                raise MemdError(f"version {version} does not belong to '{row['name']}'")
            snap = h["snapshot"]
            if "supersedes" in snap:
                if snap["supersedes"]:
                    row_scope = row["scope"]
                    row_teams: dict[str, str] = {}
                    if row_scope.startswith("project:"):
                        proj_key = row_scope.removeprefix("project:")
                        po = await (
                            await conn.execute(
                                "SELECT tm.slug AS team_slug "
                                "FROM project_owners po JOIN teams tm ON tm.id = po.team_id "
                                "WHERE po.key = %s",
                                (proj_key,),
                            )
                        ).fetchone()
                        if po:
                            row_teams[proj_key] = po["team_slug"]
                    sup_scopes = resolve_link_scopes(row_scope, row_teams)
                    eff_allowed = (
                        frozenset(sup_scopes) & allowed_scopes
                        if allowed_scopes is not None
                        else frozenset(sup_scopes)
                    )
                    sup_allow, sup_args = scope_allow_sql(
                        eff_allowed, "scope", owner_user_slug=owner_user_slug
                    )
                    srow = await (
                        await conn.execute(
                            f"SELECT scope, name FROM memories WHERE id=%s AND {sup_allow}",
                            [snap["supersedes"], *sup_args],
                        )
                    ).fetchone()
                    sup_ref = f"{srow['scope']}/{srow['name']}" if srow else ""
                else:
                    sup_ref = ""
        return {"name": row["name"], "scope": row["scope"], "snapshot": snap, "supersedes_ref": sup_ref}

    async def get_stats(
        self,
        *,
        allowed_scopes: frozenset[str] | None = None,
        owner_user_slug: str | None = None,
        user_id: str | None = None,
    ) -> dict[str, Any]:
        sf, sargs = scope_allow_sql(allowed_scopes, "scope", owner_user_slug=owner_user_slug)
        csf, cargs = scope_allow_sql(allowed_scopes, "d.scope", owner_user_slug=owner_user_slug)
        async with self.pool.connection() as conn:
            row = await (
                await conn.execute(
                    f"SELECT (SELECT count(*) FROM memories WHERE status='active' AND {sf}) AS memories, "
                    f"(SELECT count(*) FROM memories WHERE status='archived' AND {sf}) AS archived, "
                    f"(SELECT count(*) FROM documents WHERE status='active' AND {sf}) AS documents, "
                    f"(SELECT count(*) FROM chunks c JOIN documents d ON d.id = c.document_id WHERE {csf}) AS chunks, "
                    "(SELECT max(version) FROM schema_migrations) AS schema",
                    [*sargs, *sargs, *sargs, *cargs],
                )
            ).fetchone()
            counts = await inbox_counts(conn, user_id=user_id)
        return {**row, "inbox_pending": counts["pending"], "inbox_unreadable": counts["unreadable"]}

    async def list_active_for_backfill(
        self,
        scope: str | None,
        *,
        allowed_scopes: frozenset[str] | None = None,
        owner_user_slug: str | None = None,
    ) -> list[dict[str, Any]]:
        where_scope, args = _scope_where(scope, "m.scope", allowed_scopes, owner_user_slug)
        async with self.pool.connection() as conn:
            return await (
                await conn.execute(
                    "SELECT m.id, m.name, m.scope, m.description, m.body, m.updated_at, "
                    "(SELECT count(*) FROM memory_chunks mc WHERE mc.memory_id = m.id) AS nchunks "
                    f"FROM memories m WHERE m.status = 'active' AND {where_scope} ORDER BY m.scope, m.name",
                    args,
                )
            ).fetchall()

    async def apply_memory_chunks(
        self,
        memory_id: Any,
        expected_updated_at: datetime,
        embedding: Any,
        chunk_pairs: list[tuple[chunker.Chunk, Any]],
    ) -> bool:
        async with self.pool.connection() as conn, conn.transaction():
            locked = await (
                await conn.execute(
                    "SELECT id, updated_at FROM memories WHERE id = %s FOR NO KEY UPDATE", (memory_id,)
                )
            ).fetchone()
            if not locked or locked["updated_at"] != expected_updated_at:
                return False
            await conn.execute("UPDATE memories SET embedding = %s WHERE id = %s", (embedding, memory_id))
            await self._replace_chunks(conn, memory_id, chunk_pairs)
        return True

    async def fetch_dream_snapshot(
        self,
        *,
        scope: str | None,
        max_dist: float,
        max_pairs: int,
        stale_days: int,
        allowed_scopes: frozenset[str] | None = None,
        owner_user_slug: str | None = None,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
        sf, sargs = _scope_where(scope, "scope", allowed_scopes, owner_user_slug)
        sfm, sm_args = _scope_where(scope, "m.scope", allowed_scopes, owner_user_slug)
        sfa, sa_args = _scope_where(scope, "a.scope", allowed_scopes, owner_user_slug)
        sfb, sb_args = _scope_where(scope, "b.scope", allowed_scopes, owner_user_slug)
        async with self.pool.connection() as conn, conn.transaction():
            await conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            await conn.execute("SET LOCAL statement_timeout = '10s'")
            active_rows = await (
                await conn.execute(
                    "SELECT m.name, m.scope, m.type::text AS type, m.description, m.body, m.expires_at, "
                    "m.updated_at, m.last_accessed_at, m.access_count, "
                    "(SELECT count(*) FROM memory_chunks mc WHERE mc.memory_id = m.id) AS nchunks "
                    f"FROM memories m WHERE m.status = 'active' AND {sfm} ORDER BY m.scope, m.name",
                    sm_args,
                )
            ).fetchall()
            # Use a LATERAL top-25 HNSW neighbor lookup per active memory (O(N log N)) to
            # reduce dense-cluster blindspots, and partition by band (dist <= 0.10 vs > 0.10)
            # so dense duplicate clusters cannot starve suggested_links (0.75-0.90).
            pair_rows = await (
                await conn.execute(
                    "WITH candidates AS ("
                    "  SELECT a.name AS a_name, a.scope AS a_scope, a.type::text AS a_type, a.description AS a_description, "
                    "         b.name AS b_name, b.scope AS b_scope, b.type::text AS b_type, b.description AS b_description, "
                    "         b.dist, 1 - b.dist AS sim, "
                    "         ROW_NUMBER() OVER (PARTITION BY (b.dist <= 0.10) ORDER BY b.dist ASC, a.scope, a.name, b.scope, b.name) AS rn "
                    "  FROM memories a "
                    "  CROSS JOIN LATERAL ("
                    "    SELECT b.id, b.name, b.scope, b.type, b.description, (b.embedding <=> a.embedding) AS dist "
                    f"    FROM memories b WHERE b.status = 'active' AND {sfb} AND b.id <> a.id "
                    "    ORDER BY b.embedding <=> a.embedding ASC LIMIT 25"
                    "  ) b "
                    f"  WHERE a.status = 'active' AND {sfa} AND a.id < b.id AND b.dist <= %s"
                    ") "
                    "SELECT a_name, a_scope, a_type, a_description, b_name, b_scope, b_type, b_description, sim "
                    "FROM candidates WHERE rn <= %s "
                    "ORDER BY dist ASC, a_scope, a_name, b_scope, b_name",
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
        return active_rows, pair_rows, stale_rows

    async def _candidates(
        self,
        conn: Any,
        table: str,
        qvec: Any,
        tsq: str,
        scope: str | None,
        extra: str,
        eargs: list[Any],
        *,
        allowed_scopes: frozenset[str] | None = None,
        owner_user_slug: str | None = None,
        limit: int = CANDIDATES,
    ) -> tuple[list[str], list[str]]:
        """Vector and FTS rankings (ID lists) for one table."""
        scope_col = "d.scope" if table == "chunks" else ("m.scope" if table == "memory_chunks" else "scope")
        sf, sargs = _scope_where(scope, scope_col, allowed_scopes, owner_user_slug)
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
                f"SELECT {id_col}::text AS id {base} ORDER BY {emb} <=> %s LIMIT %s", [*sargs, *eargs, qvec, limit]
            )
        ).fetchall()
        fts: list[Any] = []
        if tsq:
            fts = await (
                await conn.execute(
                    f"SELECT {id_col}::text AS id {base} AND {tsv} @@ to_tsquery('english', %s) "
                    f"ORDER BY ts_rank_cd({tsv}, to_tsquery('english', %s)) DESC LIMIT %s",
                    [*sargs, *eargs, tsq, tsq, limit],
                )
            ).fetchall()
        return [r["id"] for r in vec], [r["id"] for r in fts]

    @staticmethod
    def _memory_filter_sql(
        prefix: str,
        *,
        include_expired: bool,
        type: str | None,
        tags: list[str] | None,
        tag_mode: str,
        since_dt: datetime | None,
        until_dt: datetime | None,
    ) -> tuple[str, list[Any]]:
        conds: list[str] = []
        args: list[Any] = []
        if not include_expired:
            conds.append(f"AND {not_expired_sql(prefix)}")
        if type:
            conds.append(f"AND {prefix}type = %s::memory_type")
            args.append(type)
        tf, targs = tag_filter(tags, tag_mode, f"{prefix}tags")
        if tf:
            conds.append(f"AND {tf}")
            args += targs
        if since_dt is not None:
            conds.append(f"AND {prefix}updated_at >= %s")
            args.append(since_dt)
        if until_dt is not None:
            conds.append(f"AND {prefix}updated_at <= %s")
            args.append(until_dt)
        return " ".join(conds), args

    @staticmethod
    def _score_hit(
        kind: str,
        source: str,
        item_id: str,
        row: dict[str, Any],
        *,
        rrf_score: float,
        vec_rank: int | None,
        fts_rank: int | None,
        project_scope: str | None,
        excerpt: str | None = None,
    ) -> Hit:
        sim = float(row["sim"])
        boosted, factor, breakdown = boost_detail(kind, rrf_score, row, project_scope)
        score = boosted + SIM_WEIGHT * sim
        explain = build_explain(
            source=source,
            vec_rank=vec_rank,
            fts_rank=fts_rank,
            rrf_score=rrf_score,
            similarity=sim,
            boost_factor=factor,
            boosts=breakdown,
            fused_score=score,
        )
        return Hit(kind, item_id, score, sim, row, excerpt=excerpt, explain=explain)

    async def _search_memories(
        self,
        conn: Any,
        *,
        tsq: str,
        qvec: Any,
        scope: str | None,
        project_scope: str | None,
        type: str | None,
        tags: list[str] | None,
        tag_mode: str,
        include_expired: bool,
        since_dt: datetime | None,
        until_dt: datetime | None,
        allowed_scopes: frozenset[str] | None = None,
        owner_user_slug: str | None = None,
        candidate_limit: int = CANDIDATES,
    ) -> list[Hit]:
        extra, eargs = self._memory_filter_sql(
            "",
            include_expired=include_expired,
            type=type,
            tags=tags,
            tag_mode=tag_mode,
            since_dt=since_dt,
            until_dt=until_dt,
        )
        mc_extra, mc_eargs = self._memory_filter_sql(
            "m.",
            include_expired=include_expired,
            type=type,
            tags=tags,
            tag_mode=tag_mode,
            since_dt=since_dt,
            until_dt=until_dt,
        )
        vec_ids, fts_ids = await self._candidates(
            conn, "memories", qvec, tsq, scope, extra, eargs,
            allowed_scopes=allowed_scopes, owner_user_slug=owner_user_slug,
            limit=candidate_limit,
        )
        mc_vec_ids, mc_fts_ids = await self._candidates(
            conn, "memory_chunks", qvec, tsq, scope, mc_extra, mc_eargs,
            allowed_scopes=allowed_scopes, owner_user_slug=owner_user_slug,
            limit=candidate_limit,
        )
        vec_rank = {item: idx for idx, item in enumerate(vec_ids, start=1)}
        fts_rank = {item: idx for idx, item in enumerate(fts_ids, start=1)}
        mc_vec_rank = {item: idx for idx, item in enumerate(mc_vec_ids, start=1)}
        mc_fts_rank = {item: idx for idx, item in enumerate(mc_fts_ids, start=1)}
        best_by_mem: dict[str, Hit] = {}
        fused = rrf([vec_ids, fts_ids])
        if fused:
            rows = await (
                await conn.execute(
                    f"SELECT {MEMORY_COLS}, 1 - (embedding <=> %s) AS sim FROM memories WHERE id = ANY(%s::uuid[])",
                    (qvec, list(fused)),
                )
            ).fetchall()
            for r in rows:
                mid = str(r["id"])
                best_by_mem[mid] = self._score_hit(
                    "memory",
                    "memory",
                    mid,
                    r,
                    rrf_score=fused[mid],
                    vec_rank=vec_rank.get(mid),
                    fts_rank=fts_rank.get(mid),
                    project_scope=project_scope,
                )
        mc_fused = rrf([mc_vec_ids, mc_fts_ids])
        if mc_fused:
            mc_rows = await (
                await conn.execute(
                    f"SELECT {MEMORY_COLS_M}, mc.id AS chunk_id, mc.text AS chunk_text, "
                    f"1 - (mc.embedding <=> %s) AS sim "
                    f"FROM memory_chunks mc JOIN memories m ON m.id = mc.memory_id "
                    f"WHERE mc.id = ANY(%s::uuid[])",
                    (qvec, list(mc_fused)),
                )
            ).fetchall()
            for r in mc_rows:
                mid = str(r["id"])
                cid = str(r["chunk_id"])
                cand = self._score_hit(
                    "memory",
                    "memory_chunk",
                    mid,
                    r,
                    rrf_score=mc_fused[cid],
                    vec_rank=mc_vec_rank.get(cid),
                    fts_rank=mc_fts_rank.get(cid),
                    project_scope=project_scope,
                    excerpt=r["chunk_text"],
                )
                prev = best_by_mem.get(mid)
                if prev is None or cand.score > prev.score:
                    best_by_mem[mid] = cand
        return list(best_by_mem.values())

    async def _search_docs(
        self,
        conn: Any,
        *,
        tsq: str,
        qvec: Any,
        scope: str | None,
        project_scope: str | None,
        tags: list[str] | None,
        tag_mode: str,
        since_dt: datetime | None,
        until_dt: datetime | None,
        allowed_scopes: frozenset[str] | None = None,
        owner_user_slug: str | None = None,
        candidate_limit: int = CANDIDATES,
    ) -> list[Hit]:
        dconds: list[str] = []
        deargs: list[Any] = []
        doc_tf, doc_targs = tag_filter(tags, tag_mode, "d.tags")
        if doc_tf:
            dconds.append(f"AND {doc_tf}")
            deargs += doc_targs
        if since_dt is not None:
            dconds.append("AND d.fetched_at >= %s")
            deargs.append(since_dt)
        if until_dt is not None:
            dconds.append("AND d.fetched_at <= %s")
            deargs.append(until_dt)
        vec_ids, fts_ids = await self._candidates(
            conn, "chunks", qvec, tsq, scope, " ".join(dconds), deargs,
            allowed_scopes=allowed_scopes, owner_user_slug=owner_user_slug,
            limit=candidate_limit,
        )
        vec_rank = {item: idx for idx, item in enumerate(vec_ids, start=1)}
        fts_rank = {item: idx for idx, item in enumerate(fts_ids, start=1)}
        fused = rrf([vec_ids, fts_ids])
        if not fused:
            return []
        rows = await (
            await conn.execute(
                "SELECT c.id, c.document_id, c.ord, c.heading_path, c.text, d.title, d.final_url, d.scope, "
                "1 - (c.embedding <=> %s) AS sim FROM chunks c JOIN documents d ON d.id = c.document_id "
                "WHERE c.id = ANY(%s::uuid[])",
                (qvec, list(fused)),
            )
        ).fetchall()
        return [
            self._score_hit(
                "doc",
                "doc_chunk",
                str(r["id"]),
                r,
                rrf_score=fused[str(r["id"])],
                vec_rank=vec_rank.get(str(r["id"])),
                fts_rank=fts_rank.get(str(r["id"])),
                project_scope=project_scope,
            )
            for r in rows
        ]

    async def hybrid_search(
        self,
        *,
        query: str,
        scope: str | None,
        kinds: tuple[str, ...],
        k: int,
        type: str | None,
        min_sim: dict[str, float] | None,
        exclude: set[str] | None,
        qvec: Any,
        count_access: bool,
        tags: list[str] | None,
        tag_mode: str,
        include_expired: bool,
        since_dt: datetime | None,
        until_dt: datetime | None,
        conn: Any = None,
        allowed_scopes: frozenset[str] | None = None,
        owner_user_slug: str | None = None,
        candidate_limit: int | None = None,
    ) -> list[Hit]:
        if conn is None:
            async with self.pool.connection() as own:
                return await self.hybrid_search(
                    query=query,
                    scope=scope,
                    kinds=kinds,
                    k=k,
                    type=type,
                    min_sim=min_sim,
                    exclude=exclude,
                    qvec=qvec,
                    count_access=count_access,
                    tags=tags,
                    tag_mode=tag_mode,
                    include_expired=include_expired,
                    since_dt=since_dt,
                    until_dt=until_dt,
                    conn=own,
                    allowed_scopes=allowed_scopes,
                    owner_user_slug=owner_user_slug,
                    candidate_limit=candidate_limit,
                )
        eff_limit = max(1, int(candidate_limit)) if candidate_limit is not None else CANDIDATES
        tsq = tsquery_from(query)
        project_scope = scope if scope and scope != "global" else None
        hits: list[Hit] = []
        if "memory" in kinds:
            hits.extend(
                await self._search_memories(
                    conn,
                    tsq=tsq,
                    qvec=qvec,
                    scope=scope,
                    project_scope=project_scope,
                    type=type,
                    tags=tags,
                    tag_mode=tag_mode,
                    include_expired=include_expired,
                    since_dt=since_dt,
                    until_dt=until_dt,
                    allowed_scopes=allowed_scopes,
                    owner_user_slug=owner_user_slug,
                    candidate_limit=eff_limit,
                )
            )
        if "doc" in kinds:
            hits.extend(
                await self._search_docs(
                    conn,
                    tsq=tsq,
                    qvec=qvec,
                    scope=scope,
                    project_scope=project_scope,
                    tags=tags,
                    tag_mode=tag_mode,
                    since_dt=since_dt,
                    until_dt=until_dt,
                    allowed_scopes=allowed_scopes,
                    owner_user_slug=owner_user_slug,
                    candidate_limit=eff_limit,
                )
            )
        if min_sim:
            hits = [h for h in hits if h.similarity >= min_sim.get(h.kind, 0.0)]
        if exclude:
            hits = [h for h in hits if h.id not in exclude]
        hits.sort(key=lambda h: h.score, reverse=True)
        hits = hits[:k]
        mem_ids = [h.id for h in hits if h.kind == "memory"]
        if mem_ids and count_access:
            await self.record_access(mem_ids, conn=conn)
        return hits

    async def record_access(self, mem_ids: list[str], conn: Any = None) -> None:
        if not mem_ids:
            return
        if conn is None:
            async with self.pool.connection() as own:
                await self.record_access(mem_ids, conn=own)
                return
        await conn.execute(
            # Lock in id order: parallel searches with the same hits would deadlock otherwise.
            "WITH hit AS (SELECT id FROM memories WHERE id = ANY(%s::uuid[]) ORDER BY id FOR NO KEY UPDATE) "
            "UPDATE memories m SET access_count = access_count + 1, last_accessed_at = now() "
            "FROM hit WHERE m.id = hit.id",
            (mem_ids,),
        )

    # ── hooks & inbox ──────────────────────────────────────────────────────
    async def hook_session_start(
        self,
        memo_cache: dict[tuple[str, tuple[str, ...]], tuple[float, str]],
        project_key: str | None,
        *,
        session_id: str | None = None,
        repo_ids: list[str] | None = None,
        source: str | None = None,
        scope_unknown: bool = False,
        user_id: str | None = None,
        allowed_scopes: frozenset[str] | None = None,
        owner_user_slug: str | None = None,
        read_only: bool = False,
    ) -> str:
        return await hooks_inbox.hook_session_start(
            self.pool,
            memo_cache,
            project_key,
            session_id=session_id,
            repo_ids=repo_ids,
            source=source,
            scope_unknown=scope_unknown,
            user_id=user_id,
            allowed_scopes=allowed_scopes,
            owner_user_slug=owner_user_slug,
            read_only=read_only,
        )

    async def hook_prompt(
        self,
        memo_cache: dict[tuple[str, tuple[str, ...]], tuple[float, str]],
        embed_query: Any,
        search_fn: Any,
        settings: Any,
        prompt: str,
        project_key: str | None,
        session_id: str | None,
        *,
        repo_ids: list[str] | None = None,
        scope_unknown: bool = False,
        user_id: str | None = None,
        allowed_scopes: frozenset[str] | None = None,
        read_only: bool = False,
    ) -> str:
        return await hooks_inbox.hook_prompt(
            self.pool,
            memo_cache,
            embed_query,
            search_fn,
            settings,
            prompt,
            project_key,
            session_id,
            repo_ids=repo_ids,
            scope_unknown=scope_unknown,
            user_id=user_id,
            allowed_scopes=allowed_scopes,
            read_only=read_only,
        )

    async def inbox_add(
        self,
        memo_cache: dict[tuple[str, tuple[str, ...]], tuple[float, str]],
        session_id: str,
        transcript_path: str,
        *,
        project_key: str | None = None,
        repo_ids: list[str] | None = None,
        scope_unknown: bool = False,
        user_id: str | None = None,
        user_slug: str | None = None,
        host_transcripts_dir: str = "",
    ) -> dict[str, Any]:
        return await hooks_inbox.inbox_add(
            self.pool,
            memo_cache,
            session_id,
            transcript_path,
            project_key=project_key,
            repo_ids=repo_ids,
            scope_unknown=scope_unknown,
            user_id=user_id,
            user_slug=user_slug,
            host_transcripts_dir=host_transcripts_dir,
        )

    async def inbox_review(
        self,
        settings: Any,
        *,
        limit: int = 2,
        max_chars: int = 30_000,
        min_chars: int = 1_500,
        retry_unreadable: bool = False,
        dismiss_unreadable: bool = False,
        user_id: str | None = None,
        user_slug: str | None = None,
    ) -> dict[str, Any]:
        return await hooks_inbox.inbox_review(
            self.pool,
            settings,
            limit=limit,
            max_chars=max_chars,
            min_chars=min_chars,
            retry_unreadable=retry_unreadable,
            dismiss_unreadable=dismiss_unreadable,
            user_id=user_id,
            user_slug=user_slug,
        )

    async def inbox_done(self, session_ids: list[str], *, user_id: str | None = None) -> dict[str, Any]:
        return await hooks_inbox.inbox_done(self.pool, session_ids, user_id=user_id)

    # ── documents ──────────────────────────────────────────────────────────
    async def lookup_existing_document(self, uri: str, scope: str) -> dict[str, Any] | None:
        async with self.pool.connection() as conn:
            return await documents.lookup_existing(conn, uri, scope)

    async def lookup_document_by_final_url(self, final_url: str, scope: str) -> dict[str, Any] | None:
        async with self.pool.connection() as conn:
            return await documents.lookup_by_final_url(conn, final_url, scope)

    async def mark_document_unchanged(
        self,
        existing: dict[str, Any],
        *,
        title: str,
        final_url: str,
        tags: list[str] | None,
        note: str | None,
        etag: str | None = None,
        last_modified: str | None = None,
        links: list[str] | None = None,
        update_http_meta: bool = False,
        updated_by: str | None = None,
    ) -> dict[str, Any]:
        async with self.pool.connection() as conn:
            return await documents.mark_unchanged(
                conn,
                existing,
                title=title,
                final_url=final_url,
                tags=tags,
                note=note,
                etag=etag,
                last_modified=last_modified,
                links=links,
                update_http_meta=update_http_meta,
                updated_by=updated_by,
            )

    async def store_document(
        self,
        existing: dict[str, Any] | None,
        meta: tuple[Any, ...],
        url: str,
        scope: str,
        tags: list[str] | None,
        note: str | None,
        parent_id: str | None,
        chunks: list[chunker.Chunk],
        embs: list[Any],
        *,
        updated_by: str | None = None,
    ) -> tuple[Any, str]:
        return await documents.store_document(
            self.pool, existing, meta, url, scope, tags, note, parent_id, chunks, embs, updated_by=updated_by
        )

    async def handle_document_unique_violation(
        self,
        existing: dict[str, Any] | None,
        final_url: str,
        title: str,
        scope: str,
        url: str,
    ) -> dict[str, Any] | None:
        return await documents.handle_unique_violation(self.pool, existing, final_url, title, scope, url)

    async def get_document(
        self, document_id: str, chunks: list[int] | None = None
    ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        async with self.pool.connection() as conn:
            doc = await (
                await conn.execute(
                    "SELECT id, url, final_url, title, scope, content_type, fetched_at, status::text AS status, tags, note, redactions, "
                    "parent_id, (SELECT count(*) FROM documents s WHERE s.parent_id = d.id AND s.scope = d.scope AND s.status = 'active') AS nsub "
                    "FROM documents d WHERE id = %s::uuid",
                    (document_id,),
                )
            ).fetchone()
            if not doc:
                raise MemdError(f"no document {document_id}")
            if chunks == []:
                rows: list[dict[str, Any]] = []
            else:
                q = "SELECT ord, heading_path, text FROM chunks WHERE document_id = %s"
                args: list[Any] = [doc["id"]]
                if chunks is not None:
                    q += " AND ord = ANY(%s::int[])"
                    args.append(chunks)
                rows = await (await conn.execute(q + " ORDER BY ord", args)).fetchall()
        return doc, rows

    async def list_documents(
        self,
        *,
        scope: str | None = None,
        tag: str | None = None,
        status: str = "active",
        allowed_scopes: frozenset[str] | None = None,
        owner_user_slug: str | None = None,
    ) -> list[dict[str, Any]]:
        conds, args = ["d.status = %s::doc_status"], [status]
        sf, sargs = _scope_where(scope, "d.scope", allowed_scopes, owner_user_slug)
        conds.append(sf)
        args += sargs
        if tag:
            conds.append("%s = ANY(d.tags)")
            args.append(tag)
        async with self.pool.connection() as conn:
            return await (
                await conn.execute(
                    "SELECT d.id, d.title, d.final_url, d.scope, d.fetched_at, d.tags, d.parent_id, "
                    "(SELECT count(*) FROM chunks c WHERE c.document_id = d.id) AS nchunks "
                    f"FROM documents d WHERE {' AND '.join(conds)} ORDER BY d.fetched_at DESC",
                    args,
                )
            ).fetchall()

    async def forget_document(
        self,
        document_id: str,
        *,
        include_subpages: bool = True,
        expected_scope: str | None = None,
        updated_by: str | None = None,
    ) -> dict[str, Any]:
        scope_sql = " AND scope = %s" if expected_scope is not None else ""
        scope_args = [expected_scope] if expected_scope is not None else []
        async with self.pool.connection() as conn, conn.transaction():
            cur = await conn.execute(
                f"UPDATE documents SET status='archived', updated_by=%s::uuid "
                f"WHERE id = %s::uuid AND status='active'{scope_sql}",
                [updated_by, document_id, *scope_args],
            )
            if not cur.rowcount:
                raise MemdError(f"no active document {document_id}")
            subs = 0
            if include_subpages:
                cur = await conn.execute(
                    f"UPDATE documents SET status='archived', updated_by=%s::uuid "
                    f"WHERE parent_id = %s::uuid AND status='active'{scope_sql}",
                    [updated_by, document_id, *scope_args],
                )
                subs = cur.rowcount
        return {"status": "archived", "document_id": document_id, "subpages_archived": subs}

    # ── users, teams, tokens & project ownership ───────────────────────────

    async def create_user(
        self, *, slug: str, display_name: str = "", role: str = "member"
    ) -> dict[str, Any]:
        check_entity_slug("user", slug)
        check_display_text(display_name, "display_name")
        check_role(role, INSTANCE_ROLES, "role")
        async with self.pool.connection() as conn, conn.transaction():
            try:
                row = await (
                    await conn.execute(
                        "INSERT INTO users (slug, display_name, role) VALUES (%s, %s, %s) "
                        "RETURNING id::text AS id, slug, display_name, role, active, created_at",
                        (slug, display_name, role),
                    )
                ).fetchone()
            except psycopg.errors.UniqueViolation:
                raise MemdError(f"user '{slug}' already exists") from None
        return row

    async def list_users(self, *, include_inactive: bool = True) -> list[dict[str, Any]]:
        q = "SELECT id::text AS id, slug, display_name, role, active, created_at FROM users"
        if not include_inactive:
            q += " WHERE active = true"
        q += " ORDER BY slug"
        async with self.pool.connection() as conn:
            return await (await conn.execute(q)).fetchall()

    async def get_user(self, slug_or_id: str) -> dict[str, Any]:
        col, val = _user_where(slug_or_id)
        async with self.pool.connection() as conn:
            row = await (
                await conn.execute(
                    f"SELECT id::text AS id, slug, display_name, role, active, created_at FROM users WHERE {col}",
                    (val,),
                )
            ).fetchone()
        if not row:
            raise MemdError(f"user '{slug_or_id}' not found")
        return row

    async def deactivate_user(self, slug_or_id: str) -> dict[str, Any]:
        col, val = _user_where(slug_or_id)
        async with self.pool.connection() as conn, conn.transaction():
            row = await (
                await conn.execute(
                    f"UPDATE users SET active = false WHERE {col} "
                    "RETURNING id::text AS id, slug, display_name, role, active, created_at",
                    (val,),
                )
            ).fetchone()
            if not row:
                raise MemdError(f"user '{slug_or_id}' not found")
            # Revoke all live tokens atomically so reactivation never restores old credentials.
            await conn.execute(
                "UPDATE api_tokens SET revoked_at = now() WHERE user_id = %s::uuid AND revoked_at IS NULL",
                (row["id"],),
            )
        return row

    async def create_team(self, *, slug: str, display_name: str = "") -> dict[str, Any]:
        check_entity_slug("team", slug)
        check_display_text(display_name, "display_name")
        async with self.pool.connection() as conn, conn.transaction():
            try:
                row = await (
                    await conn.execute(
                        "INSERT INTO teams (slug, display_name) VALUES (%s, %s) "
                        "RETURNING id::text AS id, slug, display_name, created_at",
                        (slug, display_name),
                    )
                ).fetchone()
            except psycopg.errors.UniqueViolation:
                raise MemdError(f"team '{slug}' already exists") from None
        return row

    async def list_teams(self) -> list[dict[str, Any]]:
        async with self.pool.connection() as conn:
            return await (
                await conn.execute("SELECT id::text AS id, slug, display_name, created_at FROM teams ORDER BY slug")
            ).fetchall()

    async def add_team_member(
        self, *, team_slug: str, user_slug: str, role: str = "viewer"
    ) -> dict[str, Any]:
        check_entity_slug("team", team_slug)
        check_entity_slug("user", user_slug)
        check_role(role, TEAM_ROLES, "team role")
        async with self.pool.connection() as conn, conn.transaction():
            team = await (
                await conn.execute("SELECT id::text AS id FROM teams WHERE slug = %s", (team_slug,))
            ).fetchone()
            if not team:
                raise MemdError(f"team '{team_slug}' not found")
            user = await (
                await conn.execute("SELECT id::text AS id, active FROM users WHERE slug = %s", (user_slug,))
            ).fetchone()
            if not user:
                raise MemdError(f"user '{user_slug}' not found")
            if not user["active"]:
                raise MemdError(f"user '{user_slug}' is inactive")
            await conn.execute(
                "INSERT INTO team_members (team_id, user_id, role) VALUES (%s::uuid, %s::uuid, %s) "
                "ON CONFLICT (team_id, user_id) DO UPDATE SET role = EXCLUDED.role",
                (team["id"], user["id"], role),
            )
        return {
            "team_id": team["id"],
            "team_slug": team_slug,
            "user_id": user["id"],
            "user_slug": user_slug,
            "role": role,
        }

    async def remove_team_member(self, *, team_slug: str, user_slug: str) -> bool:
        check_entity_slug("team", team_slug)
        check_entity_slug("user", user_slug)
        async with self.pool.connection() as conn, conn.transaction():
            team = await (
                await conn.execute("SELECT id::text AS id FROM teams WHERE slug = %s", (team_slug,))
            ).fetchone()
            if not team:
                raise MemdError(f"team '{team_slug}' not found")
            user = await (
                await conn.execute("SELECT id::text AS id FROM users WHERE slug = %s", (user_slug,))
            ).fetchone()
            if not user:
                raise MemdError(f"user '{user_slug}' not found")
            cur = await conn.execute(
                "DELETE FROM team_members WHERE team_id = %s::uuid AND user_id = %s::uuid",
                (team["id"], user["id"]),
            )
            return bool(cur.rowcount)

    async def issue_token(
        self,
        *,
        user_slug: str,
        label: str = "",
        read_only: bool = False,
        expires_at: datetime | None = None,
    ) -> tuple[str, dict[str, Any]]:
        check_entity_slug("user", user_slug)
        check_display_text(label, "label")
        exp_utc = check_expires_at(expires_at)
        raw_token, token_hash, token_prefix = generate_token()
        async with self.pool.connection() as conn, conn.transaction():
            user = await (
                await conn.execute(
                    "SELECT id::text AS id, active FROM users WHERE slug = %s FOR SHARE",
                    (user_slug,),
                )
            ).fetchone()
            if not user:
                raise MemdError(f"user '{user_slug}' not found")
            if not user["active"]:
                raise MemdError(f"user '{user_slug}' is inactive")
            row = await (
                await conn.execute(
                    "INSERT INTO api_tokens (user_id, token_hash, token_prefix, label, read_only, expires_at) "
                    "VALUES (%s::uuid, %s, %s, %s, %s, %s) "
                    "RETURNING id::text AS id, user_id::text AS user_id, token_prefix, label, read_only, "
                    "expires_at, revoked_at, last_used_at, created_at",
                    (user["id"], token_hash, token_prefix, label, bool(read_only), exp_utc),
                )
            ).fetchone()
        meta = dict(row)
        meta["user_slug"] = user_slug
        return raw_token, meta

    async def lookup_token(self, raw_token: str) -> dict[str, Any] | None:
        if not isinstance(raw_token, str) or not raw_token.startswith(TOKEN_PREFIX):
            return None
        try:
            digest = hash_token(raw_token)
        except UnicodeEncodeError:
            return None
        async with self.pool.connection() as conn, conn.transaction():
            row = await (
                await conn.execute(
                    "SELECT t.id::text AS token_id, u.id::text AS user_id, u.slug, u.display_name, "
                    "  u.role AS instance_role, t.read_only, t.token_prefix, t.label, "
                    "  t.expires_at, t.last_used_at "
                    "FROM api_tokens t JOIN users u ON t.user_id = u.id "
                    "WHERE t.token_hash = %s "
                    "  AND u.active = true "
                    "  AND t.revoked_at IS NULL "
                    "  AND (t.expires_at IS NULL OR t.expires_at > now())",
                    (digest,),
                )
            ).fetchone()
            if not row:
                return None
            updated_row = await (
                await conn.execute(
                    "UPDATE api_tokens SET last_used_at = now() "
                    "WHERE id = %s::uuid "
                    "  AND (last_used_at IS NULL OR last_used_at < now() - interval '60 seconds') "
                    "RETURNING last_used_at",
                    (row["token_id"],),
                )
            ).fetchone()
            if updated_row is not None:
                row = {**row, "last_used_at": updated_row["last_used_at"]}
            user_id = row["user_id"]
            team_rows = await (
                await conn.execute(
                    "SELECT tm.slug AS team_slug, m.role "
                    "FROM team_members m JOIN teams tm ON tm.id = m.team_id "
                    "WHERE m.user_id = %s::uuid",
                    (user_id,),
                )
            ).fetchall()
            owned_rows = await (
                await conn.execute(
                    "SELECT key FROM project_owners WHERE owner_user_id = %s::uuid",
                    (user_id,),
                )
            ).fetchall()
            if row["instance_role"] == "admin":
                tp_rows = await (
                    await conn.execute(
                        "SELECT po.key, tm.slug AS team_slug "
                        "FROM project_owners po JOIN teams tm ON tm.id = po.team_id"
                    )
                ).fetchall()
            else:
                tp_rows = await (
                    await conn.execute(
                        "SELECT po.key, tm.slug AS team_slug "
                        "FROM project_owners po "
                        "JOIN teams tm ON tm.id = po.team_id "
                        "JOIN team_members m ON m.team_id = po.team_id "
                        "WHERE m.user_id = %s::uuid",
                        (user_id,),
                    )
                ).fetchall()
        out = dict(row)
        out["team_roles"] = {r["team_slug"]: r["role"] for r in team_rows}
        out["owned_projects"] = frozenset(r["key"] for r in owned_rows)
        out["team_projects"] = {r["key"]: r["team_slug"] for r in tp_rows}
        return out

    async def list_tokens(
        self, *, user_slug: str | None = None, include_revoked: bool = False
    ) -> list[dict[str, Any]]:
        conds: list[str] = []
        args: list[Any] = []
        if user_slug is not None:
            check_entity_slug("user", user_slug)
            conds.append("u.slug = %s")
            args.append(user_slug)
        if not include_revoked:
            conds.append("t.revoked_at IS NULL")
        where = f" WHERE {' AND '.join(conds)}" if conds else ""
        async with self.pool.connection() as conn:
            return await (
                await conn.execute(
                    "SELECT t.id::text AS id, t.user_id::text AS user_id, u.slug AS user_slug, "
                    "t.token_prefix, t.label, t.read_only, t.expires_at, t.revoked_at, "
                    "t.last_used_at, t.created_at "
                    f"FROM api_tokens t JOIN users u ON u.id = t.user_id{where} "
                    "ORDER BY t.created_at DESC",
                    args,
                )
            ).fetchall()

    async def revoke_token(self, token_id: str, *, user_slug: str | None = None) -> bool:
        tid = check_uuid(token_id, "token id")
        if user_slug is not None:
            check_entity_slug("user", user_slug)
        async with self.pool.connection() as conn, conn.transaction():
            if user_slug is not None:
                cur = await conn.execute(
                    "UPDATE api_tokens t SET revoked_at = now() "
                    "FROM users u "
                    "WHERE t.id = %s::uuid AND t.user_id = u.id AND u.slug = %s AND t.revoked_at IS NULL",
                    (tid, user_slug),
                )
            else:
                cur = await conn.execute(
                    "UPDATE api_tokens SET revoked_at = now() WHERE id = %s::uuid AND revoked_at IS NULL",
                    (tid,),
                )
            return bool(cur.rowcount)

    async def assign_project_owner(
        self,
        *,
        project_key: str,
        owner_user_slug: str | None = None,
        team_slug: str | None = None,
    ) -> dict[str, Any]:
        check_entity_slug("project", project_key)
        if owner_user_slug is not None and team_slug is not None:
            raise MemdError("specify at most one of owner_user_slug or team_slug")
        if owner_user_slug is not None:
            check_entity_slug("user", owner_user_slug)
        if team_slug is not None:
            check_entity_slug("team", team_slug)
        async with self.pool.connection() as conn, conn.transaction():
            if owner_user_slug is None and team_slug is None:
                await conn.execute("DELETE FROM project_owners WHERE key = %s", (project_key,))
                return {"project_key": project_key, "owner_user_slug": None, "team_slug": None}
            if owner_user_slug is not None:
                user = await (
                    await conn.execute(
                        "SELECT id::text AS id, active FROM users WHERE slug = %s",
                        (owner_user_slug,),
                    )
                ).fetchone()
                if not user:
                    raise MemdError(f"user '{owner_user_slug}' not found")
                if not user["active"]:
                    raise MemdError(f"user '{owner_user_slug}' is inactive")
                await conn.execute(
                    "INSERT INTO project_owners (key, owner_user_id, team_id) VALUES (%s, %s::uuid, NULL) "
                    "ON CONFLICT (key) DO UPDATE SET owner_user_id = EXCLUDED.owner_user_id, team_id = NULL",
                    (project_key, user["id"]),
                )
                return {
                    "project_key": project_key,
                    "owner_user_slug": owner_user_slug,
                    "team_slug": None,
                }
            assert team_slug is not None
            team = await (
                await conn.execute("SELECT id::text AS id FROM teams WHERE slug = %s", (team_slug,))
            ).fetchone()
            if not team:
                raise MemdError(f"team '{team_slug}' not found")
            await conn.execute(
                "INSERT INTO project_owners (key, owner_user_id, team_id) VALUES (%s, NULL, %s::uuid) "
                "ON CONFLICT (key) DO UPDATE SET owner_user_id = NULL, team_id = EXCLUDED.team_id",
                (project_key, team["id"]),
            )
            return {"project_key": project_key, "owner_user_slug": None, "team_slug": team_slug}

    async def get_team_projects(self, conn: Any = None) -> dict[str, str]:
        """Team that owns each project. Pass ``conn`` when already holding one: taking a second
        connection while every other caller does the same deadlocks the pool."""
        if conn is None:
            async with self.pool.connection() as own:
                return await self.get_team_projects(own)
        rows = await (
            await conn.execute(
                "SELECT po.key, tm.slug AS team_slug "
                "FROM project_owners po JOIN teams tm ON tm.id = po.team_id"
            )
        ).fetchall()
        return {r["key"]: r["team_slug"] for r in rows}
