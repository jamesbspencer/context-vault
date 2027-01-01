"""Lifecycle hook recall/context and transcript inbox workflows for memd."""

from __future__ import annotations

import logging
import os
import re
import time
from typing import Any

import anyio

from . import inbox, ingest
from .errors import MemdError
from .search import Hit, scope_allow_sql
from .validation import check_scope, clamp_int, iso, not_expired_sql

log = logging.getLogger(__name__)

PROMPT_MAX_CHARS = 2000  # of a prompt embedded for recall; hooks/memd_hook.py sends no more
RECALL_DOC_CHARS = 2000  # of a document chunk shown in recall
KEY_MEMO_TTL = 60.0  # seconds; lets hand edits of project_keys take effect without a restart
CONTEXT_LIMIT = 9_000  # Claude Code caps hook additionalContext at 10,000 chars
DESCRIPTION_LIMIT = 300  # per memory in the session-start lists
_REPO_ID = re.compile(r"^[0-9a-f]{16,64}$")


def _owner_sql(user_id: str | None, col: str = "user_id") -> tuple[str, list[Any]]:
    if user_id is None:
        return f"{col} IS NULL", []
    return f"{col} = %s::uuid", [user_id]


async def inbox_counts(conn, *, user_id: str | None = None) -> dict[str, int]:
    """Sessions awaiting review: `pending` (readable or not yet tried) and `unreadable` (parked)."""
    own_sql, own_args = _owner_sql(user_id)
    return await (
        await conn.execute(
            "SELECT count(*) FILTER (WHERE unreadable_at IS NULL) AS pending, "
            f"count(*) FILTER (WHERE unreadable_at IS NOT NULL) AS unreadable FROM inbox WHERE reviewed_at IS NULL AND {own_sql}",
            own_args,
        )
    ).fetchone()


async def resolve_key(
    conn,
    memo_cache: dict[tuple[str, tuple[str, ...]], tuple[float, str]],
    project_key: str | None,
    repo_ids: list[str] | None,
    *,
    allow_register: bool = True,
) -> str | None:
    """Map the hook's directory-name key to a key unique to the repository.

    repo_ids identify one repository (hashes of its origin URL and its path). A key whose
    registry rows match any of them is that repository's, and ids not yet registered are
    added to it, so a changed remote or a moved checkout keeps its key. Otherwise the first
    repository registered under a name keeps the plain name, and another repository with
    the same name gets `<name>-<first 8 chars of its first id>` (hook_session_start tells
    the user). Without repo_ids (`git config memd.key`), the key is used as given.
    When ``allow_register`` is False (read-only tokens), only existing mappings are read.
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
    memo = memo_cache.get(memo_key)
    if memo and time.monotonic() - memo[0] < KEY_MEMO_TTL:  # saves the registry round trip per prompt
        return memo[1]
    if not allow_register:
        known = await (
            await conn.execute("SELECT repo_id, key FROM project_keys WHERE repo_id = ANY(%s)", (repo_ids,))
        ).fetchall()
        by_id = {r["repo_id"]: r["key"] for r in known}
        key = next((by_id[r] for r in repo_ids if r in by_id), None)
        return key if key is not None else project_key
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
    if len(memo_cache) > 2000:
        memo_cache.clear()
    memo_cache[memo_key] = (time.monotonic(), key)
    return key


async def key_note(conn, requested: str | None, key: str | None) -> str | None:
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
    pool,
    memo_cache: dict[tuple[str, tuple[str, ...]], tuple[float, str]],
    project_key: str | None,
    session_id: str | None = None,
    repo_ids: list[str] | None = None,
    source: str | None = None,
    scope_unknown: bool = False,
    *,
    user_id: str | None = None,
    allowed_scopes: frozenset[str] | None = None,
    owner_user_slug: str | None = None,
    read_only: bool = False,
) -> str:
    async with pool.connection() as conn:
        requested = project_key
        project_key = await resolve_key(conn, memo_cache, project_key, repo_ids, allow_register=not read_only)
        scope = f"project:{project_key}" if project_key else None
        scope_allowed = scope is not None and (allowed_scopes is None or scope in allowed_scopes)
        note = await key_note(conn, requested, project_key) if (repo_ids and scope_allowed) else None
        own_sql, own_args = _owner_sql(user_id)
        if session_id and not read_only:
            await conn.execute(
                f"DELETE FROM session_injections WHERE injected_at < now() - interval '7 days' AND {own_sql}",
                own_args,
            )
            if source in ("compact", "clear"):
                # The earlier recall injections are gone from the model's context, so let
                # hook_prompt offer them again.
                await conn.execute(
                    f"DELETE FROM session_injections WHERE session_id=%s AND {own_sql}",
                    [session_id, *own_args],
                )
        glob = await (
            await conn.execute(
                f"SELECT name, type::text AS type, description FROM memories WHERE scope='global' AND status='active' "
                f"AND {not_expired_sql()} AND type IN ('user','feedback') ORDER BY type, updated_at DESC"
            )
        ).fetchall()
        proj = []
        if scope and scope_allowed:
            proj = await (
                await conn.execute(
                    f"SELECT name, type::text AS type, description FROM memories WHERE scope=%s AND status='active' "
                    f"AND {not_expired_sql()} ORDER BY type, updated_at DESC",
                    (scope,),
                )
            ).fetchall()
        doc_scope = scope if scope_allowed else "global"
        doc_allow_sql, doc_allow_args = scope_allow_sql(
            allowed_scopes, "scope", owner_user_slug=owner_user_slug
        )
        ndocs = (
            await (
                await conn.execute(
                    f"SELECT count(*) AS n FROM documents WHERE status='active' AND scope IN ('global', %s) AND {doc_allow_sql}",
                    [doc_scope, *doc_allow_args],
                )
            ).fetchone()
        )["n"]
        counts = await inbox_counts(conn, user_id=user_id)
    lines = ["<memd-context>"]
    if scope and scope_allowed:
        lines.append(f"memd scope for this project: {scope}  (pass it as `scope` when saving project memories)")
    elif scope_unknown:
        lines.append(
            "memd couldn't determine this project's scope (git was too slow to answer). Search without a scope, "
            "and ask the user which scope to use before saving project memories."
        )
    else:
        lines.append("memd: no project scope for this directory; save memories with scope 'global'.")
    if note:
        lines.append(f"Note for the user: {note}")
    lines.append("Use the memd MCP tools (memd_search, memd_get, memd_save, …) for memory; do not write memory files.")
    if ndocs:
        lines.append(f"\n{ndocs} ingested document(s) are searchable with memd_doc_search.")
    if counts["pending"]:
        lines.append(f"\n{counts['pending']} past session(s) await memory review: run /mcp__memd__daydream when convenient.")
    if counts["unreadable"]:
        lines.append(
            f"\n{counts['unreadable']} queued session transcript(s) could not be read (memd_review_inbox shows "
            "why); tell the user, since it usually means the transcripts mount is misconfigured."
        )
    closing = "\n</memd-context>"
    head = "\n".join(lines)
    proj_text = _memory_list(f"Project memories ({scope}):", proj)
    glob_text = _memory_list("Global memories (user / feedback):", glob)
    # Project memories go first, but a third of the room stays reserved for global ones: only
    # admins write those, so a project's writers must not be able to push them out.
    room = CONTEXT_LIMIT - len(head) - len(closing)
    proj_text = _fit(proj_text, room - min(len(glob_text), room // 3))
    return head + proj_text + _fit(glob_text, room - len(proj_text)) + closing


def _memory_list(title: str, rows: list[dict[str, Any]]) -> str:
    """One line per memory, or "" when there are none."""
    if not rows:
        return ""
    lines = []
    for r in rows:
        desc = r["description"]
        if len(desc) > DESCRIPTION_LIMIT:
            desc = desc[: DESCRIPTION_LIMIT - 1] + "…"
        lines.append(f"- [{r['type']}] {r['name']}: {desc}")
    return f"\n\n{title}\n" + "\n".join(lines)


def _fit(text: str, room: int) -> str:
    """Cut `text` at a line end to fit in `room`, with a note; "" if not even the note fits."""
    if len(text) <= room:
        return text
    note = "\n… (truncated; use memd_list)"
    if room < len(note):
        return ""
    cut = text.rfind("\n", 0, room - len(note) + 1)
    return text[: max(cut, 0)] + note


async def hook_prompt(
    pool,
    memo_cache: dict[tuple[str, tuple[str, ...]], tuple[float, str]],
    embed_query,
    search_fn,
    settings,
    prompt: str,
    project_key: str | None,
    session_id: str | None,
    repo_ids: list[str] | None = None,
    scope_unknown: bool = False,
    *,
    user_id: str | None = None,
    allowed_scopes: frozenset[str] | None = None,
    read_only: bool = False,
) -> str:
    prompt = (prompt or "").strip()
    # hooks/memd_hook.py applies the same rule (MIN_PROMPT_CHARS) before calling: keep in step.
    if len(prompt) < 15 or prompt.startswith("/"):
        return ""
    # Embed before taking a connection, then do everything on one connection.
    prompt = prompt[:PROMPT_MAX_CHARS]
    qvec = await embed_query(prompt)
    async with pool.connection() as conn:
        project_key = await resolve_key(conn, memo_cache, project_key, repo_ids, allow_register=not read_only)
        exclude: set[str] = set()
        own_sql, own_args = _owner_sql(user_id)
        if session_id:
            rows = await (
                await conn.execute(
                    f"SELECT item_id::text AS id FROM session_injections WHERE session_id=%s AND {own_sql}",
                    [session_id, *own_args],
                )
            ).fetchall()
            exclude = {r["id"] for r in rows}
        # No key normally means "not in a project" (search everything); when the hook couldn't
        # tell, stay in global scope so another repository's project memories don't leak in.
        cand_scope = f"project:{project_key}" if project_key else None
        if cand_scope and allowed_scopes is not None and cand_scope not in allowed_scopes:
            scope: str | None = "global"
        else:
            scope = cand_scope if cand_scope else ("global" if scope_unknown else None)
        hits = await search_fn(
            prompt,
            scope,
            ("memory", "doc"),
            k=10,
            min_sim={"memory": settings.hook_min_sim_memory, "doc": settings.hook_min_sim_doc},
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
        if session_id and not read_only:
            async with conn.cursor() as cur:
                await cur.executemany(
                    "INSERT INTO session_injections (session_id, item_id, user_id) VALUES (%s, %s, %s::uuid) "
                    "ON CONFLICT (session_id, item_id, COALESCE(user_id, '00000000-0000-0000-0000-000000000000'::uuid)) DO NOTHING",
                    [(session_id, h.id, user_id) for h in shown],
                )
    return "\n\n".join(parts)


async def inbox_add(
    pool,
    memo_cache: dict[tuple[str, tuple[str, ...]], tuple[float, str]],
    session_id: str,
    transcript_path: str,
    project_key: str | None = None,
    repo_ids: list[str] | None = None,
    scope_unknown: bool = False,
    *,
    user_id: str | None = None,
    user_slug: str | None = None,
    host_transcripts_dir: str = "",
) -> dict[str, Any]:
    if not session_id or not transcript_path:
        raise MemdError("session_id and transcript_path are required")
    if not transcript_path.startswith("/"):
        raise MemdError("transcript_path must be an absolute path")
    if user_id is not None and host_transcripts_dir:
        if not user_slug:
            raise MemdError("forbidden: user_slug required for multi-user transcript access")
        if not os.path.isabs(host_transcripts_dir):
            raise MemdError("MEMD_HOST_TRANSCRIPTS_DIR must be an absolute path")
        user_root = os.path.normpath(os.path.join(host_transcripts_dir, user_slug))
        norm = os.path.normpath(transcript_path)
        if os.path.commonpath([norm, user_root]) != user_root:
            raise MemdError(f"forbidden: transcript_path must be inside {user_root}")
    async with pool.connection() as conn:
        project_key = await resolve_key(conn, memo_cache, project_key, repo_ids)
        await conn.execute(
            "INSERT INTO inbox (session_id, transcript_path, project_key, scope_unknown, user_id) "
            "VALUES (%s, %s, %s, %s, %s::uuid) "
            "ON CONFLICT (session_id, COALESCE(user_id, '00000000-0000-0000-0000-000000000000'::uuid)) "
            "DO UPDATE SET transcript_path = EXCLUDED.transcript_path, "
            "project_key = COALESCE(EXCLUDED.project_key, inbox.project_key), "
            "scope_unknown = (EXCLUDED.project_key IS NULL AND (EXCLUDED.scope_unknown OR inbox.scope_unknown)), "
            "queued_at = now(), reviewed_at = NULL, unreadable_at = NULL, last_error = NULL",
            (session_id, transcript_path, project_key, bool(scope_unknown and not project_key), user_id),
        )
    return {"status": "queued", "session_id": session_id}


def read_transcript(settings, transcript_path: str, max_chars: int, *, user_slug: str | None = None) -> str:
    """Blocking (path resolution and file reads): call through a worker thread."""
    path = inbox.map_path(transcript_path, settings.host_transcripts_dir, settings.transcripts_dir, user_slug=user_slug)
    return inbox.excerpt(path, max_chars)


async def inbox_review(
    pool,
    settings,
    limit: int = 2,
    max_chars: int = 30_000,
    min_chars: int = 1_500,
    retry_unreadable: bool = False,
    dismiss_unreadable: bool = False,
    *,
    user_id: str | None = None,
    user_slug: str | None = None,
) -> dict[str, Any]:
    limit = clamp_int(limit, "limit", 1, 5)
    max_chars = clamp_int(max_chars, "max_chars", 1, 500_000)
    min_chars = clamp_int(min_chars, "min_chars", 0)
    if max_chars < min_chars:
        raise MemdError("max_chars must be >= min_chars")
    items: list[dict[str, Any]] = []
    skipped = 0
    own_sql, own_args = _owner_sql(user_id)
    async with pool.connection() as conn:
        if dismiss_unreadable:
            await conn.execute(
                f"UPDATE inbox SET reviewed_at = now() WHERE reviewed_at IS NULL AND unreadable_at IS NOT NULL AND {own_sql}",
                own_args,
            )
        elif retry_unreadable:
            await conn.execute(
                f"UPDATE inbox SET unreadable_at = NULL, last_error = NULL WHERE reviewed_at IS NULL AND unreadable_at IS NOT NULL AND {own_sql}",
                own_args,
            )
        # Keep going through batches until `limit` sessions are found or the inbox runs out:
        # a batch made only of short or unreadable sessions must not end daydream's phase 1.
        while len(items) < limit:
            rows = await (
                await conn.execute(
                    "SELECT session_id, transcript_path, project_key, scope_unknown, queued_at FROM inbox "
                    f"WHERE reviewed_at IS NULL AND unreadable_at IS NULL AND {own_sql} AND NOT (session_id = ANY(%s)) "
                    "ORDER BY queued_at LIMIT 50",
                    [*own_args, [i["session_id"] for i in items]],
                )
            ).fetchall()
            if not rows:
                break
            for r in rows:
                if len(items) >= limit:
                    break
                try:
                    text = await anyio.to_thread.run_sync(
                        lambda tp=r["transcript_path"]: read_transcript(
                            settings, tp, max_chars, user_slug=user_slug if user_id is not None else None
                        )
                    )
                except Exception as exc:  # one odd transcript must not block the rest of the queue
                    # Never drop a session on a guess: a missing file may be pruned or may be a
                    # wrong mount or MEMD_HOST_TRANSCRIPTS_DIR. Park it with the reason; the
                    # user retries after a fix or dismisses (memd_review_inbox).
                    log.warning("inbox %s unreadable: %s", r["session_id"], exc)
                    await conn.execute(
                        f"UPDATE inbox SET unreadable_at = now(), last_error = %s WHERE session_id = %s AND {own_sql}",
                        [f"{type(exc).__name__}: {exc}"[:500], r["session_id"], *own_args],
                    )
                    continue
                if len(text) < min_chars:
                    await conn.execute(
                        f"UPDATE inbox SET reviewed_at = now() WHERE session_id = %s AND {own_sql}",
                        [r["session_id"], *own_args],
                    )
                    skipped += 1
                    continue
                items.append(
                    {
                        "session_id": r["session_id"],
                        "scope": (
                            f"project:{r['project_key']}" if r["project_key"]
                            else "unknown" if r["scope_unknown"] else "global"
                        ),
                        "queued_at": iso(r["queued_at"]),
                        "transcript": text,
                    }
                )
        counts = await inbox_counts(conn, user_id=user_id)
        examples = []
        if counts["unreadable"]:
            examples = await (
                await conn.execute(
                    "SELECT session_id, last_error AS error FROM inbox "
                    f"WHERE reviewed_at IS NULL AND unreadable_at IS NOT NULL AND {own_sql} "
                    "ORDER BY unreadable_at DESC LIMIT 3",
                    own_args,
                )
            ).fetchall()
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


async def inbox_done(pool, session_ids: list[str], *, user_id: str | None = None) -> dict[str, Any]:
    own_sql, own_args = _owner_sql(user_id)
    async with pool.connection() as conn:
        cur = await conn.execute(
            f"UPDATE inbox SET reviewed_at = now() WHERE session_id = ANY(%s) AND reviewed_at IS NULL AND {own_sql}",
            [session_ids, *own_args],
        )
    return {"status": "done", "marked": cur.rowcount}
