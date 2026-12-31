"""Unified document-ingestion pipeline shared by web URL and local file adapters."""

from __future__ import annotations

import hashlib
from typing import Any

import anyio

from . import chunker, guard, ingest
from .errors import MemdError


async def lookup_existing(conn, uri: str, scope: str) -> dict[str, Any] | None:
    """Look up the newest (preferring active) document matching `uri` in `scope`."""
    return await (
        await conn.execute(
            "SELECT id, title, final_url, etag, last_modified, content_hash, content_type, links, "
            "status::text AS status, (SELECT count(*) FROM chunks c WHERE c.document_id = d.id) AS nchunks "
            "FROM documents d WHERE (url = %s OR final_url = %s) AND scope = %s "
            "ORDER BY (status = 'active') DESC, fetched_at DESC LIMIT 1",
            (uri, uri, scope),
        )
    ).fetchone()


async def prepare_and_hash(
    raw_title: str,
    raw_text: str,
    *,
    max_text_bytes: int,
    empty_text_msg: str,
) -> tuple[str, str, int, str]:
    """Clean, redact secrets, enforce byte limit/non-empty check, and SHA-256 hash off the event loop."""

    def _clean_redact() -> tuple[str, str, int, str]:
        cleaned_text, text_redactions = guard.redact(chunker.clean(raw_text))
        cleaned_title, title_redactions = guard.redact(chunker.clean(raw_title).strip())
        return cleaned_text, cleaned_title[:500], text_redactions + title_redactions, hashlib.sha256(cleaned_text.encode()).hexdigest()

    text, title, redactions, content_hash = await anyio.to_thread.run_sync(_clean_redact)
    if len(text.encode()) > max_text_bytes:
        raise MemdError(f"refused: extracted text is over {max_text_bytes:,} bytes")
    if not text.strip():
        raise MemdError(empty_text_msg)
    return text, title, redactions, content_hash


async def chunk_off_loop(
    text: str,
    *,
    max_chunks: int,
    empty_chunks_msg: str,
    chunk_limit_label: str,
) -> list[chunker.Chunk]:
    """Chunk markdown text off the event loop and enforce `max_chunks`."""
    chunks = await anyio.to_thread.run_sync(chunker.chunk_markdown, text)
    if not chunks:
        raise MemdError(empty_chunks_msg)
    if len(chunks) > max_chunks:
        raise MemdError(f"refused: the {chunk_limit_label} splits into {len(chunks)} chunks (limit {max_chunks})")
    return chunks


async def store_document(
    pool,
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
    """Insert or refresh a document row, snapshot previous version, and replace chunks atomically."""
    async with pool.connection() as conn, conn.transaction():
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
                "tags = CASE WHEN %s::text[] IS NULL THEN tags ELSE %s::text[] END, "
                "note = COALESCE(%s, note), updated_by=%s::uuid WHERE id=%s",
                (*meta, tags, tags, note, updated_by, doc_id),
            )
            status = "refreshed"
        else:
            doc_id = (
                await (
                    await conn.execute(
                        "INSERT INTO documents (final_url, title, content_type, content_hash, etag, last_modified, text, "
                        "redactions, links, url, scope, tags, note, parent_id, created_by, updated_by) "
                        "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::uuid,%s::uuid,%s::uuid) RETURNING id",
                        (*meta, url, scope, tags or [], note, parent_id, updated_by, updated_by),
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


async def lookup_by_final_url(conn, final_url: str, scope: str) -> dict[str, Any] | None:
    """Look up an existing document by its canonical `final_url` in `scope`."""
    return await (
        await conn.execute(
            "SELECT id, content_hash, status::text AS status, "
            "(SELECT count(*) FROM chunks c WHERE c.document_id = d.id) AS nchunks "
            "FROM documents d WHERE final_url = %s AND scope = %s",
            (final_url, scope),
        )
    ).fetchone()


async def mark_unchanged(
    conn,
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
    """Touch an unchanged document, restoring it if archived and applying any provided tags/note."""
    set_parts = [
        "title=%s",
        "fetched_at = now()",
        "status='active'",
        "tags = CASE WHEN %s::text[] IS NULL THEN d.tags ELSE %s::text[] END",
        "note = COALESCE(%s, d.note)",
        "updated_by = %s::uuid",
    ]
    params: list[Any] = [existing["id"], title, tags, tags, note, updated_by]
    if update_http_meta:
        set_parts.extend(["etag=%s", "last_modified=%s", "links=%s"])
        params.extend([etag, last_modified, links])
    row = await (
        await conn.execute(
            "WITH prev AS (SELECT id, status::text AS old_status FROM documents WHERE id = %s FOR UPDATE) "
            f"UPDATE documents d SET {', '.join(set_parts)} FROM prev WHERE d.id = prev.id "
            "RETURNING prev.old_status",
            tuple(params),
        )
    ).fetchone()
    if not row:
        raise MemdError(f"document {existing['id']} no longer exists")
    was_archived = row["old_status"] == "archived"
    out: dict[str, Any] = {
        "status": "restored" if was_archived else "unchanged",
        "document_id": str(existing["id"]),
        "title": title,
        "url": final_url,
        "chunks": existing["nchunks"],
    }
    if was_archived:
        out["hint"] = "Previously archived; restored to active."
    return out


async def handle_unique_violation(
    pool,
    existing: dict[str, Any] | None,
    final_url: str,
    title: str,
    scope: str,
    url: str,
) -> dict[str, Any] | None:
    """Resolve a concurrent UniqueViolation on `(final_url, scope)`.

    Returns `None` when no conflicting row is found so the caller can bare `raise`
    and preserve the original exception context/SQLSTATE.
    """
    archived_old = False
    async with pool.connection() as conn:
        other = await (
            await conn.execute(
                "SELECT id, title, status::text AS status, "
                "(SELECT count(*) FROM chunks c WHERE c.document_id = d.id) AS nchunks "
                "FROM documents d WHERE final_url = %s AND scope = %s",
                (final_url, scope),
            )
        ).fetchone()
        if not other:
            return None
        redirected = bool(existing and existing["id"] != other["id"])
        if redirected:
            # The old copy is superseded: archive it so search and recall don't serve its
            # stale chunks, and so the next ingest of its URL lands on the other document.
            cur = await conn.execute("UPDATE documents SET status='archived' WHERE id = %s", (existing["id"],))
            archived_old = bool(getattr(cur, "rowcount", 0))
    if redirected:
        hint = f"{url} now resolves to {final_url}, which is ingested as this document"
        if archived_old:
            hint += "; the old copy was archived."
        else:
            hint += "; the old copy was no longer present."
        if other.get("status") == "archived":
            hint += " Note: the target document is currently archived."
        return {
            "status": "redirected",
            "document_id": str(other["id"]),
            "title": title,
            "url": final_url,
            "chunks": other["nchunks"],
            "hint": hint,
        }
    return {
        "status": "exists" if existing is None else "unchanged",
        "document_id": str(other["id"]),
        "title": other["title"],
        "url": final_url,
        "chunks": other["nchunks"],
    }


def build_exists_response(existing: dict[str, Any], *, refresh_hint: str) -> dict[str, Any]:
    """Build the standardized response when an active document is already ingested."""
    return {
        "status": "exists",
        "document_id": str(existing["id"]),
        "title": existing["title"],
        "url": existing["final_url"],
        "chunks": existing["nchunks"],
        "hint": refresh_hint,
    }


def build_ingested_response(
    *,
    status: str,
    doc_id: Any,
    title: str,
    final_url: str,
    content_type: str | None,
    chunks: list[chunker.Chunk],
    redactions: int,
    suggestion: str | None = None,
) -> dict[str, Any]:
    """Build the standardized ingest response with untrusted-content wrapping."""
    out: dict[str, Any] = {
        "status": status,
        "document_id": str(doc_id),
        "title": title,
        "url": final_url,
        "content_type": content_type,
        "chunks": len(chunks),
        "redactions": redactions,
        "excerpt": ingest.wrap_untrusted(final_url, title, chunks[0].heading_path, chunks[0].text[:400]),
    }
    if suggestion:
        out["suggestion"] = suggestion
    return out
