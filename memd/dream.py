"""Pure helpers for server-side daydream consolidation reports."""

from __future__ import annotations

import math
import re
from collections.abc import Callable, Iterable, Mapping
from datetime import datetime, timedelta, timezone
from typing import Any

from . import chunker
from .errors import MemdError
from .validation import slugify

LINK_RE = re.compile(r"\[\[([A-Za-z0-9_ -]{1,100})\]\]")
EMBED_TOKEN_LIMIT = 512  # bge-small-en-v1.5 context window
OVERSIZED_TOKENS = 480  # headroom for [CLS]/[SEP] and tokenizer variance


def link_slug(raw: str) -> str:
    """Normalize a [[wikilink]] target using the same slug rule as Memd."""
    try:
        return slugify(raw)
    except MemdError:
        return ""


def validate_similarity_threshold(value: Any, lo: float = 0.5, hi: float = 1.0) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("similarity_threshold must be a number")
    f = float(value)
    if not math.isfinite(f) or f < lo or f > hi:
        raise ValueError(f"similarity_threshold must be between {lo} and {hi}")
    return f


def find_broken_links(
    rows: Iterable[Mapping[str, Any]],
    active_keys: set[tuple[str, str]],
    limit: int = 50,
    *,
    link_scopes_fn: Callable[[str], tuple[str, ...]] | None = None,
) -> tuple[list[dict[str, str]], int]:
    """Find [[wikilink]] references in active memory bodies that have no active target.

    Mirrors `_relink` scope resolution: a target resolves if an active memory with
    that slug exists in any scope returned by ``link_scopes_fn(scope)`` (defaulting
    to the memory's own scope and ``global``).
    """
    broken: list[dict[str, str]] = []
    total = 0
    for row in rows:
        name = row["name"]
        scope = row["scope"]
        body = row.get("body") or ""
        scopes = link_scopes_fn(scope) if link_scopes_fn is not None else (scope, "global")
        targets = sorted({slug for raw in LINK_RE.findall(body) if (slug := link_slug(raw))})
        for target in targets:
            if target == name:
                continue
            if any((s, target) in active_keys for s in scopes):
                continue
            total += 1
            if len(broken) < limit:
                broken.append({"source_name": name, "source_scope": scope, "missing_target": target})
    return broken, total


def memory_token_count(description: str, body: str) -> int:
    """Conservative estimated token count of the text embedded for a memory."""
    return chunker.estimate_tokens(f"{description}\n\n{body}")


def oversized_warning(
    description: str,
    body: str,
    token_limit: int = OVERSIZED_TOKENS,
    chunks: int | None = None,
) -> str | None:
    """Return a non-blocking warning string if a memory exceeds the embedding window headroom."""
    tokens = memory_token_count(description, body)
    if tokens <= token_limit:
        return None
    if chunks is not None:
        noun = "chunk" if chunks == 1 else "chunks"
        return (
            f"memory is ~{tokens} estimated tokens (threshold {token_limit}, model window {EMBED_TOKEN_LIMIT}); "
            f"indexed as {chunks} child {noun} for full search recall. Consider splitting into linked memories if easier to maintain."
        )
    return (
        f"memory is ~{tokens} estimated tokens (threshold {token_limit}, model window {EMBED_TOKEN_LIMIT}); "
        "tail content is truncated for semantic search. Consider splitting into linked memories."
    )


def find_oversized_memories(
    rows: Iterable[Mapping[str, Any]],
    token_limit: int = OVERSIZED_TOKENS,
    limit: int = 50,
) -> tuple[list[dict[str, Any]], int]:
    """Flag active memories whose embedded text exceeds `token_limit` estimated tokens.

    Returns `(items[:limit], total_count)` sorted largest-first, then by `(scope, name)`.
    """
    oversized: list[dict[str, Any]] = []
    for row in rows:
        desc = row.get("description") or ""
        body = row.get("body") or ""
        tokens = memory_token_count(desc, body)
        if tokens > token_limit:
            entry: dict[str, Any] = {
                "name": row["name"],
                "scope": row["scope"],
                "type": row.get("type"),
                "description": desc,
                "estimated_tokens": tokens,
                "body_chars": len(body),
            }
            if "nchunks" in row:
                entry["chunks"] = int(row["nchunks"] or 0)
            oversized.append(entry)
    oversized.sort(key=lambda item: (-item["estimated_tokens"], item["scope"], item["name"]))
    return oversized[:limit], len(oversized)


def find_expiring_memories(
    rows: Iterable[Mapping[str, Any]],
    *,
    expiring_soon_days: int = 14,
    limit: int = 50,
    now: datetime | None = None,
) -> tuple[list[dict[str, Any]], int, list[dict[str, Any]], int]:
    """Partition active memories with `expires_at` into expired and expiring-soon lists.

    Returns `(expired[:limit], expired_total, expiring[:limit], expiring_total)`, each
    sorted soonest `expires_at` first, then `(scope, name)`.
    """
    ref = now or datetime.now(timezone.utc)
    cutoff = ref + timedelta(days=expiring_soon_days)
    expired: list[tuple[datetime, str, str, dict[str, Any]]] = []
    expiring: list[tuple[datetime, str, str, dict[str, Any]]] = []
    for row in rows:
        exp = row.get("expires_at")
        if exp is None:
            continue
        if isinstance(exp, datetime):
            exp_dt = exp if exp.tzinfo is not None else exp.replace(tzinfo=timezone.utc)
            exp_dt = exp_dt.astimezone(timezone.utc)
        else:
            continue
        if exp_dt > cutoff:
            continue
        entry: dict[str, Any] = {
            "name": row["name"],
            "scope": row["scope"],
            "type": row.get("type"),
            "description": row.get("description") or "",
            "expires_at": exp_dt.isoformat(),
        }
        key = (exp_dt, row["scope"], row["name"], entry)
        if exp_dt <= ref:
            expired.append(key)
        else:
            expiring.append(key)
    expired.sort(key=lambda t: (t[0], t[1], t[2]))
    expiring.sort(key=lambda t: (t[0], t[1], t[2]))
    return (
        [t[3] for t in expired[:limit]],
        len(expired),
        [t[3] for t in expiring[:limit]],
        len(expiring),
    )
