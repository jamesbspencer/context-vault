"""memd business logic, shared by the MCP tools, the REST/RPC API and the hooks."""

from __future__ import annotations

import hashlib
import json
import logging
import re
from collections import Counter, deque
from datetime import datetime, timezone
from typing import Any

import anyio
import numpy as np
from mcp.server.mcpserver.exceptions import ToolError
from psycopg_pool import AsyncConnectionPool

from . import chunker, guard, inbox, ingest
from .config import Settings
from .embed import Embedder
from .search import CANDIDATES, SIM_WEIGHT, Hit, boost, rrf, scope_filter, tsquery_from

log = logging.getLogger(__name__)

TYPES = ("user", "feedback", "project", "reference")
_SCOPE = re.compile(r"^(global|project:[A-Za-z0-9._-]{1,200})$")
_LINK = re.compile(r"\[\[([A-Za-z0-9_ -]{1,100})\]\]")
CONTEXT_LIMIT = 9_000  # Claude Code caps hook additionalContext at 10,000 chars


class MemdError(ToolError):
    """A request memd refuses. As a ToolError, MCP passes its message to Claude (other
    exceptions reach the model only as a generic "Error executing tool")."""


def slugify(name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", name.strip().lower()).strip("-")
    if not slug:
        raise MemdError("name must contain letters or digits")
    return slug[:100]


def check_scope(scope: str) -> str:
    if not _SCOPE.match(scope or ""):
        raise MemdError("scope must be 'global' or 'project:<key>' (the key is in the memd session context)")
    return scope


def _vec(v: list[float]) -> np.ndarray:
    return np.asarray(v, dtype=np.float32)


def _hash(*parts: str) -> str:
    return hashlib.sha256("\x1f".join(parts).encode()).hexdigest()


def _iso(dt: datetime | None) -> str | None:
    return dt.isoformat() if dt else None


def _memory_out(row: dict[str, Any], body: bool = True) -> dict[str, Any]:
    out = {
        "name": row["name"],
        "scope": row["scope"],
        "type": row["type"],
        "description": row["description"],
        "status": row["status"],
        "updated_at": _iso(row["updated_at"]),
    }
    if body:
        out["body"] = row["body"]
        out["created_at"] = _iso(row["created_at"])
        out["source"] = row["source"]
    return out


_MEMORY_COLS = (
    "id, name, scope, type::text AS type, description, body, status::text AS status, source, "
    "created_at, updated_at, access_count, last_accessed_at"
)


class Memd:
    def __init__(self, settings: Settings, pool: AsyncConnectionPool, embedder: Embedder):
        self.s = settings
        self.pool = pool
        self.embedder = embedder

    # ── embeddings (CPU-bound: off the event loop) ─────────────────────────
    async def _embed_query(self, text: str) -> np.ndarray:
        return _vec(await anyio.to_thread.run_sync(self.embedder.query, text))

    async def _embed_passages(self, texts: list[str]) -> list[np.ndarray]:
        vecs = await anyio.to_thread.run_sync(self.embedder.passages, texts)
        return [_vec(v) for v in vecs]

    # ── memories ───────────────────────────────────────────────────────────
    async def _find(self, conn, name: str, scope: str | None) -> dict[str, Any]:
        name = slugify(name)
        if scope:
            check_scope(scope)
            cur = await conn.execute(
                f"SELECT {_MEMORY_COLS} FROM memories WHERE name = %s AND scope = %s", (name, scope)
            )
            row = await cur.fetchone()
            if not row:
                raise MemdError(f"no memory named '{name}' in scope {scope}")
            return row
        rows = await (
            await conn.execute(f"SELECT {_MEMORY_COLS} FROM memories WHERE name = %s ORDER BY scope", (name,))
        ).fetchall()
        if not rows:
            raise MemdError(f"no memory named '{name}'")
        if len(rows) > 1:
            scopes = ", ".join(r["scope"] for r in rows)
            raise MemdError(f"'{name}' exists in several scopes ({scopes}); pass scope")
        return rows[0]

    async def _relink(self, conn, mem_id, scope: str, body: str) -> None:
        await conn.execute("DELETE FROM links WHERE src_id = %s", (mem_id,))
        for target in {slugify(t) for t in _LINK.findall(body)}:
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

    async def _snapshot(self, conn, row: dict[str, Any], reason: str) -> None:
        snap = {k: row[k] for k in ("name", "scope", "type", "description", "body", "status", "source")}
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
    ) -> dict[str, Any]:
        name = slugify(name)
        check_scope(scope)
        if type not in TYPES:
            raise MemdError(f"type must be one of {', '.join(TYPES)}")
        description, body = description.strip(), body.strip()
        if not description or not body:
            raise MemdError("description and body are required")
        self._guard(name, description, body)
        [emb] = await self._embed_passages([f"{description}\n\n{body}"])
        async with self.pool.connection() as conn, conn.transaction():
            existing = await (
                await conn.execute("SELECT status::text AS status FROM memories WHERE name=%s AND scope=%s", (name, scope))
            ).fetchone()
            if existing:
                hint = "use memory_update" if existing["status"] != "archived" else "it is archived; use memory_update to revive it"
                raise MemdError(f"a memory named '{name}' already exists in {scope}; {hint}")
            if not force:
                sf, args = scope_filter(scope)
                dup = await (
                    await conn.execute(
                        f"SELECT name, scope, description, 1 - (embedding <=> %s) AS sim FROM memories "
                        f"WHERE status = 'active' AND {sf} ORDER BY embedding <=> %s LIMIT 1",
                        [emb, *args, emb],
                    )
                ).fetchone()
                if dup and dup["sim"] >= self.s.dedup_threshold:
                    return {
                        "status": "duplicate",
                        "similarity": round(float(dup["sim"]), 3),
                        "existing": {"name": dup["name"], "scope": dup["scope"], "description": dup["description"]},
                        "hint": "A very similar memory exists. Update it with memory_update, or pass force=true if this is genuinely different.",
                    }
            row = await (
                await conn.execute(
                    f"INSERT INTO memories (name, scope, type, description, body, source, content_hash, embedding, created_at, updated_at) "
                    f"VALUES (%s, %s, %s, %s, %s, %s, %s, %s, COALESCE(%s::timestamptz, now()), COALESCE(%s::timestamptz, now())) "
                    f"RETURNING {_MEMORY_COLS}",
                    (name, scope, type, description, body, source, _hash(description, body), emb, created_at, created_at),
                )
            ).fetchone()
            await self._relink(conn, row["id"], scope, body)
        return {"status": "saved", "memory": _memory_out(row, body=False)}

    async def get(self, name: str, scope: str | None = None) -> dict[str, Any]:
        async with self.pool.connection() as conn:
            row = await self._find(conn, name, scope)
            await conn.execute(
                "UPDATE memories SET access_count = access_count + 1, last_accessed_at = now() WHERE id = %s",
                (row["id"],),
            )
            out_links = await (
                await conn.execute(
                    "SELECT m.name, m.scope FROM links l JOIN memories m ON m.id = l.dst_id WHERE l.src_id = %s", (row["id"],)
                )
            ).fetchall()
            in_links = await (
                await conn.execute(
                    "SELECT m.name, m.scope FROM links l JOIN memories m ON m.id = l.src_id WHERE l.dst_id = %s", (row["id"],)
                )
            ).fetchall()
        out = _memory_out(row)
        out["links_to"] = [f"{r['scope']}/{r['name']}" for r in out_links]
        out["linked_from"] = [f"{r['scope']}/{r['name']}" for r in in_links]
        return out

    async def update(
        self,
        name: str,
        scope: str | None = None,
        description: str | None = None,
        body: str | None = None,
        type: str | None = None,
        status: str | None = None,
        reason: str = "update",
    ) -> dict[str, Any]:
        if type is not None and type not in TYPES:
            raise MemdError(f"type must be one of {', '.join(TYPES)}")
        if status is not None and status not in ("active", "archived", "pending_review"):
            raise MemdError("status must be active, archived or pending_review")
        async with self.pool.connection() as conn, conn.transaction():
            row = await self._find(conn, name, scope)
            new_desc = (description if description is not None else row["description"]).strip()
            new_body = (body if body is not None else row["body"]).strip()
            if not new_desc or not new_body:
                raise MemdError("description and body cannot be empty")
            self._guard(new_desc, new_body)
            await self._snapshot(conn, row, reason)
            [emb] = await self._embed_passages([f"{new_desc}\n\n{new_body}"])
            row = await (
                await conn.execute(
                    f"UPDATE memories SET description=%s, body=%s, type=COALESCE(%s::memory_type, type), "
                    f"status=COALESCE(%s::memory_status, status), content_hash=%s, embedding=%s, updated_at=now() "
                    f"WHERE id=%s RETURNING {_MEMORY_COLS}",
                    (new_desc, new_body, type, status, _hash(new_desc, new_body), emb, row["id"]),
                )
            ).fetchone()
            await self._relink(conn, row["id"], row["scope"], new_body)
        return {"status": "updated", "memory": _memory_out(row, body=False)}

    async def forget(self, name: str, reason: str, scope: str | None = None) -> dict[str, Any]:
        async with self.pool.connection() as conn, conn.transaction():
            row = await self._find(conn, name, scope)
            await self._snapshot(conn, row, f"forget: {reason}")
            await conn.execute("UPDATE memories SET status='archived', updated_at=now() WHERE id=%s", (row["id"],))
        return {"status": "archived", "name": row["name"], "scope": row["scope"]}

    async def list(
        self, scope: str | None = None, type: str | None = None, status: str = "active", exact_scope: bool = False
    ) -> list[dict[str, Any]]:
        conds, args = ["status = %s::memory_status"], [status]
        if scope:
            check_scope(scope)
            if exact_scope:
                conds.append("scope = %s")
                args.append(scope)
            else:
                sf, sargs = scope_filter(scope)
                conds.append(sf)
                args += sargs
        if type:
            conds.append("type = %s::memory_type")
            args.append(type)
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
        return await self.update(
            row["name"],
            row["scope"],
            description=snap["description"],
            body=snap["body"],
            type=snap["type"],
            status=snap["status"],
            reason=f"restore of version {version}",
        )

    # ── search ─────────────────────────────────────────────────────────────
    async def _candidates(self, conn, table: str, qvec, tsq: str, scope: str | None, extra: str, eargs: list):
        """Vector and FTS rankings (ID lists) for one table."""
        sf, sargs = scope_filter(scope, "d.scope" if table == "chunks" else "scope")
        if table == "memories":
            base = f"FROM memories WHERE status = 'active' AND {sf} {extra}"
            id_col = "id"
        else:
            base = f"FROM chunks c JOIN documents d ON d.id = c.document_id WHERE d.status = 'active' AND {sf} {extra}"
            id_col = "c.id"
        emb = "embedding" if table == "memories" else "c.embedding"
        tsv = "tsv" if table == "memories" else "c.tsv"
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
    ) -> list[Hit]:
        if scope:
            check_scope(scope)
        qvec = await self._embed_query(query)
        tsq = tsquery_from(query)
        hits: list[Hit] = []
        project_scope = scope if scope and scope != "global" else None
        async with self.pool.connection() as conn:
            if "memory" in kinds:
                extra, eargs = ("AND type = %s::memory_type", [type]) if type else ("", [])
                vec_ids, fts_ids = await self._candidates(conn, "memories", qvec, tsq, scope, extra, eargs)
                fused = rrf([vec_ids, fts_ids])
                if fused:
                    rows = await (
                        await conn.execute(
                            f"SELECT {_MEMORY_COLS}, 1 - (embedding <=> %s) AS sim FROM memories WHERE id = ANY(%s::uuid[])",
                            (qvec, list(fused)),
                        )
                    ).fetchall()
                    for r in rows:
                        hits.append(Hit("memory", str(r["id"]), boost("memory", fused[str(r["id"])], r, project_scope) + SIM_WEIGHT * float(r["sim"]), float(r["sim"]), r))
            if "doc" in kinds:
                vec_ids, fts_ids = await self._candidates(conn, "chunks", qvec, tsq, scope, "", [])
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
            if mem_ids:
                await conn.execute(
                    "UPDATE memories SET access_count = access_count + 1, last_accessed_at = now() WHERE id = ANY(%s::uuid[])",
                    (mem_ids,),
                )
        return hits

    @staticmethod
    def _hit_out(h: Hit, excerpt_chars: int = 400) -> dict[str, Any]:
        r = h.row
        if h.kind == "memory":
            return {
                "kind": "memory",
                "name": r["name"],
                "scope": r["scope"],
                "type": r["type"],
                "description": r["description"],
                "excerpt": r["body"][:excerpt_chars],
                "score": round(h.score, 5),
                "similarity": round(h.similarity, 3),
            }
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
        self, query: str, scope: str | None = None, type: str | None = None, k: int = 5, kinds: list[str] | None = None
    ) -> list[dict[str, Any]]:
        kinds_t = tuple(kinds or ("memory", "doc"))
        hits = await self._search(query, scope, kinds_t, max(1, min(k, 25)), type=type)
        return [self._hit_out(h) for h in hits]

    # ── hooks ──────────────────────────────────────────────────────────────
    async def hook_session_start(self, project_key: str | None, session_id: str | None = None) -> str:
        scope = f"project:{project_key}" if project_key else None
        if scope:
            check_scope(scope)
        async with self.pool.connection() as conn:
            await conn.execute("DELETE FROM session_injections WHERE injected_at < now() - interval '7 days'")
            glob = await (
                await conn.execute(
                    "SELECT name, type::text AS type, description FROM memories WHERE scope='global' AND status='active' "
                    "AND type IN ('user','feedback') ORDER BY type, updated_at DESC"
                )
            ).fetchall()
            proj = []
            if scope:
                proj = await (
                    await conn.execute(
                        "SELECT name, type::text AS type, description FROM memories WHERE scope=%s AND status='active' "
                        "ORDER BY type, updated_at DESC",
                        (scope,),
                    )
                ).fetchall()
            ndocs = (await (await conn.execute(
                "SELECT count(*) AS n FROM documents WHERE status='active' AND scope IN ('global', %s)", (scope or "global",)
            )).fetchone())["n"]
            pending = (await (await conn.execute("SELECT count(*) AS n FROM inbox WHERE reviewed_at IS NULL")).fetchone())["n"]
        lines = ["<memd-context>"]
        if scope:
            lines.append(f"memd scope for this project: {scope}  (pass it as `scope` when saving project memories)")
        else:
            lines.append("memd: no project scope for this directory; save memories with scope 'global'.")
        lines.append("Use the memd MCP tools (memory_search, memory_get, memory_save, …) for memory; do not write memory files.")
        if glob:
            lines.append("\nGlobal memories (user / feedback):")
            lines += [f"- [{r['type']}] {r['name']}: {r['description']}" for r in glob]
        if proj:
            lines.append(f"\nProject memories ({scope}):")
            lines += [f"- [{r['type']}] {r['name']}: {r['description']}" for r in proj]
        if ndocs:
            lines.append(f"\n{ndocs} ingested document(s) are searchable with doc_search.")
        if pending:
            lines.append(f"\n{pending} past session(s) await memory review: run /memd-consolidate when convenient.")
        lines.append("</memd-context>")
        text = "\n".join(lines)
        if len(text) > CONTEXT_LIMIT:
            text = text[: CONTEXT_LIMIT - 60] + "\n… (truncated; use memory_list)\n</memd-context>"
        return text

    async def hook_prompt(self, prompt: str, project_key: str | None, session_id: str | None) -> str:
        prompt = (prompt or "").strip()
        if len(prompt) < 15 or prompt.startswith("/"):
            return ""
        scope = f"project:{project_key}" if project_key else None
        exclude: set[str] = set()
        if session_id:
            async with self.pool.connection() as conn:
                rows = await (
                    await conn.execute("SELECT item_id::text AS id FROM session_injections WHERE session_id=%s", (session_id,))
                ).fetchall()
            exclude = {r["id"] for r in rows}
        hits = await self._search(
            prompt[:2000],
            scope,
            ("memory", "doc"),
            k=10,
            min_sim={"memory": self.s.hook_min_sim_memory, "doc": self.s.hook_min_sim_doc},
            exclude=exclude,
        )
        mems = [h for h in hits if h.kind == "memory"][:3]
        docs = [h for h in hits if h.kind == "doc"][:1]
        if not mems and not docs:
            return ""
        parts = ["<memd-recall>"]
        for h in mems:
            r = h.row
            body = r["body"] if len(r["body"]) <= 1200 else r["body"][:1200] + " …"
            parts.append(f"[{r['type']}] {r['name']} ({r['scope']}): {r['description']}\n{body}")
        for h in docs:
            r = h.row
            text = r["text"] if len(r["text"]) <= 2000 else r["text"][:2000] + " …"
            parts.append(ingest.wrap_untrusted(r["final_url"], r["title"], r["heading_path"], text))
        parts.append("</memd-recall>")
        if session_id:
            async with self.pool.connection() as conn:
                for h in mems + docs:
                    await conn.execute(
                        "INSERT INTO session_injections (session_id, item_id) VALUES (%s, %s) ON CONFLICT DO NOTHING",
                        (session_id, h.id),
                    )
        return "\n\n".join(parts)[:CONTEXT_LIMIT]

    # ── inbox ──────────────────────────────────────────────────────────────
    async def inbox_add(self, session_id: str, transcript_path: str, project_key: str | None = None) -> dict[str, Any]:
        if not session_id or not transcript_path:
            raise MemdError("session_id and transcript_path are required")
        async with self.pool.connection() as conn:
            await conn.execute(
                "INSERT INTO inbox (session_id, transcript_path, project_key) VALUES (%s, %s, %s) "
                "ON CONFLICT (session_id) DO UPDATE SET transcript_path = EXCLUDED.transcript_path, "
                "project_key = COALESCE(EXCLUDED.project_key, inbox.project_key), queued_at = now(), reviewed_at = NULL",
                (session_id, transcript_path, project_key),
            )
        return {"status": "queued", "session_id": session_id}

    async def inbox_review(self, limit: int = 2, max_chars: int = 30_000, min_chars: int = 1_500) -> dict[str, Any]:
        items: list[dict[str, Any]] = []
        skipped = 0
        async with self.pool.connection() as conn:
            rows = await (
                await conn.execute(
                    "SELECT session_id, transcript_path, project_key, queued_at FROM inbox "
                    "WHERE reviewed_at IS NULL ORDER BY queued_at LIMIT 50"
                )
            ).fetchall()
            for r in rows:
                if len(items) >= limit:
                    break
                try:
                    path = inbox.map_path(r["transcript_path"], self.s.host_transcripts_dir, self.s.transcripts_dir)
                    text = inbox.excerpt(path, max_chars)
                except (OSError, inbox.TranscriptPathError) as exc:
                    log.warning("inbox %s unreadable: %s", r["session_id"], exc)
                    text = ""
                if len(text) < min_chars:
                    await conn.execute("UPDATE inbox SET reviewed_at = now() WHERE session_id = %s", (r["session_id"],))
                    skipped += 1
                    continue
                items.append(
                    {
                        "session_id": r["session_id"],
                        "scope": f"project:{r['project_key']}" if r["project_key"] else "global",
                        "queued_at": _iso(r["queued_at"]),
                        "transcript": text,
                    }
                )
            remaining = (await (await conn.execute("SELECT count(*) AS n FROM inbox WHERE reviewed_at IS NULL")).fetchone())["n"]
        return {
            "sessions": items,
            "auto_skipped_short_sessions": skipped,
            "pending_after_these": max(0, remaining - len(items)),
            "next_step": "Extract durable user/feedback/project/reference facts, save or update them, then call memory_inbox_done with these session_ids.",
        }

    async def inbox_done(self, session_ids: list[str]) -> dict[str, Any]:
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "UPDATE inbox SET reviewed_at = now() WHERE session_id = ANY(%s) AND reviewed_at IS NULL", (session_ids,)
            )
        return {"status": "done", "marked": cur.rowcount}

    # ── documents ──────────────────────────────────────────────────────────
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
        root, links = await self._ingest_one(url, scope, tags, note, refresh, want_links=follow)
        if not follow:
            return root
        max_pages = self.s.crawl_max_pages if max_pages is None else max(0, min(int(max_pages), 500))
        depth = self.s.crawl_depth if depth is None else max(0, min(int(depth), 3))
        seen = {ingest.normalize_url(url), root["url"]}
        base = ingest.subpage_base(root["url"])
        # A section's landing page (e.g. /v2.15/rancher-manager) often links only to its
        # siblings (/v2.15/getting-started/...). With nothing below it, look one level up.
        if not any(self._is_candidate(link, base, seen) for link in links):
            up = ingest.parent_base(base)
            if up and any(self._is_candidate(link, up, seen) for link in links):
                base = up
        queue = deque((link, 1) for link in links) if depth else deque()
        counts: Counter[str] = Counter()
        pages: list[dict[str, Any]] = []
        failed: list[dict[str, str]] = []
        over_limit = 0
        while queue:
            link, level = queue.popleft()
            try:
                link = ingest.normalize_url(link)
            except ingest.IngestError:
                continue
            if link in seen or not ingest.is_subpage(link, base):
                continue
            seen.add(link)
            if len(pages) + len(failed) >= max_pages:
                over_limit += 1
                continue
            try:
                res, sub = await self._ingest_one(
                    link, scope, tags, None, refresh, parent_id=root["document_id"], want_links=level < depth
                )
            except MemdError as exc:
                failed.append({"url": link, "error": str(exc)[:300]})
                continue
            seen.add(res["url"])
            counts[res["status"]] += 1
            pages.append({"title": res["title"], "url": res["url"], "status": res["status"], "chunks": res["chunks"]})
            if level < depth:
                queue.extend((s, level + 1) for s in sub)
        root["subpages"] = {
            "under": base,
            "depth": depth,
            "limit": max_pages,
            "count": len(pages),
            "by_status": dict(counts),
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
                    "FROM documents d WHERE (url = %s OR final_url = %s) AND scope = %s LIMIT 1",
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
        final_url, title = fetched["final_url"], (fetched.get("title") or fetched["final_url"]).strip()[:500]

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
        async with self.pool.connection() as conn, conn.transaction():
            if existing:
                doc_id = existing["id"]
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
                    [(doc_id, i, c.heading_path, c.text, e) for i, (c, e) in enumerate(zip(chunks, embs))],
                )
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

    async def doc_search(self, query: str, scope: str | None = None, k: int = 5) -> list[dict[str, Any]]:
        hits = await self._search(query, scope, ("doc",), max(1, min(k, 25)))
        return [self._hit_out(h, 0) for h in hits]

    async def doc_get(self, document_id: str, chunks: list[int] | None = None) -> dict[str, Any]:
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
            q = "SELECT ord, heading_path, text FROM chunks WHERE document_id = %s"
            args: list[Any] = [doc["id"]]
            if chunks:
                q += " AND ord = ANY(%s)"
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
                    "(SELECT count(*) FROM inbox WHERE reviewed_at IS NULL) AS inbox_pending, "
                    "(SELECT max(version) FROM schema_migrations) AS schema"
                )
            ).fetchone()
        return dict(row)
