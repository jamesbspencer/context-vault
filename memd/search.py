"""Hybrid retrieval: full-text and vector candidates fused with Reciprocal Rank Fusion."""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Iterable

RRF_K = 60
CANDIDATES = 20
# Weight of raw cosine similarity added to the fused score: RRF ignores how strong a match
# is, so a clearly better semantic match should win close rank ties.
SIM_WEIGHT = 0.02

_WORD = re.compile(r"[A-Za-z0-9]+")


def tsquery_from(text: str, limit: int = 30) -> str:
    """OR together the distinct words of `text` as a to_tsquery() string ('' when none)."""
    seen: list[str] = []
    for w in _WORD.findall(text.lower()):
        if len(w) >= 2 and w not in seen:
            seen.append(w)
        if len(seen) >= limit:
            break
    return " | ".join(seen)


def rrf(rankings: Iterable[list[str]], k: int = RRF_K) -> dict[str, float]:
    """Reciprocal Rank Fusion over ranked ID lists (best first)."""
    scores: dict[str, float] = {}
    for ranking in rankings:
        for rank, item in enumerate(ranking, start=1):
            scores[item] = scores.get(item, 0.0) + 1.0 / (k + rank)
    return scores


@dataclass
class Hit:
    kind: str  # "memory" or "doc"
    id: str
    score: float
    similarity: float
    row: dict[str, Any] = field(repr=False)
    excerpt: str | None = None
    explain: dict[str, Any] | None = None


def boost_detail(
    kind: str,
    base: float,
    row: dict[str, Any],
    project_scope: str | None,
    now: datetime | None = None,
) -> tuple[float, float, dict[str, float]]:
    """Apply scope, type, recency and usage boosts, returning `(score, factor, breakdown)`."""
    now = now or datetime.now(timezone.utc)
    project_boost = 0.15 if (project_scope and row.get("scope") == project_scope) else 0.0
    type_boost = 0.0
    recency_boost = 0.0
    access_boost = 0.0
    doc_multiplier = 1.0
    if kind == "memory":
        if row.get("type") in ("user", "feedback"):
            type_boost = 0.10
        updated = row.get("updated_at")
        if updated is not None:
            age_days = max(0.0, (now - updated).total_seconds() / 86400)
            recency_boost = 0.05 * math.exp(-age_days / 90)
        access_boost = 0.05 * min(row.get("access_count") or 0, 20) / 20
        factor = 1.0 + project_boost + type_boost + recency_boost + access_boost
    else:
        doc_multiplier = 0.9  # memories outrank document chunks at equal relevance
        factor = (1.0 + project_boost) * doc_multiplier
    breakdown = {
        "project": round(project_boost, 4),
        "type": round(type_boost, 4),
        "recency": round(recency_boost, 4),
        "access": round(access_boost, 4),
        "doc_multiplier": doc_multiplier,
    }
    return base * factor, factor, breakdown


def boost(
    kind: str,
    base: float,
    row: dict[str, Any],
    project_scope: str | None,
    now: datetime | None = None,
) -> float:
    """Apply scope, type, recency and usage boosts to a fused score."""
    score, _factor, _breakdown = boost_detail(kind, base, row, project_scope, now=now)
    return score


def build_explain(
    *,
    source: str,
    vec_rank: int | None,
    fts_rank: int | None,
    rrf_score: float,
    similarity: float,
    boost_factor: float,
    boosts: dict[str, float],
    fused_score: float,
) -> dict[str, Any]:
    """Build a structured, JSON-serializable score breakdown for a search Hit."""
    return {
        "source": source,
        "vec_rank": vec_rank,
        "fts_rank": fts_rank,
        "rrf": round(rrf_score, 6),
        "similarity": round(similarity, 4),
        "sim_term": round(SIM_WEIGHT * similarity, 6),
        "boost_factor": round(boost_factor, 4),
        "boosts": boosts,
        "fused_score": round(fused_score, 6),
    }


def scope_filter(scope: str | None, column: str = "scope") -> tuple[str, list[Any]]:
    """SQL condition limiting rows to a search scope.

    None: every scope. "global": global only. "project:<key>": global plus that project.
    """
    if scope is None:
        return "TRUE", []
    if scope == "global":
        return f"{column} = 'global'", []
    return f"{column} IN ('global', %s)", [scope]


def scope_allow_sql(
    allowed_scopes: frozenset[str] | None,
    column: str = "scope",
    *,
    owner_user_slug: str | None = None,
) -> tuple[str, list[Any]]:
    """SQL condition enforcing authorized scope visibility and strict ``user:<other>`` privacy.

    - Finite ``allowed_scopes`` (member principals): ``{column} = ANY(%s::text[])``.
    - ``allowed_scopes is None`` (admin principals): excludes ``user:<other>``, allowing only
      non-personal scopes plus ``user:{owner_user_slug}`` when set.
    """
    if allowed_scopes is not None:
        if not allowed_scopes:
            return "FALSE", []
        return f"{column} = ANY(%s::text[])", [sorted(allowed_scopes)]
    if owner_user_slug is not None:
        return f"({column} NOT LIKE 'user:%%' OR {column} = %s)", [f"user:{owner_user_slug}"]
    return f"{column} NOT LIKE 'user:%%'", []
