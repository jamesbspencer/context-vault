"""Tests for search score breakdown (explain=True) and optional cross-encoder reranking."""

from __future__ import annotations

import asyncio
import math
from datetime import datetime, timedelta, timezone

import pytest

from memd import embed, rerank, search
from memd.errors import MemdError
from tests.conftest import load_memd_modules
from tests.fake_store import FakeMemoryStore


def _make_settings(cfg_mod, **overrides):
    base = dict(
        db_host="127.0.0.1",
        db_port=5432,
        db_name="memd",
        db_user="memd",
        db_password="pw",
        api_token="tok",
        listen_host="127.0.0.1",
        listen_port=7811,
        fetch_url="http://127.0.0.1:8080",
        embedder="fake",
        model_name="fake",
        model_dir=None,
        host_transcripts_dir="",
        transcripts_dir="/transcripts",
        hook_min_sim_memory=0.65,
        hook_min_sim_doc=0.70,
        dedup_threshold=0.95,
        max_chunks=400,
        max_text_bytes=1_000_000,
    )
    base.update(overrides)
    return cfg_mod.Settings(**base)


def test_boost_detail_matches_boost_and_breaks_down_factors():
    now = datetime.now(timezone.utc)
    mem_row = {
        "scope": "project:alpha",
        "type": "feedback",
        "updated_at": now - timedelta(days=90),
        "access_count": 10,
    }
    score, factor, breakdown = search.boost_detail("memory", 0.5, mem_row, "project:alpha", now=now)
    assert score == pytest.approx(search.boost("memory", 0.5, mem_row, "project:alpha", now=now))
    assert breakdown["project"] == 0.15
    assert breakdown["type"] == 0.10
    assert breakdown["recency"] == pytest.approx(0.05 * (1 / 2.718281828), abs=1e-4)
    assert breakdown["access"] == 0.025
    assert breakdown["doc_multiplier"] == 1.0
    assert factor == pytest.approx(1.0 + 0.15 + 0.10 + breakdown["recency"] + 0.025, abs=1e-4)

    doc_score, doc_factor, doc_breakdown = search.boost_detail("doc", 0.5, {"scope": "project:alpha"}, "project:alpha", now=now)
    assert doc_score == pytest.approx(search.boost("doc", 0.5, {"scope": "project:alpha"}, "project:alpha", now=now))
    assert doc_breakdown["doc_multiplier"] == 0.9
    assert doc_factor == pytest.approx(1.15 * 0.9)


def test_build_explain_fields():
    ex = search.build_explain(
        source="memory",
        vec_rank=1,
        fts_rank=3,
        rrf_score=1 / 61 + 1 / 63,
        similarity=0.81234,
        boost_factor=1.15,
        boosts={"project": 0.15, "type": 0.0, "recency": 0.0, "access": 0.0, "doc_multiplier": 1.0},
        fused_score=0.0534567,
    )
    assert ex["source"] == "memory"
    assert ex["vec_rank"] == 1
    assert ex["fts_rank"] == 3
    assert ex["similarity"] == 0.8123
    assert ex["sim_term"] == round(search.SIM_WEIGHT * 0.81234, 6)
    assert ex["boost_factor"] == 1.15
    assert ex["fused_score"] == round(0.0534567, 6)


def test_rerank_factory_and_fake_scorer():
    assert rerank.create("") is None
    assert rerank.create("none") is None
    assert rerank.create("OFF") is None
    rk = rerank.create("fake")
    assert isinstance(rk, rerank.FakeReranker)
    with pytest.raises(ValueError, match="MEMD_RERANKER"):
        rerank.create("unknown-backend")

    scores = rk.score("pgvector hnsw tuning", ["pgvector hnsw index tuning guide", "unrelated note about cooking"])
    assert scores[0] > scores[1]
    assert rk.score("", ["a", "b"]) == [0.0, 0.0]
    assert rk.score("query", []) == []


def test_config_validates_reranker_top_k(monkeypatch):
    cfg_mod, _ = load_memd_modules(monkeypatch)
    monkeypatch.setenv("MEMD_RERANKER_TOP_K", "0")
    with pytest.raises(ValueError, match="MEMD_RERANKER_TOP_K"):
        cfg_mod.load()
    monkeypatch.setenv("MEMD_RERANKER_TOP_K", "101")
    with pytest.raises(ValueError, match="MEMD_RERANKER_TOP_K"):
        cfg_mod.load()
    monkeypatch.setenv("MEMD_RERANKER_TOP_K", "25")
    assert cfg_mod.load().reranker_top_k == 25


def test_search_explain_toggle_and_validation(monkeypatch):
    cfg_mod, svc_mod = load_memd_modules(monkeypatch)
    store = FakeMemoryStore()
    memd = svc_mod.Memd(_make_settings(cfg_mod), None, embed.create("fake", "fake", None), store=store)

    async def _run():
        await memd.save("pg-note", "project", "Postgres pgvector notes", "tuning hnsw index", "global")

        plain = await memd.search("pgvector", kinds=["memory"])
        assert len(plain) == 1
        assert "explain" not in plain[0]

        explained = await memd.search("pgvector", kinds=["memory"], explain=True)
        assert len(explained) == 1
        assert explained[0]["explain"]["source"] == "memory"
        assert "fused_score" in explained[0]["explain"]
        assert "boosts" in explained[0]["explain"]

        with pytest.raises(MemdError, match="explain"):
            await memd.search("pgvector", kinds=["memory"], explain="yes")

    asyncio.run(_run())


def test_doc_hit_out_includes_explain_when_requested(monkeypatch):
    _, svc_mod = load_memd_modules(monkeypatch)
    ex = search.build_explain(
        source="doc_chunk",
        vec_rank=2,
        fts_rank=1,
        rrf_score=0.032,
        similarity=0.77,
        boost_factor=0.9,
        boosts={"project": 0.0, "type": 0.0, "recency": 0.0, "access": 0.0, "doc_multiplier": 0.9},
        fused_score=0.0442,
    )
    hit = search.Hit(
        "doc",
        "chunk-1",
        0.0442,
        0.77,
        {
            "document_id": "00000000-0000-0000-0000-000000000001",
            "ord": 0,
            "title": "Guide",
            "final_url": "https://example.com/guide",
            "heading_path": "Intro",
            "text": "hello doc",
        },
        explain=ex,
    )
    assert "explain" not in svc_mod.Memd._hit_out(hit, explain=False)
    out = svc_mod.Memd._hit_out(hit, explain=True)
    assert out["explain"]["source"] == "doc_chunk"
    assert out["explain"]["boosts"]["doc_multiplier"] == 0.9


def test_search_reranker_reorders_and_counts_only_final_top_k(monkeypatch):
    cfg_mod, svc_mod = load_memd_modules(monkeypatch)
    store = FakeMemoryStore()
    rk = rerank.create("fake")
    memd = svc_mod.Memd(
        _make_settings(cfg_mod, reranker="fake", reranker_top_k=10),
        None,
        embed.create("fake", "fake", None),
        store=store,
        reranker=rk,
    )

    async def _run():
        await memd.save("broad-match", "project", "alpha", "alpha beta filler one two three four five six", "global")
        await memd.save("tight-match", "project", "alpha", "alpha beta gamma", "global")

        res = await memd.search("alpha beta", k=1, kinds=["memory"], explain=True, count_access=True)
        assert len(res) == 1
        assert res[0]["name"] == "tight-match"
        assert res[0]["explain"]["rerank_score"] > 0
        assert "pre_rerank_rank" in res[0]["explain"]

        counts = {r["name"]: r["access_count"] for r in store.rows.values()}
        assert counts["tight-match"] == 1
        assert counts["broad-match"] == 0

        # count_access=False must not increment access_count even when reranking.
        res_no_count = await memd.search("alpha beta", k=1, kinds=["memory"], count_access=False)
        assert len(res_no_count) == 1
        assert {r["name"]: r["access_count"] for r in store.rows.values()}["tight-match"] == 1

        # rerank=False bypasses reranker (used by hook_prompt to preserve latency budget).
        raw_hits = await memd._search("alpha beta", None, ("memory",), 1, count_access=False, rerank=False)
        assert len(raw_hits) == 1
        assert "rerank_score" not in (raw_hits[0].explain or {})

        # k=0 short-circuits without calling reranker.
        assert await memd._search("alpha beta", None, ("memory",), 0, count_access=False) == []

    asyncio.run(_run())


def test_search_reranker_single_hit_truncation_and_error_guards(monkeypatch):
    cfg_mod, svc_mod = load_memd_modules(monkeypatch)
    seen: list[tuple[str, list[str]]] = []

    class RecordingReranker:
        def __init__(self, scores):
            self._scores = scores

        def score(self, query, passages):
            seen.append((query, list(passages)))
            return self._scores(query, passages)

    store = FakeMemoryStore()

    async def _run():
        # Single-hit query still gets rerank_score & pre_rerank_rank.
        memd_one = svc_mod.Memd(
            _make_settings(cfg_mod, reranker="fake"),
            None,
            embed.create("fake", "fake", None),
            store=store,
            reranker=RecordingReranker(lambda q, p: [0.42]),
        )
        await memd_one.save("only-one", "project", "needle", ("y" * 2000) + ("x" * 3000), "global")
        res = await memd_one.search("y" * 2000, k=5, kinds=["memory"], explain=True)
        assert len(res) == 1
        assert res[0]["explain"]["pre_rerank_rank"] == 1
        assert res[0]["explain"]["rerank_score"] == 0.42
        assert len(seen[0][0]) == rerank.MAX_QUERY_CHARS
        assert len(seen[0][1][0]) == rerank.MAX_PASSAGE_CHARS

        # Mismatched score count fails explicitly.
        memd_bad_len = svc_mod.Memd(
            _make_settings(cfg_mod, reranker="fake"),
            None,
            embed.create("fake", "fake", None),
            store=store,
            reranker=RecordingReranker(lambda q, p: []),
        )
        with pytest.raises(MemdError, match="mismatched score count"):
            await memd_bad_len.search("needle", k=5, kinds=["memory"])

        # Non-finite score fails explicitly instead of emitting invalid JSON.
        memd_nan = svc_mod.Memd(
            _make_settings(cfg_mod, reranker="fake"),
            None,
            embed.create("fake", "fake", None),
            store=store,
            reranker=RecordingReranker(lambda q, p: [math.nan]),
        )
        with pytest.raises(MemdError, match="non-finite score"):
            await memd_nan.search("needle", k=5, kinds=["memory"])

    asyncio.run(_run())
