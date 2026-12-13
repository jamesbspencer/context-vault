"""Tests for memd.dream consolidation report helpers."""

import ast
from pathlib import Path
import pytest

from memd import dream

SERVER_PATH = Path(__file__).resolve().parent.parent / "memd" / "server.py"


def test_validate_similarity_threshold():
    assert dream.validate_similarity_threshold(0.82) == 0.82
    assert dream.validate_similarity_threshold(1) == 1.0
    assert dream.validate_similarity_threshold(0.5) == 0.5

    for bad in (True, False, "0.8", None, 0.49, 1.01, float("nan"), float("inf"), float("-inf")):
        with pytest.raises(ValueError):
            dream.validate_similarity_threshold(bad)


def test_find_broken_links_respects_scope_and_self_links():
    rows = [
        {"name": "global-rule", "scope": "global", "body": "See [[missing-global]], [[global-rule]], [[---]], [[   ]]."},
        {
            "name": "proj-note",
            "scope": "project:demo",
            "body": "Uses [[Global Rule]], [[proj-sibling]], [[other-proj-only]], [[archived-target]], and [[missing-a]] [[missing-a]].",
        },
        {"name": "proj-sibling", "scope": "project:demo", "body": "Clean body."},
        {"name": "other-proj-only", "scope": "project:other", "body": "In another project."},
    ]
    # Note: 'archived-target' is absent from active_keys so it must be flagged as broken.
    active_keys = {(r["scope"], r["name"]) for r in rows}

    broken, total = dream.find_broken_links(rows, active_keys, limit=50)
    assert total == 4
    assert broken == [
        {"source_name": "global-rule", "source_scope": "global", "missing_target": "missing-global"},
        {"source_name": "proj-note", "source_scope": "project:demo", "missing_target": "archived-target"},
        {"source_name": "proj-note", "source_scope": "project:demo", "missing_target": "missing-a"},
        {"source_name": "proj-note", "source_scope": "project:demo", "missing_target": "other-proj-only"},
    ]

    # Cap limits returned list while preserving exact total count
    capped, total2 = dream.find_broken_links(rows, active_keys, limit=2)
    assert total2 == 4
    assert len(capped) == 2


def test_daydream_prompt_formats_dream_report_call():
    tree = ast.parse(SERVER_PATH.read_text(encoding="utf-8"))
    daydream_str = None
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for t in node.targets:
                if isinstance(t, ast.Name) and t.id == "DAYDREAM":
                    daydream_str = ast.literal_eval(node.value)
    assert isinstance(daydream_str, str)

    rendered_all = daydream_str.format(status="", focus_line="", scope_arg="()")
    assert "memd_dream_report()" in rendered_all
    assert "memd_list()" in rendered_all

    rendered_scoped = daydream_str.format(status="", focus_line="", scope_arg="(scope='project:demo')")
    assert "memd_dream_report(scope='project:demo')" in rendered_scoped
    assert "memd_list(scope='project:demo')" in rendered_scoped
