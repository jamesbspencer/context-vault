"""Pure helpers for server-side daydream consolidation reports."""

from __future__ import annotations

import math
import re
from collections.abc import Callable, Iterable, Mapping
from datetime import datetime, timedelta, timezone
from typing import Any

from . import chunker
from .errors import MemdError
from .validation import LINK_DIRECTIONS, LINK_RELATIONS, slugify

LINK_RE = re.compile(
    rf"\[\[(?:({'|'.join(LINK_RELATIONS)}):)?([A-Za-z0-9_ -]{{1,100}})\]\]",
    re.IGNORECASE,
)

__all__ = [
    "LINK_DIRECTIONS",
    "LINK_RELATIONS",
    "LINK_RE",
    "EMBED_TOKEN_LIMIT",
    "OVERSIZED_TOKENS",
    "SUGGEST_LINK_MIN",
    "SUGGEST_LINK_MAX",
    "STALE_HIGH_ACCESS_MIN",
    "link_slug",
    "parse_links",
    "build_link_edges",
    "assemble_neighbors",
    "validate_similarity_threshold",
    "find_broken_links",
    "memory_token_count",
    "oversized_warning",
    "find_oversized_memories",
    "find_expiring_memories",
    "find_suggested_links",
    "find_stale_high_access",
]
EMBED_TOKEN_LIMIT = 512  # bge-small-en-v1.5 context window
OVERSIZED_TOKENS = 480  # headroom for [CLS]/[SEP] and tokenizer variance
SUGGEST_LINK_MIN = 0.75
SUGGEST_LINK_MAX = 0.90
STALE_HIGH_ACCESS_MIN = 5


def link_slug(raw: str) -> str:
    """Normalize a [[wikilink]] target using the same slug rule as Memd."""
    try:
        return slugify(raw)
    except MemdError:
        return ""


def parse_links(body: str) -> dict[str, str]:
    """Extract ``{target_slug: relation}`` from ``[[target]]`` and ``[[relation:target]]`` wikilinks.

    When the same target appears multiple times, a specific relation (anything
    other than ``related``) takes precedence over ``related``; ties break by
    sorted relation name for determinism.
    """
    found: dict[str, str] = {}
    for rel_raw, target_raw in LINK_RE.findall(body):
        slug = link_slug(target_raw)
        if not slug:
            continue
        rel = rel_raw.lower() if rel_raw else "related"
        prev = found.get(slug)
        if prev is None:
            found[slug] = rel
        elif prev == "related" and rel != "related":
            found[slug] = rel
        elif prev != "related" and rel != "related" and rel < prev:
            found[slug] = rel
    return dict(sorted(found.items()))


def build_link_edges(
    root_ref: str,
    out_items: Iterable[tuple[str, str]],
    in_items: Iterable[tuple[str, str]],
) -> list[dict[str, str]]:
    """Build typed directional edge dicts for ``get_memory``."""
    return [
        {"source": root_ref, "target": ref, "relation": rel or "related", "direction": "out"}
        for ref, rel in out_items
    ] + [
        {"source": ref, "target": root_ref, "relation": rel or "related", "direction": "in"}
        for ref, rel in in_items
    ]


def assemble_neighbors(
    root: Mapping[str, Any],
    node_edges: Iterable[tuple[int, Mapping[str, Any], str, str, str]],
    *,
    depth: int,
    direction: str,
    relations: list[str] | None,
    limit: int,
) -> dict[str, Any]:
    """Assemble deduplicated neighbor nodes and orphan-free edges from walk results.

    Each item in ``node_edges`` is ``(hop_depth, node_row, src_ref, dst_ref, relation)``.
    """
    ordered = sorted(
        node_edges,
        key=lambda item: (item[0], item[1]["scope"], item[1]["name"], item[4]),
    )
    root_ref = f"{root['scope']}/{root['name']}"
    nodes_by_ref: dict[str, dict[str, Any]] = {}
    candidate_edges: list[tuple[str, str, str]] = []
    for hop_depth, r, src_ref, dst_ref, rel in ordered:
        ref = f"{r['scope']}/{r['name']}"
        if ref != root_ref and ref not in nodes_by_ref:
            if len(nodes_by_ref) < limit:
                nodes_by_ref[ref] = {
                    "ref": ref,
                    "name": r["name"],
                    "scope": r["scope"],
                    "type": r["type"],
                    "description": r["description"],
                    "status": r["status"],
                    "depth": int(hop_depth),
                }
        if src_ref and dst_ref and rel:
            candidate_edges.append((src_ref, dst_ref, rel))

    included = {root_ref, *nodes_by_ref}
    edges_seen: set[tuple[str, str, str]] = set()
    edges: list[dict[str, str]] = []
    for src_ref, dst_ref, rel in candidate_edges:
        if src_ref not in included or dst_ref not in included:
            continue
        key = (src_ref, dst_ref, rel)
        if key not in edges_seen:
            edges_seen.add(key)
            edges.append({"source": src_ref, "target": dst_ref, "relation": rel})

    return {
        "root": {
            "ref": root_ref,
            "name": root["name"],
            "scope": root["scope"],
            "type": root["type"],
            "description": root["description"],
            "status": root["status"],
        },
        "depth": depth,
        "direction": direction,
        "relations": relations,
        "nodes": list(nodes_by_ref.values()),
        "edges": edges,
    }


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
        targets = sorted(parse_links(body))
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


def find_suggested_links(
    pair_rows: Iterable[Mapping[str, Any]],
    active_rows: Iterable[Mapping[str, Any]],
    *,
    min_sim: float = SUGGEST_LINK_MIN,
    max_sim: float = SUGGEST_LINK_MAX,
    limit: int = 50,
    link_scopes_fn: Callable[[str], tuple[str, ...]] | None = None,
) -> tuple[list[dict[str, Any]], int]:
    """Suggest candidate ``[[links]]`` for unlinked pairs with ``min_sim <= sim < max_sim``."""
    active_list = list(active_rows)
    active_keys = {(r["scope"], r["name"]) for r in active_list}
    linked_pairs: set[frozenset[tuple[str, str]]] = set()
    for row in active_list:
        src = (row["scope"], row["name"])
        scopes = link_scopes_fn(row["scope"]) if link_scopes_fn is not None else (row["scope"], "global")
        for target_slug in parse_links(row.get("body") or ""):
            for sc in scopes:
                dst = (sc, target_slug)
                if dst in active_keys and dst != src:
                    linked_pairs.add(frozenset((src, dst)))
                    break

    suggestions: list[dict[str, Any]] = []
    seen: set[frozenset[tuple[str, str]]] = set()
    for r in pair_rows:
        sim = float(r.get("sim") or 0.0)
        if sim < min_sim or sim >= max_sim:
            continue
        a_scope, b_scope = r["a_scope"], r["b_scope"]
        a_scopes = link_scopes_fn(a_scope) if link_scopes_fn is not None else (a_scope, "global")
        b_scopes = link_scopes_fn(b_scope) if link_scopes_fn is not None else (b_scope, "global")
        # Skip cross-scope pairs where neither memory can resolve a [[wikilink]] to the other.
        if b_scope not in a_scopes and a_scope not in b_scopes:
            continue
        a_key = (a_scope, r["a_name"])
        b_key = (b_scope, r["b_name"])
        pair_key = frozenset((a_key, b_key))
        if pair_key in linked_pairs or pair_key in seen:
            continue
        seen.add(pair_key)
        suggestions.append(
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
                "similarity": round(sim, 3),
            }
        )
    suggestions.sort(
        key=lambda item: (-item["similarity"], item["a"]["scope"], item["a"]["name"], item["b"]["scope"], item["b"]["name"])
    )
    return suggestions[:limit], len(suggestions)


def find_stale_high_access(
    rows: Iterable[Mapping[str, Any]],
    *,
    stale_days: int = 90,
    min_access_count: int = STALE_HIGH_ACCESS_MIN,
    limit: int = 50,
    now: datetime | None = None,
) -> tuple[list[dict[str, Any]], int]:
    """Flag active memories that are frequently accessed yet have not been updated recently."""
    ref_raw = now or datetime.now(timezone.utc)
    ref = (ref_raw if ref_raw.tzinfo is not None else ref_raw.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)
    cutoff = ref - timedelta(days=stale_days)
    flagged: list[tuple[int, datetime, str, str, dict[str, Any]]] = []
    for row in rows:
        acc = int(row.get("access_count") or 0)
        if acc < min_access_count:
            continue
        upd = row.get("updated_at")
        if not isinstance(upd, datetime):
            continue
        upd_dt = (upd if upd.tzinfo is not None else upd.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)
        if upd_dt >= cutoff:
            continue
        last_acc = row.get("last_accessed_at")
        if isinstance(last_acc, datetime):
            la_dt = (last_acc if last_acc.tzinfo is not None else last_acc.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)
            last_acc_iso = la_dt.isoformat()
        else:
            last_acc_iso = None
        entry = {
            "name": row["name"],
            "scope": row["scope"],
            "type": row.get("type"),
            "description": row.get("description") or "",
            "updated_at": upd_dt.isoformat(),
            "last_accessed_at": last_acc_iso,
            "access_count": acc,
        }
        flagged.append((-acc, upd_dt, row["scope"], row["name"], entry))
    flagged.sort(key=lambda t: (t[0], t[1], t[2], t[3]))
    return [t[4] for t in flagged[:limit]], len(flagged)
