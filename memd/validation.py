"""Pure validation, normalization, and formatting helpers for memd."""

from __future__ import annotations

import hashlib
import re
import uuid
from datetime import datetime, timezone
from typing import Any

from .errors import MemdError

TYPES = ("user", "feedback", "project", "reference")
MEMORY_STATUSES = ("active", "archived", "pending_review")  # enum memory_status
DOC_STATUSES = ("active", "archived")  # enum doc_status
TAG_MODES = ("any", "all")
LINK_RELATIONS = ("related", "causes", "fixes", "contradicts", "depends_on", "supersedes")
LINK_DIRECTIONS = ("out", "in", "both")
MAX_TAGS = 32
MAX_TAG_LEN = 64
_SCOPE = re.compile(
    r"\A(global|project:[A-Za-z0-9._-]{1,200}|user:[a-z0-9][a-z0-9-]{0,63}|team:[a-z0-9][a-z0-9-]{0,63})\Z"
)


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


def tag_filter(tags: list[str] | None, tag_mode: str, col: str = "tags") -> tuple[str, list[Any]]:
    if tag_mode not in TAG_MODES:
        raise MemdError(f"tag_mode must be one of {', '.join(TAG_MODES)}")
    norm = normalize_tags(tags)
    if not norm:
        return "", []
    op = "@>" if tag_mode == "all" else "&&"
    return f"{col} {op} %s::text[]", [norm]


def normalize_relations(relations: list[str] | tuple[str, ...] | None) -> list[str] | None:
    """Validate optional link relation filter."""
    if relations is None:
        return None
    if not isinstance(relations, (list, tuple)) or not all(isinstance(r, str) for r in relations):
        raise MemdError("relations must be a list of strings")
    out: list[str] = []
    seen: set[str] = set()
    for raw in relations:
        rel = raw.strip().lower()
        if rel not in LINK_RELATIONS:
            raise MemdError(f"relation must be one of {', '.join(LINK_RELATIONS)}")
        if rel not in seen:
            seen.add(rel)
            out.append(rel)
    return out or None


def check_direction(direction: Any) -> str:
    if not isinstance(direction, str) or direction not in LINK_DIRECTIONS:
        raise MemdError(f"direction must be one of {', '.join(LINK_DIRECTIONS)}")
    return direction


def check_scope(scope: str) -> str:
    if not isinstance(scope, str) or not _SCOPE.fullmatch(scope):
        raise MemdError(
            "scope must be 'global', 'project:<key>', 'user:<slug>', or 'team:<slug>' "
            "(for project keys, check the memd session context)"
        )
    return scope


def hash_parts(*parts: str) -> str:
    return hashlib.sha256("\x1f".join(parts).encode()).hexdigest()


def check_uuid(value: str, label: str = "document id") -> str:
    try:
        return str(uuid.UUID(str(value)))
    except ValueError:
        raise MemdError(f"not a {label}: {str(value)[:80]!r}") from None


def clamp_int(value: Any, name: str, lo: int, hi: int | None = None) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise MemdError(f"{name} must be an integer")
    return max(lo, min(value, hi)) if hi is not None else max(lo, value)


def iso(dt: datetime | None) -> str | None:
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


def parse_date_range(since: str | None, until: str | None) -> tuple[datetime | None, datetime | None]:
    since_dt = parse_timestamptz(since, "since") if since is not None else None
    until_dt = parse_timestamptz(until, "until") if until is not None else None
    if since_dt is not None and until_dt is not None and since_dt > until_dt:
        raise MemdError("since must be earlier than or equal to until")
    return since_dt, until_dt


def not_expired_sql(alias: str = "") -> str:
    if alias not in ("", "m."):
        raise ValueError(f"unexpected alias: {alias!r}")
    return f"({alias}expires_at IS NULL OR {alias}expires_at > now())"


def check_bool(value: Any, field: str) -> bool:
    if not isinstance(value, bool):
        raise MemdError(f"{field} must be a boolean")
    return value


def past_expiry_warning(expires_at: datetime | None, now: datetime | None = None) -> str | None:
    if expires_at is None:
        return None
    ref = now or datetime.now(timezone.utc)
    if expires_at <= ref:
        return (
            f"expires_at ({expires_at.isoformat()}) is in the past; "
            "this memory will be hidden from default search and hook recall."
        )
    return None


def combine_warnings(*warnings: str | None) -> str | None:
    parts = [w for w in warnings if w]
    return " ".join(parts) if parts else None


def memory_out(row: dict[str, Any], body: bool = True) -> dict[str, Any]:
    out = {
        "name": row["name"],
        "scope": row["scope"],
        "type": row["type"],
        "description": row["description"],
        "status": row["status"],
        "tags": list(row.get("tags") or []),
        "updated_at": iso(row["updated_at"]),
    }
    if row.get("expires_at") is not None:
        out["expires_at"] = iso(row["expires_at"])
    if body:
        out["body"] = row["body"]
        out["created_at"] = iso(row["created_at"])
        out["source"] = row["source"]
        if row.get("created_by") is not None:
            out["created_by"] = str(row["created_by"])
        if row.get("updated_by") is not None:
            out["updated_by"] = str(row["updated_by"])
    return out
