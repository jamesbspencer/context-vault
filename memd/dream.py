"""Pure helpers for server-side daydream consolidation reports."""

from __future__ import annotations

import math
import re
from collections.abc import Iterable, Mapping
from typing import Any

LINK_RE = re.compile(r"\[\[([A-Za-z0-9_ -]{1,100})\]\]")


def link_slug(raw: str) -> str:
    """Normalize a [[wikilink]] target using the same slug rule as Memd."""
    return re.sub(r"[^a-z0-9]+", "-", raw.strip().lower()).strip("-")[:100]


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
) -> tuple[list[dict[str, str]], int]:
    """Find [[wikilink]] references in active memory bodies that have no active target.

    Mirrors `_relink` scope resolution: a target resolves if an active memory with
    that slug exists in the memory's own scope or in `global`.
    """
    broken: list[dict[str, str]] = []
    total = 0
    for row in rows:
        name = row["name"]
        scope = row["scope"]
        body = row.get("body") or ""
        targets = sorted({slug for raw in LINK_RE.findall(body) if (slug := link_slug(raw))})
        for target in targets:
            if target == name:
                continue
            if (scope, target) in active_keys or ("global", target) in active_keys:
                continue
            total += 1
            if len(broken) < limit:
                broken.append({"source_name": name, "source_scope": scope, "missing_target": target})
    return broken, total
