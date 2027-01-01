"""Tests for memd.search and memd.inbox helpers."""

from datetime import datetime, timezone
from pathlib import Path
import pytest

from memd import inbox, search


def test_tsquery_from_dedupes_and_filters_short_words():
    assert search.tsquery_from("A pgvector & Postgres pgvector!") == "pgvector | postgres"
    assert search.tsquery_from("a ! ?") == ""


def test_rrf_prefers_items_in_multiple_rankings():
    scores = search.rrf([["a", "b"], ["b", "c"]])
    assert scores["b"] > scores["a"] > scores["c"]


def test_scope_filter():
    assert search.scope_filter(None) == ("TRUE", [])
    assert search.scope_filter("global") == ("scope = 'global'", [])
    assert search.scope_filter("project:demo") == ("scope IN ('global', %s)", ["project:demo"])


def test_boost_favors_project_and_memories():
    now = datetime.now(timezone.utc)
    mem_score = search.boost_detail("memory", 1.0, {"scope": "project:p", "type": "feedback", "updated_at": now, "access_count": 5}, "project:p", now=now)[0]
    doc_score = search.boost_detail("doc", 1.0, {"scope": "project:p"}, "project:p", now=now)[0]
    assert mem_score > doc_score


def test_inbox_map_path_prevents_traversal(tmp_path: Path):
    host_root = tmp_path / "host"
    container_root = tmp_path / "container"
    host_root.mkdir()
    container_root.mkdir()

    mapped = inbox.map_path(str(host_root / "proj" / "s.jsonl"), str(host_root), str(container_root))
    assert mapped == (container_root / "proj" / "s.jsonl").resolve()

    with pytest.raises(inbox.TranscriptPathError):
        inbox.map_path(str(tmp_path / "outside.jsonl"), str(host_root), str(container_root))

    with pytest.raises(inbox.TranscriptPathError):
        inbox.map_path(str(host_root / ".." / "escape.jsonl"), str(host_root), str(container_root))


def test_inbox_excerpt_filters_meta_and_truncates(tmp_path: Path):
    p = tmp_path / "session.jsonl"
    p.write_text(
        '{"type":"user","message":{"content":"<system-reminder>ignore</system-reminder>Hello world"}}\n'
        '{"type":"assistant","isMeta":true,"message":{"content":"meta"}}\n'
        '{"type":"assistant","message":{"content":[{"type":"text","text":"Reply body"}]}}\n'
    )
    out = inbox.excerpt(p, max_chars=500)
    assert "ignore" not in out
    assert "meta" not in out
    assert "[user] Hello world" in out
    assert "[assistant] Reply body" in out

    short = inbox.excerpt(p, max_chars=20)
    assert "[… middle of session omitted …]" in short


def test_inbox_excerpt_rejects_symlink_and_oversized(tmp_path: Path):
    target = tmp_path / "real.jsonl"
    target.write_text('{"type":"user","message":{"content":"hello world"}}\n')
    link = tmp_path / "link.jsonl"
    link.symlink_to(target)

    with pytest.raises(inbox.TranscriptPathError, match="symlink"):
        inbox.excerpt(link)

    with pytest.raises(inbox.TranscriptPathError, match="exceeds"):
        inbox.excerpt(target, max_file_bytes=10)
