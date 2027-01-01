"""memd business logic, shared by the MCP tools, the REST/RPC API and the hooks."""

from __future__ import annotations

import logging
import math
from collections import Counter
from datetime import datetime
from functools import partial
from pathlib import Path
from typing import Any

import anyio
import httpx
import numpy as np
import psycopg
from psycopg_pool import AsyncConnectionPool

from . import chunker, documents, dream, guard, ingest, local_docs, repo_ingest, temporal, wiki_ingest
from .client import sanitize_source
from .config import Settings
from .embed import Embedder
from .errors import MemdError
from .policy import BOOTSTRAP_ADMIN, AccessPolicy, Principal, resolve_link_scopes
from .rerank import MAX_PASSAGE_CHARS, MAX_QUERY_CHARS, Reranker
from .search import SIM_WEIGHT, Hit, boost_detail, build_explain, rrf
from .store import MemdStore, PostgresStore
from .validation import (
    DOC_STATUSES,
    MAX_TAG_LEN,
    MAX_TAGS,
    MEMORY_STATUSES,
    TAG_MODES,
    TYPES,
    check_direction,
    check_scope,
    normalize_relations,
    normalize_tags,
    parse_timestamptz,
    slugify,
)
from .validation import check_bool as _check_bool
from .validation import check_uuid as _check_uuid
from .validation import clamp_int as _clamp_int
from .validation import combine_warnings as _combine_warnings
from .validation import iso as _iso
from .validation import memory_out as _memory_out
from .validation import parse_date_range as _parse_date_range
from .validation import past_expiry_warning as _past_expiry_warning
from .validation import tag_filter as _tag_filter

log = logging.getLogger(__name__)

CRAWL_CONCURRENCY = 4  # sub-pages fetched and embedded at once


def _vec(v: list[float]) -> np.ndarray:
    return np.asarray(v, dtype=np.float32)


class Memd:
    def __init__(
        self,
        settings: Settings,
        pool: AsyncConnectionPool,
        embedder: Embedder,
        store: MemdStore | None = None,
        principal: Principal | None = None,
        reranker: Reranker | None = None,
    ):
        self.s = settings
        self.pool = pool
        self.embedder = embedder
        self.reranker = reranker
        self.store: MemdStore = store if store is not None else PostgresStore(pool)
        self._key_memo: dict[tuple[str, tuple[str, ...]], tuple[float, str]] = {}
        self.principal: Principal = principal if principal is not None else BOOTSTRAP_ADMIN
        self.policy: AccessPolicy = AccessPolicy(self.principal)

    def with_principal(self, principal: Principal) -> Memd:
        """Return a lightweight bound view sharing pool/embedder/settings/store for one caller."""
        bound = object.__new__(Memd)
        bound.s = self.s
        bound.pool = self.pool
        bound.embedder = self.embedder
        bound.reranker = self.reranker
        bound.store = self.store
        bound._key_memo = self._key_memo
        bound.principal = principal
        bound.policy = AccessPolicy(principal)
        return bound

    async def whoami(self) -> dict[str, Any]:
        """Return the authenticated caller's non-secret Principal summary."""
        p = self.principal
        return {
            "user_id": p.user_id,
            "slug": p.slug,
            "instance_role": p.instance_role,
            "is_bootstrap": p.is_bootstrap,
            "read_only": p.read_only,
            "team_roles": dict(p.team_roles),
            "owned_projects": sorted(p.owned_projects),
            "team_projects": dict(p.team_projects),
        }

    async def _effective_link_scopes(self, scope: str) -> tuple[str, ...]:
        """Resolve link visibility scopes, loading team ownership for BOOTSTRAP_ADMIN."""
        if (
            self.principal.is_bootstrap
            and scope.startswith("project:")
            and not self.principal.team_projects
            and hasattr(self.store, "get_team_projects")
        ):
            team_projects = await self.store.get_team_projects()
            return resolve_link_scopes(scope, team_projects)
        return self.policy.link_scopes(scope)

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

    # ── memories ───────────────────────────────────────────────────────────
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
        self.policy.require_write(scope)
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
        saved = await self.store.save_memory(
            name=name,
            type=type,
            description=description,
            body=body,
            scope=scope,
            source=source,
            tags=norm_tags or [],
            expires_at=exp_dt,
            supersedes=supersedes,
            embedding=emb,
            chunk_pairs=chunk_pairs,
            created_at=created_dt,
            force=force,
            dedup_threshold=self.s.dedup_threshold,
            created_by=self.principal.user_id,
            link_scopes=await self._effective_link_scopes(scope),
        )
        if "duplicate" in saved:
            dup = saved["duplicate"]
            return {
                "status": "duplicate",
                "similarity": round(float(dup["sim"]), 3),
                "existing": {"name": dup["name"], "scope": dup["scope"], "description": dup["description"]},
                "hint": "A very similar memory exists. Update it with memd_update, or pass force=true if this is genuinely different.",
            }
        row = saved["memory"]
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

    async def get(
        self,
        name: str,
        scope: str | None = None,
        count_access: bool = True,
        as_of: str | None = None,
    ) -> dict[str, Any]:
        if scope is not None:
            self.policy.require_read(scope)
        if as_of is not None:
            as_of_dt = parse_timestamptz(as_of, "as_of")
            res = await self.store.get_memory_as_of(
                name,
                scope,
                as_of_dt,
                allowed_scopes=self.policy.visible_scopes(None),
                owner_user_slug=self.principal.slug,
            )
            out = _memory_out(res["memory"])
            out["links_to"] = []
            out["linked_from"] = []
            out["link_edges"] = []
            if res["supersedes"]:
                out["supersedes"] = res["supersedes"]
            if res["superseded_by"]:
                out["superseded_by"] = res["superseded_by"]
            out["as_of"] = res["as_of"]
            out["from_history"] = bool(res.get("from_history"))
            if res.get("version_id") is not None:
                out["version_id"] = res["version_id"]
                out["version_changed_at"] = res.get("version_changed_at")
            if res.get("expired_as_of"):
                out["expired_as_of"] = True
            return out
        res = await self.store.get_memory(
            name,
            scope,
            count_access=count_access,
            allowed_scopes=self.policy.visible_scopes(None),
            owner_user_slug=self.principal.slug,
        )
        out = _memory_out(res["memory"])
        out["links_to"] = res["links_to"]
        out["linked_from"] = res["linked_from"]
        out["link_edges"] = res.get("link_edges", [])
        if res["supersedes"]:
            out["supersedes"] = res["supersedes"]
        if res["superseded_by"]:
            out["superseded_by"] = res["superseded_by"]
        return out

    async def neighbors(
        self,
        name: str,
        scope: str | None = None,
        depth: int = 1,
        relations: list[str] | None = None,
        direction: str = "both",
        limit: int = 50,
    ) -> dict[str, Any]:
        """Traverse 1-2 hops of typed [[link]] relationships from a memory."""
        if scope is not None:
            check_scope(scope)
            self.policy.require_read(scope)
        if isinstance(depth, bool) or not isinstance(depth, int) or depth not in (1, 2):
            raise MemdError("depth must be 1 or 2")
        dir_val = check_direction(direction)
        norm_rels = normalize_relations(relations)
        lim = _clamp_int(limit, "limit", 1, 200)
        return await self.store.get_neighbors(
            name,
            scope,
            depth=depth,
            relations=norm_rels,
            direction=dir_val,
            limit=lim,
            allowed_scopes=self.policy.visible_scopes(None),
            owner_user_slug=self.principal.slug,
        )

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
        if scope is not None:
            self.policy.require_write(scope)
        allowed = self.policy.visible_scopes(scope)
        # Embed without holding a connection, then apply under a row lock. If the memory changed
        # meanwhile (a concurrent update), start over from the new version so no edit is lost.
        for _attempt in range(3):
            row = await self.store.find_memory(
                name,
                scope,
                allowed_scopes=allowed,
                owner_user_slug=self.principal.slug,
            )
            self.policy.require_write(row["scope"])
            new_desc = (description if description is not None else row["description"]).strip()
            new_body = (body if body is not None else row["body"]).strip()
            if not new_desc or not new_body:
                raise MemdError("description and body cannot be empty")
            self._guard(new_desc, new_body)
            emb, chunk_pairs = await self._prepare_memory_embeddings(new_desc, new_body)
            updated = await self.store.update_memory(
                name=row["name"],
                scope=row["scope"],
                expected_updated_at=row["updated_at"],
                description=new_desc,
                body=new_body,
                type=type,
                status=status,
                tags=norm_tags,
                expires_at=exp_dt,
                clear_expiry=clear_expiry,
                supersedes=supersedes,
                clear_supersedes=clear_supersedes,
                embedding=emb,
                chunk_pairs=chunk_pairs,
                reason=reason,
                updated_by=self.principal.user_id,
                link_scopes=await self._effective_link_scopes(row["scope"]),
            )
            if updated is None:
                continue
            out: dict[str, Any] = {"status": "updated", "memory": _memory_out(updated, body=False)}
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

    async def forget(self, name: str, reason: str, scope: str | None = None) -> dict[str, Any]:
        if not isinstance(reason, str):
            raise MemdError("reason must be a string")
        self._guard(reason)
        if scope is not None:
            self.policy.require_write(scope)
        allowed = self.policy.visible_scopes(scope)
        row = await self.store.find_memory(
            name,
            scope,
            allowed_scopes=allowed,
            owner_user_slug=self.principal.slug,
        )
        self.policy.require_write(row["scope"])
        res = await self.store.forget_memory(
            row["name"],
            reason,
            row["scope"],
            updated_by=self.principal.user_id,
        )
        return {"status": "archived", "name": res["name"], "scope": res["scope"]}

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
            self.policy.require_write(from_scope)
        if to_scope is not None:
            if not isinstance(to_scope, str):
                raise MemdError("to_scope must be a string")
            self.policy.require_write(to_scope)
        target_name: str | None = None
        if new_name is not None:
            if not isinstance(new_name, str):
                raise MemdError("new_name must be a string")
            target_name = slugify(new_name)
        self._guard(reason, to_scope or "", new_name or "", target_name or "")

        allowed = self.policy.visible_scopes(from_scope)
        src = await self.store.find_memory(
            source_name,
            from_scope,
            scope_param="from_scope",
            allowed_scopes=allowed,
            owner_user_slug=self.principal.slug,
        )
        dst_scope = to_scope if to_scope is not None else src["scope"]
        self.policy.require_move(src["scope"], dst_scope)

        moved = await self.store.move_memory(
            source_name=src["name"],
            reason=reason,
            from_scope=src["scope"],
            to_scope=to_scope,
            target_name=target_name,
            updated_by=self.principal.user_id,
            link_scopes=await self._effective_link_scopes(dst_scope),
            allowed_scopes=self.policy.visible_scopes(None),
            owner_user_slug=self.principal.slug,
        )
        result: dict[str, Any] = {
            "status": "moved",
            "from": moved["from"],
            "memory": _memory_out(moved["memory"], body=False),
        }
        if moved["affected_backlinks"]:
            result["affected_backlinks"] = moved["affected_backlinks"]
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
        if scope:
            check_scope(scope)
            self.policy.require_read(scope)
        if type is not None and type not in TYPES:
            raise MemdError(f"type must be one of {', '.join(TYPES)}")
        if tag_mode not in TAG_MODES:
            raise MemdError(f"tag_mode must be one of {', '.join(TAG_MODES)}")
        allowed = (
            frozenset({scope})
            if (scope and exact_scope)
            else (frozenset(await self._effective_link_scopes(scope)) if scope else self.policy.visible_scopes(None))
        )
        rows = await self.store.list_memories(
            scope=scope,
            type=type,
            status=status,
            exact_scope=exact_scope,
            tags=normalize_tags(tags),
            tag_mode=tag_mode,
            include_expired=include_expired,
            since_dt=since_dt,
            until_dt=until_dt,
            allowed_scopes=allowed,
            owner_user_slug=self.principal.slug,
        )
        return [_memory_out(r, body=False) for r in rows]

    async def history(self, name: str, scope: str | None = None) -> dict[str, Any]:
        allowed = self.policy.visible_scopes(scope)
        row, hist = await self.store.get_history(
            name,
            scope,
            allowed_scopes=allowed,
            owner_user_slug=self.principal.slug,
        )
        return {
            "current": _memory_out(row),
            "versions": [
                {"version": h["id"], "changed_at": _iso(h["changed_at"]), "reason": h["reason"], "snapshot": h["snapshot"]}
                for h in hist
            ],
        }

    async def restore(self, name: str, version: int, scope: str | None = None) -> dict[str, Any]:
        if scope is not None:
            self.policy.require_write(scope)
        data = await self.store.get_restore_snapshot(
            name,
            version,
            scope,
            allowed_scopes=self.policy.visible_scopes(None),
            owner_user_slug=self.principal.slug,
        )
        self.policy.require_write(data["scope"])
        snap = data["snapshot"]
        exp_arg: str | None = None
        if "expires_at" in snap:
            exp_arg = snap["expires_at"] if snap["expires_at"] is not None else ""
        return await self.update(
            data["name"],
            data["scope"],
            description=snap["description"],
            body=snap["body"],
            type=snap["type"],
            status=snap["status"],
            tags=snap.get("tags"),
            expires_at=exp_arg,
            supersedes=data["supersedes_ref"],
            reason=f"restore of version {version}",
        )

    # ── search ─────────────────────────────────────────────────────────────
    @staticmethod
    def _rerank_passage(h: Hit) -> str:
        r = h.row
        if h.kind == "memory":
            text = h.excerpt if h.excerpt is not None else (r.get("body") or "")
            raw = f"{r.get('description') or ''}\n\n{text}".strip()
        else:
            heading = r.get("heading_path") or ""
            title = r.get("title") or ""
            text = r.get("text") or ""
            raw = f"{title}\n{heading}\n\n{text}".strip()
        return raw[:MAX_PASSAGE_CHARS]

    async def _rerank_hits(self, query: str, hits: list[Hit], k: int) -> list[Hit]:
        assert self.reranker is not None
        if not hits or k <= 0:
            return []
        passages = [self._rerank_passage(h) for h in hits]
        scores = await anyio.to_thread.run_sync(self.reranker.score, query[:MAX_QUERY_CHARS], passages)
        if len(scores) != len(hits):
            raise MemdError("reranker returned mismatched score count")
        reranked: list[tuple[float, float, Hit]] = []
        for idx, (h, rscore) in enumerate(zip(hits, scores, strict=True), start=1):
            fused = h.score
            rf = float(rscore)
            if not math.isfinite(rf):
                raise MemdError("reranker returned non-finite score")
            explain = dict(h.explain) if h.explain is not None else {"fused_score": round(fused, 6)}
            explain["pre_rerank_rank"] = idx
            explain["rerank_score"] = round(rf, 6)
            h.explain = explain
            h.score = rf
            reranked.append((rf, fused, h))
        reranked.sort(key=lambda item: (item[0], item[1]), reverse=True)
        return [item[2] for item in reranked[:k]]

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
        rerank: bool = True,
    ) -> list[Hit]:
        """Hybrid search. Pass `conn` to run on a connection the caller already holds, `qvec`
        if the query is already embedded, `count_access=False` for automatic recall, and
        `rerank=False` to stay inside a tight latency budget (e.g. prompt hooks)."""
        if k <= 0:
            return []
        if scope:
            check_scope(scope)
            self.policy.require_read(scope)
        if type is not None and type not in TYPES:
            raise MemdError(f"type must be one of {', '.join(TYPES)}")
        _check_bool(include_expired, "include_expired")
        since_dt, until_dt = _parse_date_range(since, until)
        _tag_filter(tags, tag_mode, "tags")
        if qvec is None:
            qvec = await self._embed_query(query)
        allowed = frozenset(await self._effective_link_scopes(scope)) if scope else self.policy.visible_scopes(None)
        use_rerank = rerank and self.reranker is not None
        search_k = max(k, min(max(int(self.s.reranker_top_k), 1), 100)) if use_rerank else k
        hits = await self.store.hybrid_search(
            query=query,
            scope=scope,
            kinds=kinds,
            k=search_k,
            type=type,
            min_sim=min_sim,
            exclude=exclude,
            qvec=qvec,
            count_access=False if use_rerank else count_access,
            tags=tags,
            tag_mode=tag_mode,
            include_expired=include_expired,
            since_dt=since_dt,
            until_dt=until_dt,
            conn=conn,
            allowed_scopes=allowed,
            owner_user_slug=self.principal.slug,
            candidate_limit=search_k if use_rerank else None,
        )
        if not use_rerank:
            return hits
        hits = await self._rerank_hits(query, hits, k)
        if count_access:
            mem_ids = [h.id for h in hits if h.kind == "memory"]
            if mem_ids:
                await self.store.record_access(mem_ids, conn=conn)
        return hits

    @staticmethod
    def _hit_out(h: Hit, excerpt_chars: int = 400, *, explain: bool = False) -> dict[str, Any]:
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
            if r.get("as_of") is not None:
                out["as_of"] = r["as_of"]
                out["from_history"] = bool(r.get("from_history"))
            if r.get("superseded_by_as_of"):
                out["superseded_by_as_of"] = list(r["superseded_by_as_of"])
            if explain and h.explain is not None:
                out["explain"] = h.explain
            return out
        out = {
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
        if explain and h.explain is not None:
            out["explain"] = h.explain
        return out

    async def _search_as_of(
        self,
        *,
        query: str,
        as_of_dt: datetime,
        scope: str | None,
        k: int,
        type: str | None,
        tags: list[str] | None,
        tag_mode: str,
        include_expired: bool,
        since: str | None,
        until: str | None,
        rerank: bool = True,
    ) -> list[Hit]:
        if scope:
            check_scope(scope)
            self.policy.require_read(scope)
        if type is not None and type not in TYPES:
            raise MemdError(f"type must be one of {', '.join(TYPES)}")
        since_dt, until_dt = _parse_date_range(since, until)
        allowed = frozenset(await self._effective_link_scopes(scope)) if scope else self.policy.visible_scopes(None)
        rows = await self.store.list_memories_as_of(
            as_of=as_of_dt,
            scope=scope,
            type=type,
            tags=tags,
            tag_mode=tag_mode,
            include_expired=include_expired,
            since_dt=since_dt,
            until_dt=until_dt,
            allowed_scopes=allowed,
            owner_user_slug=self.principal.slug,
        )
        if not rows:
            return []

        qvec = await self._embed_query(query)
        q_list = [float(x) for x in qvec]
        q_norm = math.sqrt(sum(x * x for x in q_list))
        need_embed_idx: list[int] = []
        need_embed_texts: list[str] = []
        for idx, r in enumerate(rows):
            if r.get("embedding") is None:
                need_embed_idx.append(idx)
                need_embed_texts.append(f"{r['description']}\n\n{r['body']}")
        if need_embed_texts:
            embs = await self._embed_passages(need_embed_texts)
            for idx, emb in zip(need_embed_idx, embs, strict=True):
                rows[idx]["embedding"] = emb

        sims: dict[str, float] = {}
        lex_scores: dict[str, float] = {}
        by_id: dict[str, dict[str, Any]] = {}
        for r in rows:
            mid = str(r["id"])
            by_id[mid] = r
            ev_list = [float(x) for x in r["embedding"]]
            e_norm = math.sqrt(sum(x * x for x in ev_list))
            denom = q_norm * e_norm
            sims[mid] = sum(a * b for a, b in zip(q_list, ev_list, strict=True)) / denom if denom > 0 else 0.0
            lex_scores[mid] = temporal.keyword_score(query, r["name"], r["description"], r["body"])

        vec_ids = [mid for mid, _ in sorted(sims.items(), key=lambda x: (-x[1], x[0]))]
        fts_ids = [mid for mid, sc in sorted(lex_scores.items(), key=lambda x: (-x[1], x[0])) if sc > 0]
        vec_rank = {mid: idx for idx, mid in enumerate(vec_ids, start=1)}
        fts_rank = {mid: idx for idx, mid in enumerate(fts_ids, start=1)}
        fused = rrf([vec_ids, fts_ids]) if fts_ids else rrf([vec_ids])

        project_scope = scope if (scope and scope.startswith("project:")) else None
        as_of_iso = as_of_dt.isoformat()
        hits: list[Hit] = []
        for mid, rrf_score in fused.items():
            r = by_id[mid]
            sim = sims[mid]
            base = rrf_score + SIM_WEIGHT * max(sim, 0.0)
            score, boost_factor, breakdown = boost_detail(
                "memory",
                base,
                r,
                project_scope,
                now=as_of_dt,
            )
            r_out = dict(r)
            r_out["as_of"] = as_of_iso
            explain = build_explain(
                source="memory_as_of",
                vec_rank=vec_rank.get(mid),
                fts_rank=fts_rank.get(mid),
                rrf_score=rrf_score,
                similarity=sim,
                boost_factor=boost_factor,
                boosts=breakdown,
                fused_score=score,
            )
            hits.append(Hit("memory", mid, score, sim, r_out, excerpt=r["body"], explain=explain))

        hits.sort(key=lambda h: (-h.score, h.id))
        use_rerank = rerank and self.reranker is not None
        if use_rerank:
            search_k = max(k, min(max(int(self.s.reranker_top_k), 1), 100))
            return await self._rerank_hits(query, hits[:search_k], k)
        return hits[:k]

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
        explain: bool = False,
        as_of: str | None = None,
    ) -> list[dict[str, Any]]:
        norm_tags = normalize_tags(tags)
        _check_bool(include_expired, "include_expired")
        _check_bool(count_access, "count_access")
        _check_bool(explain, "explain")
        if tag_mode not in TAG_MODES:
            raise MemdError(f"tag_mode must be one of {', '.join(TAG_MODES)}")
        if as_of is not None:
            as_of_dt = parse_timestamptz(as_of, "as_of")
            if kinds is not None:
                if not isinstance(kinds, (list, tuple)) or not kinds or not all(isinstance(x, str) for x in kinds):
                    raise MemdError("kinds must be a non-empty list of 'memory' and/or 'doc'")
                if "doc" in kinds or not (set(kinds) <= {"memory"}):
                    raise MemdError("as_of is only supported for memories")
            hits = await self._search_as_of(
                query=query,
                as_of_dt=as_of_dt,
                scope=scope,
                k=_clamp_int(k, "k", 1, 25),
                type=type,
                tags=norm_tags,
                tag_mode=tag_mode,
                include_expired=include_expired,
                since=since,
                until=until,
            )
            return [self._hit_out(h, explain=explain) for h in hits]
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
        return [self._hit_out(h, explain=explain) for h in hits]

    # ── hooks ──────────────────────────────────────────────────────────────
    async def hook_session_start(
        self,
        project_key: str | None,
        session_id: str | None = None,
        repo_ids: list[str] | None = None,
        source: str | None = None,
        scope_unknown: bool = False,
    ) -> str:
        return await self.store.hook_session_start(
            self._key_memo,
            project_key,
            session_id=session_id,
            repo_ids=repo_ids,
            source=source,
            scope_unknown=scope_unknown,
            user_id=self.principal.user_id,
            allowed_scopes=self.policy.visible_scopes(None),
            owner_user_slug=self.principal.slug,
            read_only=self.principal.read_only,
        )

    async def hook_prompt(
        self,
        prompt: str,
        project_key: str | None,
        session_id: str | None,
        repo_ids: list[str] | None = None,
        scope_unknown: bool = False,
    ) -> str:
        return await self.store.hook_prompt(
            self._key_memo,
            self._embed_query,
            partial(self._search, rerank=False),
            self.s,
            prompt,
            project_key,
            session_id,
            repo_ids=repo_ids,
            scope_unknown=scope_unknown,
            user_id=self.principal.user_id,
            allowed_scopes=self.policy.visible_scopes(None),
            read_only=self.principal.read_only,
        )

    # ── inbox ──────────────────────────────────────────────────────────────
    async def inbox_add(
        self,
        session_id: str,
        transcript_path: str,
        project_key: str | None = None,
        repo_ids: list[str] | None = None,
        scope_unknown: bool = False,
    ) -> dict[str, Any]:
        self.policy.require_writable()
        return await self.store.inbox_add(
            self._key_memo,
            session_id,
            transcript_path,
            project_key=project_key,
            repo_ids=repo_ids,
            scope_unknown=scope_unknown,
            user_id=self.principal.user_id,
            user_slug=self.principal.slug,
            host_transcripts_dir=getattr(self.s, "host_transcripts_dir", ""),
        )

    async def inbox_review(
        self,
        limit: int = 2,
        max_chars: int = 30_000,
        min_chars: int = 1_500,
        retry_unreadable: bool = False,
        dismiss_unreadable: bool = False,
    ) -> dict[str, Any]:
        # inbox_review auto-skips short sessions and parks unreadable transcripts in DB.
        self.policy.require_writable()
        return await self.store.inbox_review(
            self.s,
            limit=limit,
            max_chars=max_chars,
            min_chars=min_chars,
            retry_unreadable=retry_unreadable,
            dismiss_unreadable=dismiss_unreadable,
            user_id=self.principal.user_id,
            user_slug=self.principal.slug,
        )

    async def inbox_done(self, session_ids: list[str]) -> dict[str, Any]:
        self.policy.require_writable()
        return await self.store.inbox_done(session_ids, user_id=self.principal.user_id)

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
        check_scope(scope)
        self.policy.require_write(scope)
        if follow:
            max_pages = _clamp_int(self.s.crawl_max_pages if max_pages is None else max_pages, "max_pages", 0, 500)
            depth = _clamp_int(self.s.crawl_depth if depth is None else depth, "depth", 0, 3)
        async with httpx.AsyncClient(timeout=60.0) as http_client:
            root, links = await self._ingest_one(
                url, scope, tags, note, refresh, want_links=follow, http_client=http_client
            )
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
                                link,
                                scope,
                                tags,
                                None,
                                refresh,
                                parent_id=root["document_id"],
                                want_links=want_links,
                                http_client=http_client,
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
                    if level < depth:
                        for s in sub:
                            norm = self._candidate_url(s, base, seen)
                            if norm is not None and norm not in reported:
                                level_links.append(norm)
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
    def _candidate_url(link: str, base: str, seen: set[str]) -> str | None:
        try:
            norm = ingest.normalize_url(link)
        except ingest.IngestError:
            return None
        if norm in seen or not ingest.is_subpage(norm, base):
            return None
        return norm

    @classmethod
    def _is_candidate(cls, link: str, base: str, seen: set[str]) -> bool:
        return cls._candidate_url(link, base, seen) is not None

    async def _index_document(
        self,
        *,
        existing: dict[str, Any] | None,
        url: str,
        final_url: str,
        raw_title: str,
        raw_text: str,
        content_type: str | None,
        scope: str,
        tags: list[str] | None,
        note: str | None,
        parent_id: str | None = None,
        etag: str | None = None,
        last_modified: str | None = None,
        links: list[str] | None = None,
        update_http_meta: bool = False,
        lookup_final_url: bool = False,
        empty_text_msg: str,
        empty_chunks_msg: str,
        chunk_limit_label: str,
        suggestion: str | None = None,
    ) -> dict[str, Any]:
        """Shared post-read ingest pipeline for web and local documents."""
        text, title, redactions, content_hash = await documents.prepare_and_hash(
            raw_title,
            raw_text,
            max_text_bytes=self.s.max_text_bytes,
            empty_text_msg=empty_text_msg,
        )
        if not existing and lookup_final_url:
            existing = await self.store.lookup_document_by_final_url(final_url, scope)
        if existing and existing["content_hash"] == content_hash:
            return await self.store.mark_document_unchanged(
                existing,
                title=title,
                final_url=final_url,
                tags=tags,
                note=note,
                etag=etag,
                last_modified=last_modified,
                links=links,
                update_http_meta=update_http_meta,
                updated_by=self.principal.user_id,
            )
        chunks = await documents.chunk_off_loop(
            text,
            max_chunks=self.s.max_chunks,
            empty_chunks_msg=empty_chunks_msg,
            chunk_limit_label=chunk_limit_label,
        )
        embs = await self._embed_passages([f"{c.heading_path}\n{c.text}" if c.heading_path else c.text for c in chunks])
        meta = (final_url, title, content_type or "", content_hash, etag, last_modified, text, redactions, links)
        try:
            doc_id, status = await self._store_document(
                existing, meta, url, scope, tags, note, parent_id, chunks, embs
            )
        except psycopg.errors.UniqueViolation:
            out = await self.store.handle_document_unique_violation(existing, final_url, title, scope, url)
            if out is None:
                raise
            return out
        return documents.build_ingested_response(
            status=status,
            doc_id=doc_id,
            title=title,
            final_url=final_url,
            content_type=content_type,
            chunks=chunks,
            redactions=redactions,
            suggestion=suggestion,
        )

    async def _ingest_one(
        self,
        url: str,
        scope: str,
        tags: list[str] | None,
        note: str | None,
        refresh: bool,
        parent_id: str | None = None,
        want_links: bool = False,
        http_client: httpx.AsyncClient | None = None,
    ) -> tuple[dict[str, Any], list[str]]:
        """Ingest a single page. Returns its result and the links found on it."""
        try:
            url = ingest.normalize_url(url)
        except ingest.IngestError as exc:
            raise MemdError(str(exc)) from exc
        check_scope(scope)
        existing = await self.store.lookup_existing_document(url, scope)
        # Pages ingested before links were recorded have NULL links: fetch them again
        # (unconditionally, since a 304 carries no links) when their links are needed.
        need_links = bool(
            want_links and existing and existing["links"] is None
            and existing["content_type"] in ("text/html", "application/xhtml+xml")
        )
        if existing and not refresh and existing["status"] == "active" and not need_links:
            return documents.build_exists_response(
                existing, refresh_hint="Already ingested. Pass refresh=true to re-fetch."
            ), existing["links"] or []
        conditional = existing and refresh and not need_links
        try:
            fetched = await ingest.fetch(
                self.s.fetch_url,
                url,
                etag=existing["etag"] if conditional else None,
                last_modified=existing["last_modified"] if conditional else None,
                client=http_client,
            )
        except ingest.IngestError as exc:
            raise MemdError(f"could not ingest {url}: {exc}") from exc

        if fetched.get("status") == "not_modified" and existing:
            out = await self.store.mark_document_unchanged(
                existing,
                title=existing["title"],
                final_url=existing["final_url"],
                tags=tags,
                note=note,
                updated_by=self.principal.user_id,
            )
            return out, existing["links"] or []

        links = [str(x) for x in (fetched.get("links") or [])][:1000]
        final_url = fetched["final_url"]
        out = await self._index_document(
            existing=existing,
            url=url,
            final_url=final_url,
            raw_title=fetched.get("title") or final_url,
            raw_text=fetched["text"],
            content_type=fetched.get("content_type"),
            scope=scope,
            tags=tags,
            note=note,
            parent_id=parent_id,
            etag=fetched.get("etag"),
            last_modified=fetched.get("last_modified"),
            links=links,
            update_http_meta=True,
            lookup_final_url=True,
            empty_text_msg="refused: no readable text was extracted from the page",
            empty_chunks_msg="refused: the page produced no indexable text",
            chunk_limit_label="page",
            suggestion="Offer to save a short `reference` memory (what the page covers and why it matters) that names this URL.",
        )
        return out, links

    async def _store_document(self, existing, meta, url, scope, tags, note, parent_id, chunks, embs):
        return await self.store.store_document(
            existing, meta, url, scope, tags, note, parent_id, chunks, embs, updated_by=self.principal.user_id
        )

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
        self.policy.require_write(scope)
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
        existing = await self.store.lookup_existing_document(local_uri, scope)
        if existing and not refresh and existing["status"] == "active":
            return documents.build_exists_response(
                existing, refresh_hint="Already ingested. Pass refresh=true to re-read."
            )

        try:
            raw_title, content_type, raw_text = await anyio.to_thread.run_sync(
                lambda: local_docs.read_local_file(
                    file_path, Path(self.s.docs_dir), self.s.max_text_bytes, rel_posix_path=rel_path
                )
            )
        except local_docs.LocalDocError as exc:
            raise MemdError(str(exc)) from None

        return await self._index_document(
            existing=existing,
            url=local_uri,
            final_url=local_uri,
            raw_title=raw_title,
            raw_text=raw_text,
            content_type=content_type,
            scope=scope,
            tags=tags,
            note=note,
            empty_text_msg="refused: no readable text was found in the file",
            empty_chunks_msg="refused: the file produced no indexable text",
            chunk_limit_label="file",
        )

    async def ingest_repo(
        self,
        path: str = "",
        scope: str = "global",
        tags: list[str] | None = None,
        note: str | None = None,
        refresh: bool = False,
        include_code: bool = False,
        include_history: bool = True,
        history_commits: int = 50,
        max_files: int | None = None,
    ) -> dict[str, Any]:
        """Ingest a repository directory and optional git history from `MEMD_DOCS_DIR` (`/docs:ro`).

        Files are strictly contained within `MEMD_DOCS_DIR` (traversal, dotfiles/dotdirs,
        symlinks, binaries, lockfiles, and `.gitignore` entries are skipped). High-signal
        docs (README, AGENTS, GLOSSARY, ADRs, `docs/*`) are prioritized first. Git history
        omits author emails and degrades gracefully when `git` is unavailable or the directory
        is not a git repository. All content is secret-redacted and wrapped as untrusted.
        """
        check_scope(scope)
        self.policy.require_write(scope)
        _check_bool(refresh, "refresh")
        _check_bool(include_code, "include_code")
        _check_bool(include_history, "include_history")
        tags, note = self._validate_doc_metadata(tags, note)
        n_commits = _clamp_int(history_commits, "history_commits", 1, 500)
        limit = _clamp_int(self.s.local_max_files if max_files is None else max_files, "max_files", 1, 500)

        try:
            target, rel_path = await anyio.to_thread.run_sync(
                local_docs.resolve_doc_path, path, self.s.docs_dir
            )
            is_dir = await anyio.to_thread.run_sync(target.is_dir)
        except local_docs.LocalDocError as exc:
            raise MemdError(str(exc)) from None
        except OSError as exc:
            raise MemdError(f"cannot access {path or '.'}: {exc.strerror or type(exc).__name__}") from None

        if not is_dir:
            raise MemdError(f"path must be a directory: {rel_path or '.'}")

        docs_root = Path(self.s.docs_dir)
        try:
            entries, skipped_over_limit = await anyio.to_thread.run_sync(
                lambda: repo_ingest.discover_repo_files(
                    target, docs_root, include_code=include_code, max_files=limit
                )
            )
        except (repo_ingest.RepoIngestError, local_docs.LocalDocError) as exc:
            raise MemdError(str(exc)) from None

        counts: Counter[str] = Counter()
        files: list[dict[str, Any]] = []
        failed: list[dict[str, str]] = []
        for fp, rel_to_root, rel_in_repo in entries:
            try:
                res = await self._ingest_repo_one(
                    fp, rel_path, rel_to_root, rel_in_repo, scope, tags, note, refresh, include_code
                )
            except MemdError as exc:
                failed.append({"path": rel_in_repo, "error": str(exc)[:300]})
                continue
            except Exception as exc:
                log.exception("repo file %s failed", rel_in_repo)
                failed.append({"path": rel_in_repo, "error": f"{str(exc) or type(exc).__name__}"[:300]})
                continue
            counts[res["status"]] += 1
            files.append({
                "document_id": res["document_id"],
                "path": rel_in_repo,
                "url": res["url"],
                "title": res["title"],
                "status": res["status"],
                "chunks": res["chunks"],
            })

        history_out: dict[str, Any] | None = None
        history_warning: str | None = None
        if include_history:
            hist_uri = repo_ingest.to_repo_uri(rel_path, "git-history")
            try:
                existing = await self.store.lookup_existing_document(hist_uri, scope)
                if existing and not refresh and existing["status"] == "active":
                    h_res = documents.build_exists_response(
                        existing, refresh_hint="Already ingested. Pass refresh=true to re-read."
                    )
                    history_out = {
                        "document_id": h_res["document_id"],
                        "url": hist_uri,
                        "status": h_res["status"],
                        "chunks": h_res["chunks"],
                    }
                else:
                    head_sha, h_title, h_text, commit_count = await anyio.to_thread.run_sync(
                        lambda: repo_ingest.read_git_history(
                            target,
                            rel_path,
                            max_commits=n_commits,
                            max_bytes=min(self.s.max_text_bytes, 200_000),
                        )
                    )
                    h_res = await self._index_document(
                        existing=existing,
                        url=hist_uri,
                        final_url=hist_uri,
                        raw_title=h_title,
                        raw_text=h_text,
                        content_type="text/markdown",
                        scope=scope,
                        tags=tags,
                        note=note,
                        empty_text_msg="refused: git history was empty",
                        empty_chunks_msg="refused: git history produced no indexable text",
                        chunk_limit_label="git history",
                    )
                    history_out = {
                        "document_id": h_res["document_id"],
                        "url": hist_uri,
                        "head": head_sha,
                        "commits": commit_count,
                        "status": h_res["status"],
                        "chunks": h_res["chunks"],
                    }
            except (repo_ingest.RepoIngestError, MemdError) as exc:
                history_warning = str(exc)[:300]
            except Exception as exc:
                log.exception("repo git history %s failed", hist_uri)
                history_warning = f"{str(exc) or type(exc).__name__}"[:300]

        result: dict[str, Any] = {
            "path": rel_path or ".",
            "include_code": include_code,
            "limit": limit,
            "count": len(files),
            "by_status": {k: v for k, v in counts.items() if v},
            "failed": failed,
            "skipped_over_limit": skipped_over_limit,
            "files": files,
        }
        if history_out is not None:
            result["history"] = history_out
        if history_warning is not None:
            result["history_warning"] = history_warning
        return result

    async def _ingest_repo_one(
        self,
        file_path: Path,
        repo_rel: str,
        rel_to_root: str,
        rel_in_repo: str,
        scope: str,
        tags: list[str] | None,
        note: str | None,
        refresh: bool,
        include_code: bool,
    ) -> dict[str, Any]:
        repo_uri = repo_ingest.to_repo_uri(repo_rel, rel_in_repo)
        existing = await self.store.lookup_existing_document(repo_uri, scope)
        if existing and not refresh and existing["status"] == "active":
            return documents.build_exists_response(
                existing, refresh_hint="Already ingested. Pass refresh=true to re-read."
            )

        try:
            raw_title, content_type, raw_text = await anyio.to_thread.run_sync(
                lambda: repo_ingest.read_repo_file(
                    file_path,
                    Path(self.s.docs_dir),
                    self.s.max_text_bytes,
                    rel_to_root=rel_to_root,
                    include_code=include_code,
                )
            )
        except repo_ingest.RepoIngestError as exc:
            raise MemdError(str(exc)) from None

        return await self._index_document(
            existing=existing,
            url=repo_uri,
            final_url=repo_uri,
            raw_title=raw_title,
            raw_text=raw_text,
            content_type=content_type,
            scope=scope,
            tags=tags,
            note=note,
            empty_text_msg="refused: no readable text was found in the file",
            empty_chunks_msg="refused: the file produced no indexable text",
            chunk_limit_label="file",
        )

    async def ingest_wiki(
        self,
        path: str = "",
        scope: str = "global",
        tags: list[str] | None = None,
        note: str | None = None,
        refresh: bool = False,
        max_files: int | None = None,
    ) -> dict[str, Any]:
        """Ingest a local wiki export directory (Markdown or HTML) from MEMD_DOCS_DIR."""
        check_scope(scope)
        self.policy.require_write(scope)
        _check_bool(refresh, "refresh")
        if not isinstance(path, str):
            raise MemdError("path must be a string")
        norm_tags, norm_note = self._validate_doc_metadata(tags, note)
        lim = (
            _clamp_int(max_files, "max_files", 1, 500)
            if max_files is not None
            else _clamp_int(getattr(self.s, "local_max_files", 100), "local_max_files", 1, 500)
        )
        try:
            def _discover():
                t, _r = local_docs.resolve_doc_path(path, self.s.docs_dir)
                dr = local_docs._validated_root(self.s.docs_dir)
                pgs, sk = wiki_ingest.discover_wiki_pages(dr, t, max_files=lim)
                return dr, pgs, sk

            docs_root, pages, skipped_count = await anyio.to_thread.run_sync(_discover)
        except (local_docs.LocalDocError, wiki_ingest.WikiIngestError) as exc:
            raise MemdError(str(exc)) from None

        if not pages:
            return {
                "scope": scope,
                "pages_found": 0,
                "ingested": 0,
                "unchanged": 0,
                "skipped_existing": 0,
                "skipped_limit_or_symlink": skipped_count,
                "results": [],
            }

        results: list[dict[str, Any]] = []
        ingested = 0
        unchanged = 0
        skipped_existing = 0
        for file_path, wiki_rel, page_rel in pages:
            try:
                uri = wiki_ingest.wiki_uri(wiki_rel, page_rel)
                existing = await self.store.lookup_existing_document(uri, scope)
                if existing and not refresh and existing["status"] == "active":
                    skipped_existing += 1
                    results.append(
                        documents.build_exists_response(
                            existing, refresh_hint="Already ingested. Pass refresh=true to re-read."
                        )
                    )
                    continue
                parsed = await anyio.to_thread.run_sync(
                    lambda fp=file_path, wr=wiki_rel, pr=page_rel: wiki_ingest.read_wiki_file(
                        fp, docs_root, self.s.max_text_bytes, wiki_rel=wr, page_rel=pr
                    )
                )
                # Filter untrusted frontmatter tags through guard.find and best-effort slugify.
                safe_page_tags: list[str] = []
                for raw_tag in parsed["page_tags"]:
                    if not isinstance(raw_tag, str) or guard.find(raw_tag):
                        continue
                    try:
                        norm_t = normalize_tags([raw_tag])
                    except MemdError:
                        continue
                    if norm_t:
                        safe_page_tags.extend(norm_t)
                combined_tags: list[str] = []
                seen_tags: set[str] = set()
                for t in [*(norm_tags or []), *safe_page_tags]:
                    if t not in seen_tags:
                        seen_tags.add(t)
                        combined_tags.append(t)
                    if len(combined_tags) >= MAX_TAGS:
                        break
                res = await self._index_document(
                    existing=existing,
                    url=parsed["uri"],
                    final_url=parsed["uri"],
                    raw_title=parsed["title"],
                    raw_text=parsed["text"],
                    content_type=parsed["content_type"],
                    scope=scope,
                    tags=combined_tags,
                    note=norm_note,
                    empty_text_msg="refused: no readable text was found in the wiki page",
                    empty_chunks_msg="refused: the wiki page produced no indexable text",
                    chunk_limit_label="wiki page",
                )
                safe_hierarchy, _ = guard.redact(chunker.clean(parsed["hierarchy"]))
                res["hierarchy"] = safe_hierarchy[:500]
                results.append(res)
                if res.get("status") in ("ingested", "updated"):
                    ingested += 1
                elif res.get("status") == "unchanged":
                    unchanged += 1
            except (wiki_ingest.WikiIngestError, MemdError) as exc:
                results.append({"uri": wiki_ingest.wiki_uri(wiki_rel, page_rel), "status": "error", "error": str(exc)})

        return {
            "scope": scope,
            "pages_found": len(pages),
            "ingested": ingested,
            "unchanged": unchanged,
            "skipped_existing": skipped_existing,
            "skipped_limit_or_symlink": skipped_count,
            "results": results,
        }

    async def doc_search(self, query: str, scope: str | None = None, k: int = 5) -> list[dict[str, Any]]:
        hits = await self._search(query, scope, ("doc",), _clamp_int(k, "k", 1, 25))
        return [self._hit_out(h, 0) for h in hits]

    async def doc_get(self, document_id: str, chunks: list[int] | None = None) -> dict[str, Any]:
        document_id = _check_uuid(document_id)
        if chunks is not None:
            if not isinstance(chunks, list) or not all(isinstance(c, int) and not isinstance(c, bool) for c in chunks):
                raise MemdError("chunks must be a list of integers")
        doc, rows = await self.store.get_document(document_id, chunks)
        if not self.policy.can_read(doc["scope"]):
            raise MemdError(f"no document {document_id}")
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
        if scope:
            check_scope(scope)
            self.policy.require_read(scope)
        norm_tag: str | None = None
        if tag is not None:
            if not isinstance(tag, str):
                raise MemdError("tag must be a string")
            if tag.strip():
                norm_tag = normalize_tags([tag])[0]
        allowed = frozenset(await self._effective_link_scopes(scope)) if scope else self.policy.visible_scopes(None)
        rows = await self.store.list_documents(
            scope=scope,
            tag=norm_tag,
            status=status,
            allowed_scopes=allowed,
            owner_user_slug=self.principal.slug,
        )
        return [
            {"document_id": str(r["id"]), "title": r["title"], "url": r["final_url"], "scope": r["scope"],
             "fetched_at": _iso(r["fetched_at"]), "tags": r["tags"], "chunks": r["nchunks"],
             "parent_id": str(r["parent_id"]) if r["parent_id"] else None}
            for r in rows
        ]

    async def doc_forget(self, document_id: str, include_subpages: bool = True) -> dict[str, Any]:
        document_id = _check_uuid(document_id)
        self.policy.require_writable()
        doc, _ = await self.store.get_document(document_id, chunks=[])
        if not self.policy.can_read(doc["scope"]):
            raise MemdError(f"no active document {document_id}")
        self.policy.require_write(doc["scope"])
        return await self.store.forget_document(
            document_id,
            include_subpages=include_subpages,
            expected_scope=doc["scope"],
            updated_by=self.principal.user_id,
        )

    async def stats(self) -> dict[str, Any]:
        return await self.store.get_stats(
            allowed_scopes=self.policy.visible_scopes(None),
            owner_user_slug=self.principal.slug,
            user_id=self.principal.user_id,
        )

    async def backfill_memory_chunks(self, scope: str | None = None) -> dict[str, Any]:
        """Populate `memory_chunks` for pre-existing oversized active memories that have none yet."""
        self.policy.require_writable()
        if scope is not None:
            if not isinstance(scope, str):
                raise MemdError("scope must be a string")
            check_scope(scope)
            self.policy.require_write(scope)
        allowed = frozenset({scope}) if scope else self.policy.visible_scopes(None)
        rows = [
            r
            for r in await self.store.list_active_for_backfill(
                scope,
                allowed_scopes=allowed,
                owner_user_slug=self.principal.slug,
            )
            if self.policy.can_write(r["scope"])
        ]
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
            if not await self.store.apply_memory_chunks(row["id"], row["updated_at"], emb, chunk_pairs):
                skipped_concurrent += 1
                continue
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
            self.policy.require_read(scope)
        try:
            threshold = dream.validate_similarity_threshold(similarity_threshold)
        except ValueError as exc:
            raise MemdError(str(exc)) from None
        max_pairs = _clamp_int(max_pairs, "max_pairs", 1, 100)
        stale_days = _clamp_int(stale_days, "stale_days", 1, 3650)
        expiring_soon_days = _clamp_int(expiring_soon_days, "expiring_soon_days", 1, 365)

        max_dist = max(0.0, 1.0 - threshold)
        # Widen fetch window so one query serves both duplicate_pairs and suggested_links (0.75-0.90).
        pair_max_dist = max(max_dist, 1.0 - dream.SUGGEST_LINK_MIN)
        pair_fetch_limit = max(max_pairs * 4, 100)
        allowed = frozenset(await self._effective_link_scopes(scope)) if scope else self.policy.visible_scopes(None)
        active_rows, pair_rows, stale_rows = await self.store.fetch_dream_snapshot(
            scope=scope,
            max_dist=pair_max_dist,
            max_pairs=pair_fetch_limit,
            stale_days=stale_days,
            allowed_scopes=allowed,
            owner_user_slug=self.principal.slug,
        )

        active_keys = {(r["scope"], r["name"]) for r in active_rows}
        link_scopes_fn = self.policy.link_scopes
        if self.principal.is_bootstrap and not self.principal.team_projects and hasattr(self.store, "get_team_projects"):
            tp = await self.store.get_team_projects()
            if tp:
                link_scopes_fn = lambda s: resolve_link_scopes(s, tp)  # noqa: E731
        broken_links, broken_total = dream.find_broken_links(
            active_rows, active_keys, limit=max_pairs, link_scopes_fn=link_scopes_fn
        )
        oversized_memories, oversized_total = dream.find_oversized_memories(active_rows, limit=max_pairs)
        expired_memories, expired_total, expiring_memories, expiring_total = dream.find_expiring_memories(
            active_rows, expiring_soon_days=expiring_soon_days, limit=max_pairs
        )
        dup_rows = [r for r in pair_rows if float(r["sim"]) >= threshold][:max_pairs]
        suggested_links, suggested_link_total = dream.find_suggested_links(
            pair_rows,
            active_rows,
            max_sim=min(dream.SUGGEST_LINK_MAX, threshold),
            link_scopes_fn=link_scopes_fn,
            limit=max_pairs,
        )
        stale_high_access, stale_high_access_total = dream.find_stale_high_access(
            active_rows, stale_days=stale_days, limit=max_pairs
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
                for r in dup_rows
            ],
            "suggested_links": suggested_links,
            "suggested_link_count": suggested_link_total,
            "broken_links": broken_links,
            "broken_link_count": broken_total,
            "oversized_memories": oversized_memories,
            "oversized_memory_count": oversized_total,
            "expired_memories": expired_memories,
            "expired_memory_count": expired_total,
            "expiring_memories": expiring_memories,
            "expiring_memory_count": expiring_total,
            "stale_high_access_memories": stale_high_access,
            "stale_high_access_count": stale_high_access_total,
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
                for r in stale_rows[:max_pairs]
            ],
        }

    # ── admin, team & token management (RPC / CLI) ─────────────────────────
    @staticmethod
    def _user_out(row: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": str(row["id"]),
            "slug": row["slug"],
            "display_name": row["display_name"],
            "role": row["role"],
            "active": bool(row["active"]),
            "created_at": _iso(row.get("created_at")),
        }

    @staticmethod
    def _team_out(row: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": str(row["id"]),
            "slug": row["slug"],
            "display_name": row["display_name"],
            "created_at": _iso(row.get("created_at")),
        }

    @staticmethod
    def _token_out(row: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": str(row["id"]),
            "user_id": str(row["user_id"]),
            "user_slug": row["user_slug"],
            "token_prefix": row["token_prefix"],
            "label": row["label"],
            "read_only": bool(row["read_only"]),
            "expires_at": _iso(row.get("expires_at")),
            "revoked_at": _iso(row.get("revoked_at")),
            "last_used_at": _iso(row.get("last_used_at")),
            "created_at": _iso(row.get("created_at")),
        }

    def _resolve_token_target(self, user_slug: str | None, action: str) -> str | None:
        if self.policy.is_admin:
            return user_slug
        if self.principal.slug is None:
            raise MemdError("forbidden: no user identity associated with token")
        if user_slug is not None and user_slug != self.principal.slug:
            raise MemdError(f"forbidden: non-admin users can only {action} their own tokens")
        return self.principal.slug

    async def user_create(
        self, slug: str, display_name: str = "", role: str = "member"
    ) -> dict[str, Any]:
        self.policy.require_writable()
        self.policy.require_admin("create users")
        row = await self.store.create_user(slug=slug, display_name=display_name, role=role)
        return self._user_out(row)

    async def user_list(self, include_inactive: bool = True) -> list[dict[str, Any]]:
        self.policy.require_admin("list users")
        _check_bool(include_inactive, "include_inactive")
        rows = await self.store.list_users(include_inactive=include_inactive)
        return [self._user_out(r) for r in rows]

    async def user_deactivate(self, user: str) -> dict[str, Any]:
        self.policy.require_writable()
        self.policy.require_admin("deactivate users")
        row = await self.store.deactivate_user(user)
        return self._user_out(row)

    async def team_create(self, slug: str, display_name: str = "") -> dict[str, Any]:
        self.policy.require_writable()
        self.policy.require_admin("create teams")
        row = await self.store.create_team(slug=slug, display_name=display_name)
        return self._team_out(row)

    async def team_list(self) -> list[dict[str, Any]]:
        self.policy.require_admin("list teams")
        rows = await self.store.list_teams()
        return [self._team_out(r) for r in rows]

    async def team_add_member(
        self, team_slug: str, user_slug: str, role: str = "viewer"
    ) -> dict[str, Any]:
        self.policy.require_team_owner_or_admin(team_slug)
        return await self.store.add_team_member(team_slug=team_slug, user_slug=user_slug, role=role)

    async def team_remove_member(self, team_slug: str, user_slug: str) -> dict[str, Any]:
        self.policy.require_team_owner_or_admin(team_slug)
        removed = await self.store.remove_team_member(team_slug=team_slug, user_slug=user_slug)
        return {"removed": removed, "team_slug": team_slug, "user_slug": user_slug}

    async def token_issue(
        self,
        user_slug: str,
        label: str = "",
        read_only: bool = False,
        expires_at: str | None = None,
    ) -> dict[str, Any]:
        self.policy.require_writable()
        self.policy.require_admin("issue API tokens")
        _check_bool(read_only, "read_only")
        exp_dt = parse_timestamptz(expires_at, "expires_at") if expires_at is not None else None
        raw_token, meta = await self.store.issue_token(
            user_slug=user_slug,
            label=label,
            read_only=read_only,
            expires_at=exp_dt,
        )
        return {"token": raw_token, "token_info": self._token_out(meta)}

    async def token_list(
        self, user_slug: str | None = None, include_revoked: bool = False
    ) -> list[dict[str, Any]]:
        _check_bool(include_revoked, "include_revoked")
        target = self._resolve_token_target(user_slug, "list")
        rows = await self.store.list_tokens(user_slug=target, include_revoked=include_revoked)
        return [self._token_out(r) for r in rows]

    async def token_revoke(
        self, token_id: str, user_slug: str | None = None
    ) -> dict[str, Any]:
        self.policy.require_writable()
        target = self._resolve_token_target(user_slug, "revoke")
        revoked = await self.store.revoke_token(token_id, user_slug=target)
        return {"revoked": revoked, "token_id": token_id}

    async def project_assign(
        self,
        project_key: str,
        owner_user_slug: str | None = None,
        team_slug: str | None = None,
    ) -> dict[str, Any]:
        self.policy.require_writable()
        self.policy.require_admin("assign project ownership")
        return await self.store.assign_project_owner(
            project_key=project_key,
            owner_user_slug=owner_user_slug,
            team_slug=team_slug,
        )
