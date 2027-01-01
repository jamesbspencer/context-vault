"""Offline golden query evaluation set for memd hybrid ranking and config defaults.

Uses FakeEmbedder (no ONNX model or PostgreSQL required) to exercise the
memd.search primitives (tsquery_from, rrf, boost, SIM_WEIGHT) and guard
ranking invariants when tuning weights or adding filters (e.g. tags / expires_at).
"""

from __future__ import annotations

import importlib
import math
import re
import sys
import types
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from memd import embed, search

_NOW = datetime(2026, 12, 21, 0, 0, tzinfo=timezone.utc)


@dataclass(frozen=True)
class _Item:
    id: str
    kind: str  # "memory" or "doc"
    scope: str
    type: str | None
    title: str
    text: str
    updated_at: datetime
    access_count: int = 0

    def as_row(self) -> dict[str, Any]:
        return {
            "scope": self.scope,
            "type": self.type,
            "updated_at": self.updated_at,
            "access_count": self.access_count,
        }


_CORPUS: list[_Item] = [
    _Item(
        id="mem-deploy-alpha",
        kind="memory",
        scope="project:alpha",
        type="project",
        title="alpha deploy migrations",
        text="Run schema migrations with advisory lock before starting alpha server container.",
        updated_at=_NOW - timedelta(days=2),
        access_count=6,
    ),
    _Item(
        id="mem-deploy-beta",
        kind="memory",
        scope="project:beta",
        type="project",
        title="beta deploy migrations",
        text="Run schema migrations with advisory lock before starting beta server container.",
        updated_at=_NOW - timedelta(days=2),
        access_count=6,
    ),
    _Item(
        id="mem-user-concise",
        kind="memory",
        scope="global",
        type="feedback",
        title="concise answers preference",
        text="Keep explanations concise and link directly to modified files and lines.",
        updated_at=_NOW - timedelta(days=5),
        access_count=10,
    ),
    _Item(
        id="mem-ref-docs",
        kind="memory",
        scope="global",
        type="reference",
        title="pgvector hnsw tuning note",
        text="pgvector HNSW iterative_scan strict_order improves filtered cosine similarity recall.",
        updated_at=_NOW - timedelta(days=30),
        access_count=2,
    ),
    _Item(
        id="mem-old-stale",
        kind="memory",
        scope="project:alpha",
        type="project",
        title="legacy migration script",
        text="Old manual SQL migration checklist for legacy server setup.",
        updated_at=_NOW - timedelta(days=240),
        access_count=0,
    ),
    _Item(
        id="doc-pgvector-guide",
        kind="doc",
        scope="global",
        type=None,
        title="pgvector official guide",
        text="pgvector HNSW iterative_scan strict_order improves filtered cosine similarity recall.",
        updated_at=_NOW - timedelta(days=1),
        access_count=0,
    ),
    _Item(
        id="doc-python-packaging",
        kind="doc",
        scope="global",
        type=None,
        title="python constraints guide",
        text="Use requirements.txt for direct dependencies and constraints.txt for full pins.",
        updated_at=_NOW - timedelta(days=10),
        access_count=0,
    ),
]

# (query, scope, expected_top_id, forbidden_ids)
_GOLDEN_QUERIES: list[tuple[str, str | None, str, tuple[str, ...]]] = [
    (
        "how do we run schema migrations before starting server",
        "project:alpha",
        "mem-deploy-alpha",
        ("mem-deploy-beta",),
    ),
    (
        "how do we run schema migrations before starting server",
        "project:beta",
        "mem-deploy-beta",
        ("mem-deploy-alpha",),
    ),
    (
        "pgvector HNSW iterative_scan strict_order filtered recall",
        None,
        "mem-ref-docs",  # memory outranks equally matching doc chunk
        (),
    ),
    (
        "requirements.txt constraints.txt full pins",
        "global",
        "doc-python-packaging",
        ("mem-deploy-alpha", "mem-deploy-beta"),
    ),
    (
        "concise answers link modified files",
        "project:alpha",
        "mem-user-concise",
        ("mem-deploy-beta",),
    ),
]


def _cosine(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b, strict=True))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    return dot / (na * nb) if na and nb else 0.0


def _in_scope(item_scope: str, query_scope: str | None) -> bool:
    if query_scope is None:
        return True
    if query_scope == "global":
        return item_scope == "global"
    return item_scope in ("global", query_scope)


def _rank_hybrid(query: str, scope: str | None) -> list[str]:
    emb = embed.FakeEmbedder()
    qvec = emb.query(query)
    words = set(re.findall(r"[a-z0-9]+", search.tsquery_from(query)))

    eligible = [it for it in _CORPUS if _in_scope(it.scope, scope)]
    if not eligible:
        return []

    sims: dict[str, float] = {}
    kw_scores: dict[str, int] = {}
    for it in eligible:
        hay = f"{it.title}\n{it.text}"
        sims[it.id] = _cosine(qvec, emb.passages([hay])[0])
        tokens = set(re.findall(r"[a-z0-9]+", hay.lower()))
        kw_scores[it.id] = len(words & tokens)

    project_scope = scope if scope and scope != "global" else None
    by_id = {it.id: it for it in eligible}

    scored: list[tuple[float, str]] = []
    for kind in ("memory", "doc"):
        kind_items = [it for it in eligible if it.kind == kind]
        if not kind_items:
            continue
        vec_rank = [it.id for it in sorted(kind_items, key=lambda i: sims[i.id], reverse=True)][: search.CANDIDATES]
        fts_rank = [
            it.id
            for it in sorted((i for i in kind_items if kw_scores[i.id] > 0), key=lambda i: kw_scores[i.id], reverse=True)
        ][: search.CANDIDATES]
        fused = search.rrf([vec_rank, fts_rank])
        for item_id, base in fused.items():
            it = by_id[item_id]
            score = search.boost_detail(kind, base, it.as_row(), project_scope, now=_NOW)[0] + search.SIM_WEIGHT * sims[item_id]
            scored.append((score, item_id))

    scored.sort(key=lambda pair: (-pair[0], pair[1]))
    return [item_id for _, item_id in scored]


def test_golden_queries_mrr_and_scope_isolation():
    recip_ranks: list[float] = []
    for query, scope, expected_top, forbidden in _GOLDEN_QUERIES:
        ranked = _rank_hybrid(query, scope)
        assert expected_top in ranked, f"{expected_top!r} missing for {query!r} (scope={scope!r})"
        assert ranked[0] == expected_top, f"expected {expected_top!r} first for {query!r}, got {ranked}"
        for bad in forbidden:
            assert bad not in ranked, f"scope leak: {bad!r} appeared for scope={scope!r}"
        recip_ranks.append(1.0 / (ranked.index(expected_top) + 1))

    mrr = sum(recip_ranks) / len(recip_ranks)
    assert mrr == 1.0


def test_config_listen_host_defaults_to_loopback(monkeypatch):
    for var in (
        "MEMD_LISTEN_HOST",
        "MEMD_LISTEN_PORT",
        "MEMD_DB_PASSWORD",
        "MEMD_DB_PASSWORD_FILE",
        "MEMD_API_TOKEN",
        "MEMD_API_TOKEN_FILE",
    ):
        monkeypatch.delenv(var, raising=False)

    # memd.config imports psycopg.conninfo.make_conninfo, which is absent in the
    # lightweight CI unit-test environment; stub it cleanly when needed and avoid
    # leaving a stub-bound memd.config cached in sys.modules.
    stubbed = False
    try:
        importlib.import_module("psycopg.conninfo")
    except ModuleNotFoundError:
        stubbed = True
        fake_psycopg = types.ModuleType("psycopg")
        fake_psycopg.__path__ = []
        fake_conninfo = types.ModuleType("psycopg.conninfo")
        fake_conninfo.make_conninfo = lambda **kw: " ".join(f"{k}={v}" for k, v in kw.items())
        fake_psycopg.conninfo = fake_conninfo
        monkeypatch.setitem(sys.modules, "psycopg", fake_psycopg)
        monkeypatch.setitem(sys.modules, "psycopg.conninfo", fake_conninfo)
        monkeypatch.delitem(sys.modules, "memd.config", raising=False)

    try:
        config = importlib.import_module("memd.config")
        settings = config.load()
        assert settings.listen_host == "127.0.0.1"
        assert settings.listen_port == 7811

        # Empty string must also fall back to loopback (not uvicorn's all-interfaces "").
        monkeypatch.setenv("MEMD_LISTEN_HOST", "")
        assert config.load().listen_host == "127.0.0.1"

        monkeypatch.setenv("MEMD_LISTEN_HOST", "0.0.0.0")
        assert config.load().listen_host == "0.0.0.0"
    finally:
        if stubbed:
            sys.modules.pop("memd.config", None)
