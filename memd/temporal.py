"""Pure helpers for bi-temporal (point-in-time) memory resolution."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from datetime import datetime, timezone
from typing import Any

from .errors import MemdError
from .validation import iso, parse_timestamptz, slugify

_TOKEN_RE = re.compile(r"[a-z0-9]+")


def to_utc(value: datetime | str | None) -> datetime | None:
    """Normalize a datetime or ISO-8601 string to UTC, or return None."""
    if value is None:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None or value.utcoffset() is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)
    if isinstance(value, str):
        return parse_timestamptz(value, "timestamp")
    return None


def is_expired_at(row: Mapping[str, Any], as_of: datetime) -> bool:
    """Return True if a memory row's expires_at is at or before ``as_of``."""
    exp = to_utc(row.get("expires_at"))
    return exp is not None and exp <= as_of


def resolve_memory_as_of(
    row: Mapping[str, Any],
    history_rows: Iterable[Mapping[str, Any]],
    as_of: datetime,
) -> dict[str, Any] | None:
    """Reconstruct a memory row's state at ``as_of`` using ``memory_history``.

    ``memory_history`` stores the *previous* state before every mutation with
    ``changed_at`` recording when the mutation occurred. Therefore:
    - If ``created_at > as_of``, the memory did not exist yet (returns ``None``).
    - Otherwise, the earliest history entry with ``changed_at > as_of`` holds
      the snapshot that was live at ``as_of``.
    - If no history entry exists after ``as_of``, the current row is live.
    """
    ref = to_utc(as_of)
    assert ref is not None
    created_at = to_utc(row.get("created_at"))
    if created_at is not None and created_at > ref:
        return None

    after: list[tuple[datetime, int, Mapping[str, Any]]] = []
    for h in history_rows:
        chg = to_utc(h.get("changed_at"))
        if chg is not None and chg > ref:
            after.append((chg, int(h.get("id") or 0), h))

    if not after:
        out = dict(row)
        out["from_history"] = False
        out["version_id"] = None
        out["version_changed_at"] = None
        out["version_reason"] = None
        return out

    after.sort(key=lambda item: (item[0], item[1]))
    chg, _hid, h = after[0]
    snap = h.get("snapshot") or {}
    out = {
        "id": row["id"],
        "name": snap.get("name", row["name"]),
        "scope": snap.get("scope", row["scope"]),
        "type": snap.get("type", row["type"]),
        "description": snap.get("description", row["description"]),
        "body": snap.get("body", row["body"]),
        "status": snap.get("status", row["status"]),
        "source": snap.get("source", row.get("source", "manual")),
        "tags": list(snap.get("tags") or []),
        "expires_at": to_utc(snap.get("expires_at")),
        "supersedes": snap.get("supersedes"),
        "created_at": created_at,
        "updated_at": to_utc(snap.get("updated_at")) or created_at,
        "created_by": row.get("created_by"),
        "updated_by": snap.get("updated_by") if "updated_by" in snap else None,
        "from_history": True,
        "version_id": h.get("id"),
        "version_changed_at": chg,
        "version_reason": h.get("reason"),
    }
    # Embeddings cover description + body only (not name/scope/tags), so pure renames/moves reuse them.
    text_same = (
        out["description"] == row.get("description")
        and out["body"] == row.get("body")
    )
    out["needs_embedding"] = not text_same
    if text_same and row.get("embedding") is not None:
        out["embedding"] = row["embedding"]
    return out


def select_memory_as_of(
    resolved: list[dict[str, Any]],
    name: str,
    scope: str | None,
    as_of: datetime,
) -> dict[str, Any]:
    """Select one memory from resolved ``as_of`` rows and resolve its lineage."""
    slug = slugify(name)
    by_id = {str(r["id"]): r for r in resolved}
    matches = [r for r in resolved if r["name"] == slug and (scope is None or r["scope"] == scope)]
    if not matches:
        where = f" in {scope}" if scope else ""
        raise MemdError(f"memory '{slug}'{where} did not exist as of {as_of.isoformat()}")
    if len(matches) > 1:
        scopes = ", ".join(sorted(r["scope"] for r in matches))
        raise MemdError(f"'{slug}' exists in multiple scopes as of {as_of.isoformat()} ({scopes}); pass scope=...")
    target = matches[0]
    target_id = str(target["id"])
    sup_id = str(target["supersedes"]) if target.get("supersedes") else None
    sup_row = by_id.get(sup_id) if sup_id else None
    sup_by = sorted(
        f"{r['scope']}/{r['name']}"
        for r in resolved
        if str(r.get("supersedes") or "") == target_id
    )
    return {
        "memory": target,
        "links_to": [],
        "linked_from": [],
        "link_edges": [],
        "supersedes": f"{sup_row['scope']}/{sup_row['name']}" if sup_row else None,
        "superseded_by": sup_by,
        "as_of": as_of.isoformat(),
        "from_history": bool(target.get("from_history")),
        "version_id": target.get("version_id"),
        "version_changed_at": iso(target.get("version_changed_at")),
        "expired_as_of": is_expired_at(target, as_of),
    }


def filter_memories_as_of(
    resolved: list[dict[str, Any]],
    *,
    as_of: datetime,
    scope: str | None,
    allowed_scopes: frozenset[str] | None,
    type: str | None,
    tags: list[str] | None,
    tag_mode: str,
    include_expired: bool,
    since_dt: datetime | None,
    until_dt: datetime | None,
) -> list[dict[str, Any]]:
    """Filter resolved ``as_of`` rows and annotate ``superseded_by_as_of``."""
    norm_tags = set(tags or [])
    sup_by_map: dict[str, list[str]] = {}
    for r in resolved:
        if r.get("status") != "active":
            continue
        if not include_expired and is_expired_at(r, as_of):
            continue
        sup_id = str(r.get("supersedes") or "")
        if sup_id:
            sup_by_map.setdefault(sup_id, []).append(f"{r['scope']}/{r['name']}")

    out: list[dict[str, Any]] = []
    for r in resolved:
        if scope is not None:
            if scope == "global":
                if r["scope"] != "global":
                    continue
            elif allowed_scopes is not None:
                # Respect effective scopes (includes team:<owner> for team-owned projects).
                if r["scope"] not in allowed_scopes:
                    continue
            elif r["scope"] not in ("global", scope):
                continue
        if r.get("status") != "active":
            continue
        if not include_expired and is_expired_at(r, as_of):
            continue
        if type is not None and r.get("type") != type:
            continue
        if norm_tags:
            r_tags = set(r.get("tags") or [])
            if tag_mode == "all" and not norm_tags.issubset(r_tags):
                continue
            if tag_mode != "all" and not (norm_tags & r_tags):
                continue
        upd = to_utc(r.get("updated_at"))
        if since_dt is not None and (upd is None or upd < since_dt):
            continue
        if until_dt is not None and (upd is None or upd > until_dt):
            continue
        item = dict(r)
        sups = sorted(sup_by_map.get(str(r["id"]), []))
        if sups:
            item["superseded_by_as_of"] = sups
        out.append(item)
    return out


def tokenize(text: str) -> list[str]:
    return _TOKEN_RE.findall(text.lower())


def keyword_score(query: str, name: str, description: str, body: str) -> float:
    """Weighted lexical overlap score mirroring the memories tsvector weights (A/B/C)."""
    q_tokens = set(tokenize(query))
    if not q_tokens:
        return 0.0
    name_t = set(tokenize(name.replace("-", " ")))
    desc_t = set(tokenize(description))
    body_t = set(tokenize(body))
    score = 0.0
    for tok in q_tokens:
        if tok in name_t:
            score += 1.0
        if tok in desc_t:
            score += 0.4
        if tok in body_t:
            score += 0.2
    return score / len(q_tokens)
