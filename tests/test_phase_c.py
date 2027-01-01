"""Unit tests for Phase C: CLI Markdown import, enhanced dream_report, and local wiki ingestion."""

from __future__ import annotations

import argparse
import asyncio
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from cli import memd_cli
from memd import dream, wiki_ingest
from memd.embed import FakeEmbedder
from tests.conftest import load_memd_modules
from tests.fake_store import FakeMemoryStore


# ── 1. CLI Markdown vault import ───────────────────────────────────────────


def test_parse_markdown_frontmatter_roundtrips_render_markdown() -> None:
    mem = {
        "name": "deploy-notes",
        "scope": "project:demo",
        "type": "project",
        "description": "How to deploy: step 1",
        "status": "active",
        "tags": ["ops", "ci-cd"],
        "expires_at": "2027-06-01T00:00:00+00:00",
        "updated_at": "2026-12-01T00:00:00+00:00",
        "body": "Run deploy script.\n\n---\n\nVerify healthz.",
    }
    md = memd_cli.render_markdown(mem)
    meta, body = memd_cli.parse_markdown_frontmatter(md)
    assert meta["name"] == "deploy-notes"
    assert meta["scope"] == "project:demo"
    assert meta["type"] == "project"
    assert meta["description"] == "How to deploy: step 1"
    assert meta["tags"] == ["ci-cd", "ops"]
    assert meta["expires_at"] == "2027-06-01T00:00:00+00:00"
    assert "---" in body
    assert body.endswith("Verify healthz.")


def test_cmd_import_dry_run_and_apply(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    (tmp_path / "new.md").write_text(
        "---\nname: new-mem\nscope: global\ntype: reference\ndescription: New fact\ntags: [alpha, beta]\n---\n\nBody text.\n",
        encoding="utf-8",
    )
    (tmp_path / "same.md").write_text(
        "---\nname: same-mem\nscope: global\ntype: reference\ndescription: Same fact\ntags: [one]\n---\n\nUnchanged body.\n",
        encoding="utf-8",
    )
    (tmp_path / "upd.md").write_text(
        "---\nname: upd-mem\nscope: global\ntype: project\ndescription: Updated desc\ntags:\n  - ops\n---\n\nNew body.\n",
        encoding="utf-8",
    )

    calls: list[tuple[str, dict]] = []

    def fake_rpc(op: str, args: dict | None = None, *, token: str, timeout: float = 10.0):
        a = args or {}
        calls.append((op, a))
        if op == "get":
            if a["name"] == "new-mem":
                raise memd_cli.CLIError("no memory named 'new-mem' in global")
            if a["name"] == "same-mem":
                return {
                    "name": "same-mem",
                    "scope": "global",
                    "type": "reference",
                    "description": "Same fact",
                    "body": "Unchanged body.",
                    "tags": ["one"],
                    "expires_at": None,
                }
            if a["name"] == "upd-mem":
                return {
                    "name": "upd-mem",
                    "scope": "global",
                    "type": "project",
                    "description": "Old desc",
                    "body": "Old body.",
                    "tags": ["ops"],
                    "expires_at": None,
                }
        return {"ok": True}

    monkeypatch.setattr(memd_cli, "read_token", lambda *a, **kw: "fake-token")
    monkeypatch.setattr(memd_cli, "rpc_call", fake_rpc)

    base_args = {
        "in_dir": str(tmp_path),
        "scope": None,
        "default_type": None,
        "reason": "cli import",
        "force": False,
        "timeout": 10.0,
        "json": True,
    }
    # Dry-run: zero save/update calls
    rc = memd_cli.cmd_import(argparse.Namespace(**base_args, apply=False))
    assert rc == 0
    assert not any(op in ("save", "update") for op, _ in calls)
    out = capsys.readouterr().out
    assert '"dry_run": true' in out
    assert '"create": 1' in out
    assert '"update": 1' in out
    assert '"unchanged": 1' in out

    # Apply: executes 1 save + 1 update
    calls.clear()
    rc = memd_cli.cmd_import(argparse.Namespace(**base_args, apply=True))
    assert rc == 0
    ops = [op for op, _ in calls]
    assert ops.count("save") == 1
    assert ops.count("update") == 1


def test_cmd_import_rejects_symlink_file_and_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    outside = tmp_path / "outside.md"
    outside.write_text("---\nname: x\nscope: global\ntype: reference\ndescription: d\n---\nbody\n", encoding="utf-8")
    vault = tmp_path / "vault"
    vault.mkdir()
    os.symlink(outside, vault / "evil.md")

    monkeypatch.setattr(memd_cli, "read_token", lambda *a, **kw: "fake-token")
    with pytest.raises(memd_cli.CLIError, match="symlink"):
        memd_cli._collect_import_files(str(vault))

    sym_root = tmp_path / "sym-vault"
    os.symlink(vault, sym_root)
    with pytest.raises(memd_cli.CLIError, match="symlink"):
        memd_cli._collect_import_files(str(sym_root))


# ── 2. Enhanced dream_report ───────────────────────────────────────────────


def test_find_suggested_links_filters_linked_and_range() -> None:
    active = [
        {"scope": "global", "name": "a", "body": "Links to [[causes:b]]"},
        {"scope": "global", "name": "b", "body": "B"},
        {"scope": "global", "name": "c", "body": "C"},
    ]
    pairs = [
        {"a_scope": "global", "a_name": "a", "a_type": "project", "a_description": "A",
         "b_scope": "global", "b_name": "b", "b_type": "project", "b_description": "B", "sim": 0.82},
        {"a_scope": "global", "a_name": "a", "a_type": "project", "a_description": "A",
         "b_scope": "global", "b_name": "c", "b_type": "project", "b_description": "C", "sim": 0.81},
        {"a_scope": "global", "a_name": "b", "a_type": "project", "a_description": "B",
         "b_scope": "global", "b_name": "c", "b_type": "project", "b_description": "C", "sim": 0.92},
        {"a_scope": "global", "a_name": "a", "a_type": "project", "a_description": "A",
         "b_scope": "global", "b_name": "c", "b_type": "project", "b_description": "C", "sim": 0.60},
    ]
    sug, total = dream.find_suggested_links(pairs, active, limit=10)
    assert total == 1
    assert sug[0]["a"]["name"] == "a"
    assert sug[0]["b"]["name"] == "c"
    assert sug[0]["similarity"] == 0.81


def test_find_stale_high_access() -> None:
    now = datetime(2026, 12, 31, tzinfo=timezone.utc)
    rows = [
        {"name": "hot-stale", "scope": "global", "type": "project", "description": "Hot",
         "updated_at": now - timedelta(days=120), "last_accessed_at": now - timedelta(days=1), "access_count": 20},
        {"name": "cold-stale", "scope": "global", "type": "project", "description": "Cold",
         "updated_at": now - timedelta(days=120), "last_accessed_at": None, "access_count": 1},
        {"name": "hot-fresh", "scope": "global", "type": "project", "description": "Fresh",
         "updated_at": now - timedelta(days=5), "last_accessed_at": now, "access_count": 50},
    ]
    flagged, total = dream.find_stale_high_access(rows, stale_days=90, min_access_count=5, now=now)
    assert total == 1
    assert [x["name"] for x in flagged] == ["hot-stale"]
    assert flagged[0]["access_count"] == 20


def test_dream_report_includes_new_fields(monkeypatch: pytest.MonkeyPatch) -> None:
    async def run() -> None:
        _cfg_mod, svc_mod = load_memd_modules(monkeypatch)
        st = FakeMemoryStore()
        settings = SimpleNamespace(
            dedup_threshold=0.92,
            hook_min_sim_memory=0.45,
            hook_min_sim_doc=0.45,
            max_chunks=400,
            max_text_bytes=1_000_000,
            reranker_top_k=40,
        )
        svc = svc_mod.Memd(pool=SimpleNamespace(), embedder=FakeEmbedder(), settings=settings, store=st)
        await svc.save("mem-a", "project", "Shared topic", "Some durable fact", "global")
        row = next(r for r in st.rows.values() if r["name"] == "mem-a")
        row["access_count"] = 12
        row["updated_at"] = datetime.now(timezone.utc) - timedelta(days=180)
        report = await svc.dream_report(scope="global")
        assert "suggested_links" in report
        assert "suggested_link_count" in report
        assert report["stale_high_access_count"] == 1
        assert report["stale_high_access_memories"][0]["name"] == "mem-a"

    asyncio.run(run())


# ── 3. Local wiki ingestion ────────────────────────────────────────────────


def test_wiki_html_to_text_and_format_page() -> None:
    html = (
        "<html><head><title>Runbook</title><style>body{color:red}</style></head>"
        "<body><script>alert(1)</script><h1>Deploy Steps</h1><p>Check health.</p>"
        "<ul><li>Step one</li><li>Step two</li></ul></body></html>"
    )
    page = wiki_ingest.format_wiki_page(
        wiki_rel="eng-wiki",
        page_rel="ops/runbook.html",
        raw_text=html,
        content_type="text/html",
    )
    assert page["uri"] == "wiki://eng-wiki/ops/runbook.html"
    assert page["title"] == "Runbook"
    assert "alert(1)" not in page["text"]
    assert "Hierarchy: eng wiki / ops / Runbook" in page["text"]
    assert "# Deploy Steps" in page["text"]
    assert "- Step one" in page["text"]


def test_wiki_discover_and_ingest_end_to_end(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    wiki_dir = tmp_path / "team-wiki"
    (wiki_dir / "architecture").mkdir(parents=True)
    (wiki_dir / "assets").mkdir()
    (wiki_dir / "assets" / "ignored.md").write_text("Ignored asset", encoding="utf-8")
    (wiki_dir / ".hidden.md").write_text("Hidden", encoding="utf-8")
    (wiki_dir / "architecture" / "overview.md").write_text(
        "---\ntitle: System Overview\ntags: [arch, backend]\nparent: Index\nupdated_at: 2026-12-01\n---\n\n"
        "API connects to Postgres.\n",
        encoding="utf-8",
    )
    (wiki_dir / "faq.html").write_text(
        "<html><head><title>FAQ</title></head><body><p>Common questions.</p></body></html>",
        encoding="utf-8",
    )
    os.symlink(wiki_dir / "faq.html", wiki_dir / "sym.html")

    async def run() -> None:
        _cfg_mod, svc_mod = load_memd_modules(monkeypatch)
        docs_db: dict[tuple[str, str], dict] = {}

        class _FakeDocStore:
            async def lookup_existing_document(self, uri: str, scope: str):
                return docs_db.get((uri, scope))

            async def store_document(
                self, existing, meta, url, scope, tags, note, parent_id, chunks, embs, updated_by=None
            ):
                final_url, title, _ct, content_hash = meta[0], meta[1], meta[2], meta[3]
                doc_id = existing["id"] if existing else f"doc-{len(docs_db) + 1}"
                row = {
                    "id": doc_id,
                    "url": url,
                    "final_url": final_url,
                    "title": title,
                    "scope": scope,
                    "content_hash": content_hash,
                    "status": "active",
                    "tags": tags,
                    "note": note,
                    "nchunks": len(chunks),
                    "fetched_at": datetime.now(timezone.utc),
                }
                docs_db[(url, scope)] = row
                return doc_id, ("refreshed" if existing else "ingested")

            async def mark_document_unchanged(self, existing, *_a, **_kw):
                return {"status": "unchanged", "document_id": existing["id"], "url": existing["final_url"]}

        settings = SimpleNamespace(
            docs_dir=str(tmp_path),
            local_max_files=100,
            dedup_threshold=0.92,
            hook_min_sim_memory=0.45,
            hook_min_sim_doc=0.45,
            max_chunks=400,
            max_text_bytes=1_000_000,
            reranker_top_k=40,
        )
        svc = svc_mod.Memd(pool=SimpleNamespace(), embedder=FakeEmbedder(), settings=settings, store=_FakeDocStore())
        res1 = await svc.ingest_wiki(path="team-wiki", scope="global", tags=["wiki"])
        assert res1["pages_found"] == 2
        assert res1["ingested"] == 2
        assert res1["skipped_limit_or_symlink"] == 1
        uris = {r.get("url") or r.get("final_url") for r in res1["results"]}
        assert "wiki://team-wiki/architecture/overview.md" in uris
        assert "wiki://team-wiki/faq.html" in uris

        # Second run without refresh skips existing pages
        res2 = await svc.ingest_wiki(path="team-wiki", scope="global", refresh=False)
        assert res2["ingested"] == 0
        assert res2["skipped_existing"] == 2

        # Third run with refresh=True counts unchanged pages explicitly
        res3 = await svc.ingest_wiki(path="team-wiki", scope="global", refresh=True)
        assert res3["ingested"] == 0
        assert res3["unchanged"] == 2

    asyncio.run(run())


def test_wiki_single_file_preserves_space_and_html_tables(tmp_path: Path) -> None:
    sub = tmp_path / "eng-wiki" / "ops"
    sub.mkdir(parents=True)
    f = sub / "runbook.md"
    f.write_text("# Runbook\n\nSteps here.\n", encoding="utf-8")
    pages, skipped = wiki_ingest.discover_wiki_pages(tmp_path, f, max_files=10)
    assert skipped == 0
    assert pages == [(f, "eng-wiki/ops", "runbook.md")]
    assert wiki_ingest.wiki_uri(pages[0][1], pages[0][2]) == "wiki://eng-wiki/ops/runbook.md"

    title, text = wiki_ingest.html_to_text(
        "<title>\n  My\n  Page\n</title><table><tr><td>A</td><td>B</td></tr></table>"
    )
    assert title == "My Page"
    assert "A" in text and "B" in text and "AB" not in text


def test_wiki_discover_enforces_scan_limit(tmp_path: Path) -> None:
    for i in range(5):
        (tmp_path / f"p{i}.md").write_text(f"# P{i}\n", encoding="utf-8")
    with pytest.raises(wiki_ingest.WikiIngestError, match="scan exceeded limit"):
        wiki_ingest.discover_wiki_pages(tmp_path, tmp_path, max_files=10, max_scan_entries=3)


def test_cmd_import_unsorted_tags_and_instant_normalization_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "note.md").write_text(
        "---\nname: note\nscope: global\ntype: reference\ndescription: Desc\ntags: [ci-cd, ops]\n"
        "expires_at: 2027-06-01T00:00:00+00:00\n---\n\nBody.\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(memd_cli, "read_token", lambda *a, **kw: "fake-token")
    monkeypatch.setattr(
        memd_cli,
        "rpc_call",
        lambda op, args=None, **kw: {
            "name": "note",
            "scope": "global",
            "type": "reference",
            "description": "Desc",
            "body": "Body.",
            "tags": ["ops", "ci-cd"],
            "expires_at": "2027-06-01T00:00:00Z",
            "supersedes": None,
        },
    )
    rc = memd_cli.cmd_import(
        argparse.Namespace(
            in_dir=str(tmp_path),
            scope=None,
            default_type=None,
            reason="cli import",
            force=False,
            apply=False,
            timeout=10.0,
            json=True,
        )
    )
    assert rc == 0
    assert '"unchanged": 1' in capsys.readouterr().out


def test_cmd_import_handles_invalid_utf8_and_non_404_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "bad.md").write_bytes(b"\xff\xfe\x00invalid")
    (tmp_path / "ok.md").write_text(
        "---\nname: ok\nscope: global\ntype: reference\ndescription: D\n---\nBody.\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(memd_cli, "read_token", lambda *a, **kw: "fake-token")

    def boom_rpc(op: str, args=None, **kw):
        raise memd_cli.CLIError("HTTP 404: route not found")

    monkeypatch.setattr(memd_cli, "rpc_call", boom_rpc)
    rc = memd_cli.cmd_import(
        argparse.Namespace(
            in_dir=str(tmp_path),
            scope=None,
            default_type=None,
            reason="cli import",
            force=False,
            apply=False,
            timeout=10.0,
            json=True,
        )
    )
    assert rc == 1
    out = capsys.readouterr().out
    assert '"error": 2' in out
    assert '"create": 0' in out


def test_dream_suggested_links_skips_unresolvable_cross_project() -> None:
    active = [
        {"scope": "project:a", "name": "x", "body": "X"},
        {"scope": "project:b", "name": "y", "body": "Y"},
    ]
    pairs = [
        {"a_scope": "project:a", "a_name": "x", "a_type": "project", "a_description": "X",
         "b_scope": "project:b", "b_name": "y", "b_type": "project", "b_description": "Y", "sim": 0.80},
    ]
    sug, total = dream.find_suggested_links(pairs, active, limit=10)
    assert total == 0
    assert sug == []


def test_find_stale_high_access_naive_now_and_last_accessed() -> None:
    naive_now = datetime(2026, 12, 31)
    rows = [
        {"name": "h", "scope": "global", "type": "project", "description": "H",
         "updated_at": datetime(2026, 1, 1), "last_accessed_at": datetime(2026, 12, 1), "access_count": 5},
    ]
    flagged, total = dream.find_stale_high_access(rows, stale_days=90, min_access_count=5, now=naive_now)
    assert total == 1
    assert flagged[0]["last_accessed_at"].endswith("+00:00")
