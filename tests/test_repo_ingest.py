"""Tests for repository and git-history ingestion (`memd.repo_ingest` and `Memd.ingest_repo`)."""

from __future__ import annotations

import asyncio
import shutil
import subprocess
from pathlib import Path

import pytest

from memd import embed, repo_ingest
from memd.errors import MemdError
from memd.policy import Principal
from tests.conftest import load_memd_modules


class _FakeDocStore:
    def __init__(self):
        self.docs: dict[tuple[str, str], dict] = {}
        self._seq = 0

    async def lookup_existing_document(self, url: str, scope: str):
        return self.docs.get((url, scope))

    async def mark_document_unchanged(
        self,
        existing,
        *,
        title,
        final_url,
        tags,
        note,
        etag=None,
        last_modified=None,
        links=None,
        update_http_meta=False,
        updated_by=None,
    ):
        return {
            "status": "unchanged",
            "document_id": existing["id"],
            "title": title,
            "url": final_url,
            "chunks": existing["nchunks"],
        }

    async def store_document(self, existing, meta, url, scope, tags, note, parent_id, chunks, embs, updated_by=None):
        if existing is not None:
            doc_id = existing["id"]
            status = "refreshed"
        else:
            self._seq += 1
            doc_id = f"00000000-0000-0000-0000-{self._seq:012d}"
            status = "ingested"
        self.docs[(url, scope)] = {
            "id": doc_id,
            "url": url,
            "final_url": meta[0],
            "title": meta[1],
            "status": "active",
            "content_hash": meta[3],
            "nchunks": len(chunks),
        }
        return doc_id, status


def _make_settings(cfg_mod, docs_dir: Path, **overrides):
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
        docs_dir=str(docs_dir),
        local_max_files=100,
        hook_min_sim_memory=0.65,
        hook_min_sim_doc=0.70,
        dedup_threshold=0.95,
        max_chunks=400,
        max_text_bytes=1_000_000,
    )
    base.update(overrides)
    return cfg_mod.Settings(**base)


def _init_git_repo(repo_dir: Path) -> None:
    subprocess.run(["git", "init", str(repo_dir)], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    subprocess.run(["git", "-C", str(repo_dir), "config", "user.name", "Test Author"], check=True)
    subprocess.run(["git", "-C", str(repo_dir), "config", "user.email", "author@example.com"], check=True)
    subprocess.run(["git", "-C", str(repo_dir), "add", "-A"], check=True)
    subprocess.run(
        ["git", "-C", str(repo_dir), "commit", "-m", "feat: add architecture docs\n\nInitial design notes."],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def test_discover_repo_files_prioritizes_and_excludes(tmp_path: Path):
    repo = tmp_path / "my-repo"
    (repo / "docs" / "adr").mkdir(parents=True)
    (repo / "node_modules" / "pkg").mkdir(parents=True)
    (repo / ".git").mkdir(parents=True)
    (repo / ".hidden").mkdir(parents=True)

    (repo / "README.md").write_text("# My Repo\n\nOverview.")
    (repo / "docs" / "adr" / "0001-design.md").write_text("# ADR 0001\n\nDecision.")
    (repo / "docs" / "guide.md").write_text("# Guide\n\nUsage.")
    (repo / "notes.md").write_text("# Notes\n\nMisc.")
    (repo / "app.py").write_text("print('hello')\n")
    (repo / "ignored.md").write_text("# Ignored\n")
    (repo / ".env").write_text("SECRET=123\n")
    (repo / "server.key").write_text("KEYDATA\n")
    (repo / "credentials.json").write_text("{}\n")
    (repo / "package-lock.json").write_text("{}\n")
    (repo / "node_modules" / "pkg" / "README.md").write_text("# Vendor\n")
    (repo / ".hidden" / "secret.md").write_text("# Hidden\n")
    (repo / ".gitignore").write_text("ignored.md\n")

    link = repo / "escape.md"
    outside = tmp_path / "outside.md"
    outside.write_text("# Outside\n")
    link.symlink_to(outside)

    entries, skipped = repo_ingest.discover_repo_files(repo, tmp_path, include_code=False, max_files=20)
    rels = [r for _, _, r in entries]
    assert skipped == 0
    assert rels == ["README.md", "docs/adr/0001-design.md", "docs/guide.md", "notes.md"]

    entries_code, _ = repo_ingest.discover_repo_files(repo, tmp_path, include_code=True, max_files=20)
    rels_code = [r for _, _, r in entries_code]
    assert rels_code[-1] == "app.py"
    assert "package-lock.json" not in rels_code
    assert "credentials.json" not in rels_code


def test_read_repo_file_blocks_binary_and_symlink(tmp_path: Path):
    repo = tmp_path / "r"
    repo.mkdir()
    bin_file = repo / "bad.md"
    bin_file.write_bytes(b"hello\x00world")
    with pytest.raises(repo_ingest.RepoIngestError, match="binary"):
        repo_ingest.read_repo_file(bin_file, tmp_path, 1024, rel_to_root="r/bad.md")

    real = tmp_path / "real.md"
    real.write_text("# Real\n\nText.")
    sym = repo / "sym.md"
    sym.symlink_to(real)
    with pytest.raises(repo_ingest.RepoIngestError, match="symlink"):
        repo_ingest.read_repo_file(sym, tmp_path, 1024, rel_to_root="r/sym.md")


@pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")
def test_read_git_history_omits_email(tmp_path: Path):
    repo = tmp_path / "demo"
    repo.mkdir()
    (repo / "README.md").write_text("# Demo\n")
    _init_git_repo(repo)

    head, title, text, count = repo_ingest.read_git_history(repo, "demo", max_commits=10)
    assert head
    assert count == 1
    assert "demo" in title
    assert "feat: add architecture docs" in text
    assert "Test Author" in text
    assert "author@example.com" not in text


@pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")
def test_ingest_repo_end_to_end_and_rbac(monkeypatch, tmp_path: Path):
    cfg_mod, svc_mod = load_memd_modules(monkeypatch)
    repo = tmp_path / "proj"
    repo.mkdir()
    (repo / "README.md").write_text("# Proj\n\nArchitecture overview for proj.")
    (repo / "app.py").write_text("def hello():\n    return 'world'\n")
    _init_git_repo(repo)

    store = _FakeDocStore()
    memd = svc_mod.Memd(_make_settings(cfg_mod, tmp_path), None, embed.create("fake", "fake", None), store=store)

    async def _run():
        res = await memd.ingest_repo("proj", scope="project:proj", tags=["repo"], include_history=True)
        assert res["count"] == 1
        assert res["files"][0]["url"] == "repo://proj/README.md"
        assert res["files"][0]["status"] == "ingested"
        assert res["history"]["url"] == "repo://proj/git-history"
        assert res["history"]["commits"] == 1
        assert "history_warning" not in res

        # Re-running without refresh skips existing files and history.
        res2 = await memd.ingest_repo("proj", scope="project:proj", include_history=True)
        assert res2["by_status"] == {"exists": 1}
        assert res2["history"]["status"] == "exists"

        # Refresh with unchanged content reports unchanged.
        res3 = await memd.ingest_repo("proj", scope="project:proj", refresh=True, include_history=True)
        assert res3["by_status"] == {"unchanged": 1}
        assert res3["history"]["status"] == "unchanged"

        # Reject traversal / absolute paths.
        with pytest.raises(MemdError):
            await memd.ingest_repo("../outside", scope="project:proj")

        # Reject read-only tokens.
        ro = Principal(user_id="u1", slug="alice", instance_role="member", read_only=True)
        with pytest.raises(MemdError, match="read-only"):
            await memd.with_principal(ro).ingest_repo("proj", scope="project:proj")

    asyncio.run(_run())


def test_ingest_repo_non_git_dir_warns_gracefully(monkeypatch, tmp_path: Path):
    cfg_mod, svc_mod = load_memd_modules(monkeypatch)
    plain = tmp_path / "plain"
    plain.mkdir()
    (plain / "README.md").write_text("# Plain\n\nDocs without git.")

    store = _FakeDocStore()
    memd = svc_mod.Memd(_make_settings(cfg_mod, tmp_path), None, embed.create("fake", "fake", None), store=store)

    async def _run():
        res = await memd.ingest_repo("plain", scope="global", include_history=True)
        assert res["count"] == 1
        assert "history" not in res
        assert "not a git repository" in res["history_warning"]

    asyncio.run(_run())


def test_is_git_repo_rejects_gitdir_file_and_symlinked_metadata(tmp_path: Path):
    repo_file = tmp_path / "file-git"
    repo_file.mkdir()
    (repo_file / ".git").write_text("gitdir: /etc\n")
    assert not repo_ingest._is_git_repo(repo_file)

    repo_sym = tmp_path / "sym-git"
    (repo_sym / ".git").mkdir(parents=True)
    target = tmp_path / "real-config"
    target.write_text("[core]\n")
    (repo_sym / ".git" / "config").symlink_to(target)
    assert not repo_ingest._is_git_repo(repo_sym)


def test_gitignore_dir_only_and_negation_rules(tmp_path: Path):
    repo = tmp_path / "gi-repo"
    (repo / "logs").mkdir(parents=True)
    (repo / "logs" / "keep.md").write_text("# Keep\n")
    (repo / "docs").mkdir(parents=True)
    (repo / "docs" / "guide.md").write_text("# Guide\n")
    (repo / "top.md").write_text("# Top\n")
    (repo / ".gitignore").write_text("logs/\n!logs/keep.md\n/*.md\n")

    entries, skipped = repo_ingest.discover_repo_files(repo, tmp_path, include_code=False, max_files=20)
    rels = [r for _, _, r in entries]
    assert skipped == 0
    assert rels == ["docs/guide.md"]


def test_discover_repo_files_prioritizes_when_capped(tmp_path: Path):
    repo = tmp_path / "cap"
    (repo / "docs" / "adr").mkdir(parents=True)
    (repo / "notes").mkdir(parents=True)
    (repo / "README.md").write_text("# Root\n")
    (repo / "docs" / "adr" / "0001.md").write_text("# ADR\n")
    (repo / "notes" / "z.md").write_text("# Z\n")

    entries, skipped = repo_ingest.discover_repo_files(repo, tmp_path, include_code=False, max_files=2)
    rels = [r for _, _, r in entries]
    assert rels == ["README.md", "docs/adr/0001.md"]
    assert skipped == 1


def test_read_repo_file_respects_include_code(tmp_path: Path):
    repo = tmp_path / "code-repo"
    repo.mkdir()
    py = repo / "app.py"
    py.write_text("def f():\n    return 1\n")

    with pytest.raises(repo_ingest.RepoIngestError, match="unsupported"):
        repo_ingest.read_repo_file(py, tmp_path, 1024, rel_to_root="code-repo/app.py", include_code=False)

    title, ctype, text = repo_ingest.read_repo_file(py, tmp_path, 1024, rel_to_root="code-repo/app.py", include_code=True)
    assert title == "app.py"
    assert ctype == "text/x-python"
    assert "return 1" in text


def test_git_absent_fallback_and_warning(monkeypatch, tmp_path: Path):
    cfg_mod, svc_mod = load_memd_modules(monkeypatch)
    repo = tmp_path / "nogit"
    (repo / ".git").mkdir(parents=True)
    (repo / "README.md").write_text("# No Git\n\nBody text.")
    monkeypatch.setattr(repo_ingest.shutil, "which", lambda name: None)

    store = _FakeDocStore()
    memd = svc_mod.Memd(_make_settings(cfg_mod, tmp_path), None, embed.create("fake", "fake", None), store=store)

    async def _run():
        res = await memd.ingest_repo("nogit", scope="global", include_history=True)
        assert res["count"] == 1
        assert "history" not in res
        assert "not installed" in res["history_warning"]

    asyncio.run(_run())
