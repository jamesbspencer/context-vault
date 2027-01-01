"""Regression tests for the whole-repo audit fixes (no database required)."""

from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path
import threading
import time
import types
from typing import Any

import pytest

from cli import memd_cli
from conftest import load_memd_modules
from fake_store import FakeMemoryStore
from memd import embed, inbox, repo_ingest
from memd.errors import MemdError
from memd.policy import BOOTSTRAP_ADMIN, Principal


def _settings(**over: Any) -> types.SimpleNamespace:
    base: dict[str, Any] = {
        "dedup_threshold": 0.95,
        "max_chunks": 400,
        "max_text_bytes": 1_000_000,
        "local_max_files": 100,
        "reranker_top_k": 40,
        "docs_dir": "/nonexistent",
    }
    return types.SimpleNamespace(**{**base, **over})


def _service(monkeypatch: pytest.MonkeyPatch, store: Any, principal: Principal | None = None, **settings: Any):
    _cfg, svc_mod = load_memd_modules(monkeypatch)
    return svc_mod.Memd(_settings(**settings), None, embed.FakeEmbedder(), store=store, principal=principal)


# ── connection pool ────────────────────────────────────────────────────────


def test_search_resolves_team_projects_on_the_callers_connection(monkeypatch: pytest.MonkeyPatch) -> None:
    """A second pool checkout while holding one deadlocks the pool under concurrent hook prompts."""
    seen: list[Any] = []

    class _Store:
        async def get_team_projects(self, conn: Any = None) -> dict[str, str]:
            seen.append(conn)
            return {"app": "core"}

        async def hybrid_search(self, **kw: Any) -> list[Any]:
            assert kw["allowed_scopes"] == frozenset({"project:app", "team:core", "global"})
            return []

    svc = _service(monkeypatch, _Store(), BOOTSTRAP_ADMIN)
    conn = object()
    asyncio.run(svc._search("query", "project:app", ("memory",), 5, conn=conn, qvec=[0.0]))
    assert seen == [conn]


# ── history privacy ────────────────────────────────────────────────────────


def test_history_and_restore_hide_versions_from_private_scopes(monkeypatch: pytest.MonkeyPatch) -> None:
    alice = Principal(user_id="a", slug="alice", instance_role="member", team_roles={"core": "editor"})
    bob = Principal(user_id="b", slug="bob", instance_role="member", team_roles={"core": "editor"})
    root = Principal(user_id="r", slug="root", instance_role="admin")
    svc = _service(monkeypatch, FakeMemoryStore(), alice)

    async def run() -> None:
        await svc.save("plan", "project", "draft", "PRIVATE-DRAFT", "user:alice")
        await svc.update("plan", "user:alice", body="public text", reason="clean up")
        await svc.move("plan", "share", from_scope="user:alice", to_scope="team:core")
        await svc.update("plan", "team:core", body="public text v2", reason="edit")

        mine = await svc.history("plan", "team:core")
        assert [v["snapshot"]["scope"] for v in mine["versions"]] == ["team:core", "user:alice", "user:alice"]
        private_version = mine["versions"][-1]["version"]

        for other in (bob, root):
            view = svc.with_principal(other)
            for scope in ("team:core", None):
                theirs = await view.history("plan", scope)
                assert [v["snapshot"]["scope"] for v in theirs["versions"]] == ["team:core"]
                assert "PRIVATE-DRAFT" not in json.dumps(theirs, default=str)
            with pytest.raises(MemdError, match="does not belong"):
                await view.restore("plan", private_version, "team:core")

        restored = await svc.restore("plan", private_version, "team:core")
        assert restored["status"] == "updated"

    asyncio.run(run())


def test_history_hides_reasons_that_describe_a_private_destination(monkeypatch: pytest.MonkeyPatch) -> None:
    alice = Principal(user_id="a", slug="alice", instance_role="member", team_roles={"core": "editor"})
    bob = Principal(user_id="b", slug="bob", instance_role="member", team_roles={"core": "viewer"})
    svc = _service(monkeypatch, FakeMemoryStore(), alice)

    async def run() -> None:
        await svc.save("plan", "project", "draft", "text", "team:core")
        await svc.update("plan", "team:core", body="text 2", reason="normal edit")
        await svc.move("plan", "PRIVATE REASON", from_scope="team:core", to_scope="user:alice", new_name="secret-name")
        await svc.move("secret-name", "back", from_scope="user:alice", to_scope="team:core", new_name="plan")
        assert "PRIVATE REASON" in str(await svc.history("plan", "team:core"))
        theirs = await svc.with_principal(bob).history("plan", "team:core")
        assert "PRIVATE REASON" not in str(theirs)
        assert "secret-name" not in str(theirs)
        assert [v["reason"] for v in theirs["versions"]] == ["moved to a scope you can't read", "normal edit"]

    asyncio.run(run())


def test_save_creates_memories_with_a_status(monkeypatch: pytest.MonkeyPatch) -> None:
    svc = _service(monkeypatch, FakeMemoryStore(), BOOTSTRAP_ADMIN)
    saved = asyncio.run(svc.save("old", "project", "d", "b", "global", status="archived"))
    assert saved["memory"]["status"] == "archived"
    with pytest.raises(MemdError, match="status must be one of"):
        asyncio.run(svc.save("bad", "project", "d", "b", "global", status="deleted"))


# ── forward links ──────────────────────────────────────────────────────────


def test_links_to_memories_created_or_renamed_later_are_connected(monkeypatch: pytest.MonkeyPatch) -> None:
    svc = _service(monkeypatch, FakeMemoryStore(), BOOTSTRAP_ADMIN)

    async def run() -> None:
        await svc.save("source", "project", "src", "see [[causes:Later Note]] and [[renamed]]", "project:app")
        await svc.save("other", "project", "other", "see [[later-note]]", "project:other")
        await svc.save("later-note", "project", "later", "body", "project:app")
        assert (await svc.get("source"))["links_to"] == ["project:app/later-note"]
        assert (await svc.get("other"))["links_to"] == []
        await svc.save("old-name", "project", "x", "body two", "project:app")
        await svc.move("old-name", "rename", from_scope="project:app", new_name="renamed")
        assert (await svc.get("source"))["links_to"] == ["project:app/later-note", "project:app/renamed"]

    asyncio.run(run())


# ── transcripts ────────────────────────────────────────────────────────────


def test_excerpt_skips_valid_json_lines_of_the_wrong_shape(tmp_path: Path) -> None:
    path = tmp_path / "s.jsonl"
    path.write_text(
        "\n".join(
            [
                "null",
                "[1, 2]",
                '"text"',
                "[" * 200_000,
                '{"type": "user", "message": "not an object"}',
                '{"type": "user", "message": {"content": [{"type": "text", "text": 5}]}}',
                '{"type": "user", "message": {"content": "hello"}}',
            ]
        ),
        encoding="utf-8",
    )
    assert inbox.excerpt(path) == "[user] hello"


# ── embedding priority ─────────────────────────────────────────────────────


def test_query_embedding_goes_before_the_next_ingest_batch() -> None:
    order: list[str] = []
    first_batch_running = threading.Event()

    class _Vec(list):
        def tolist(self) -> list[float]:
            return list(self)

    class _Model:
        def embed(self, texts: list[str], batch_size: int | None = None):
            is_query = batch_size is None
            order.append("query" if is_query else "batch")
            if not is_query:
                first_batch_running.set()
                time.sleep(0.05)
            return [_Vec([0.0]) for _ in texts]

    emb = object.__new__(embed.FastEmbedder)
    emb._model = _Model()
    emb._gate = embed._QueryFirstGate()
    worker = threading.Thread(target=emb.passages, args=(["x"] * (embed._BATCH * 8),))
    worker.start()
    assert first_batch_running.wait(5)
    emb.query("prompt")
    worker.join(10)
    assert order.index("query") == 1
    assert order.count("batch") == 8


def test_passage_batches_run_in_arrival_order_and_are_not_starved_by_queries() -> None:
    gate = embed._QueryFirstGate()
    stop = threading.Event()

    def query_forever() -> None:
        while not stop.is_set():
            with gate.query():
                time.sleep(0.002)

    queries = [threading.Thread(target=query_forever) for _ in range(3)]
    for t in queries:
        t.start()
    try:
        time.sleep(0.05)
        done = threading.Event()

        def batch() -> None:
            with gate.batch():
                done.set()

        threading.Thread(target=batch).start()
        assert done.wait(1), "a batch never ran while queries kept coming"
    finally:
        stop.set()
        for t in queries:
            t.join(5)

    order: list[str] = []
    started = threading.Event()

    def ingest() -> None:
        for i in range(6):
            with gate.batch():
                order.append(f"ingest-{i}")
                started.set()
                time.sleep(0.05)

    def save() -> None:
        with gate.batch():
            order.append("save")

    a = threading.Thread(target=ingest)
    a.start()
    assert started.wait(5)
    b = threading.Thread(target=save)
    b.start()
    a.join(10)
    b.join(10)
    assert order.index("save") == 1


# ── CLI import ─────────────────────────────────────────────────────────────


def _md(name: str, status: str | None) -> str:
    status_line = f"status: {status}\n" if status else ""
    return f"---\nname: {name}\nscope: global\ntype: reference\ndescription: d\n{status_line}---\n\nBody.\n"


def _import(monkeypatch: pytest.MonkeyPatch, root: Path, existing: dict[str, str], save_result: dict | None = None):
    calls: list[tuple[str, dict]] = []

    def fake_rpc(op: str, args: dict | None = None, *, token: str, timeout: float = 10.0):
        a = args or {}
        if op != "get":
            calls.append((op, a))
            return (save_result if op == "save" else None) or {"status": "ok"}
        if a["name"] not in existing:
            raise memd_cli.CLIError(f"no memory named '{a['name']}' in scope global")
        return {
            "name": a["name"], "scope": "global", "type": "reference", "description": "d", "body": "Body.",
            "tags": [], "status": existing[a["name"]],
        }

    monkeypatch.setattr(memd_cli, "read_token", lambda *a, **kw: "fake-token")
    monkeypatch.setattr(memd_cli, "rpc_call", fake_rpc)
    rc = memd_cli.cmd_import(
        argparse.Namespace(
            in_dir=str(root), scope=None, default_type=None, reason="cli import", force=False,
            timeout=10.0, json=True, apply=True,
        )
    )
    return rc, calls


def test_import_keeps_archived_status_for_new_and_existing_memories(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "a.md").write_text(_md("new-archived", "archived"), encoding="utf-8")
    (tmp_path / "b.md").write_text(_md("was-active", "archived"), encoding="utf-8")
    (tmp_path / "c.md").write_text(_md("still-archived", None), encoding="utf-8")
    rc, calls = _import(monkeypatch, tmp_path, {"was-active": "active", "still-archived": "archived"})
    assert rc == 0
    assert [(op, a["name"], a.get("status")) for op, a in calls] == [
        ("save", "new-archived", "archived"),
        ("update", "was-active", "archived"),
    ]
    assert json.loads(capsys.readouterr().out)["counts"] == {"create": 1, "update": 1, "unchanged": 1, "error": 0}


def test_import_reports_bad_status_and_refused_duplicates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "bad.md").write_text(_md("bad", "deleted"), encoding="utf-8")
    (tmp_path / "dup.md").write_text(_md("dup", None), encoding="utf-8")
    rc, calls = _import(
        monkeypatch, tmp_path, {}, {"status": "duplicate", "existing": {"scope": "global", "name": "twin"}}
    )
    assert rc == 1
    assert [op for op, _ in calls] == ["save"]
    errors = {i["file"]: i["error"] for i in json.loads(capsys.readouterr().out)["items"]}
    assert "status must be one of" in errors["bad.md"]
    assert "global/twin" in errors["dup.md"]


# ── docs mount ─────────────────────────────────────────────────────────────


@pytest.mark.parametrize("op", ["ingest_local", "ingest_repo", "ingest_wiki"])
def test_docs_mount_ingestion_is_admin_only(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, op: str) -> None:
    (tmp_path / "note.md").write_text("# Shared\n\nText", encoding="utf-8")
    alice = Principal(user_id="a", slug="alice", instance_role="member")
    svc = _service(monkeypatch, FakeMemoryStore(), alice, docs_dir=str(tmp_path))
    with pytest.raises(MemdError, match="admin privileges required"):
        asyncio.run(getattr(svc, op)("", scope="user:alice"))


class _DocStore:
    """Documents only, with the same statuses as memd.documents."""

    def __init__(self) -> None:
        self.docs: dict[tuple[str, str], dict[str, Any]] = {}
        self.fail_on = ""

    async def lookup_existing_document(self, uri: str, scope: str):
        if self.fail_on and self.fail_on in uri:
            raise RuntimeError("storage hiccup")
        return self.docs.get((uri, scope))

    async def store_document(self, existing, meta, url, scope, tags, note, parent_id, chunks, embs, updated_by=None):
        old_tags = existing["tags"] if existing else []
        doc_id = existing["id"] if existing else f"doc-{len(self.docs) + 1}"
        self.docs[(url, scope)] = {
            "id": doc_id, "title": meta[1], "final_url": meta[0], "content_hash": meta[3], "status": "active",
            "tags": old_tags if tags is None else tags, "nchunks": len(chunks),
        }
        return doc_id, "refreshed" if existing else "ingested"

    async def mark_document_unchanged(self, existing, *, tags=None, **_kw):
        if tags is not None:
            existing["tags"] = tags
        return {
            "status": "unchanged", "document_id": existing["id"], "title": existing["title"],
            "url": existing["final_url"], "chunks": existing["nchunks"],
        }


def test_wiki_refresh_keeps_tags_and_counts_refreshed_pages(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    wiki = tmp_path / "wiki"
    wiki.mkdir()
    (wiki / "a.md").write_text("# A\n\nOne", encoding="utf-8")
    (wiki / "b.md").write_text("# B\n\nTwo", encoding="utf-8")
    store = _DocStore()
    svc = _service(monkeypatch, store, docs_dir=str(tmp_path))

    def tags() -> list[list[str]]:
        return [d["tags"] for d in store.docs.values()]

    async def run() -> None:
        await svc.ingest_wiki("wiki", tags=["ops"])
        assert tags() == [["ops"], ["ops"]]
        (wiki / "a.md").write_text("# A\n\nChanged", encoding="utf-8")
        res = await svc.ingest_wiki("wiki", refresh=True)
        assert (res["ingested"], res["refreshed"], res["unchanged"]) == (0, 1, 1)
        assert tags() == [["ops"], ["ops"]]
        await svc.ingest_wiki("wiki", tags=[], refresh=True)
        assert tags() == [[], []]

    asyncio.run(run())


def test_wiki_import_continues_after_an_unexpected_page_error(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    wiki = tmp_path / "wiki"
    wiki.mkdir()
    for name in ("a", "b", "c"):
        (wiki / f"{name}.md").write_text(f"# {name}\n\nText {name}", encoding="utf-8")
    store = _DocStore()
    store.fail_on = "b.md"
    svc = _service(monkeypatch, store, docs_dir=str(tmp_path))
    res = asyncio.run(svc.ingest_wiki("wiki"))
    assert (res["ingested"], res["failed"]) == (2, 1)
    assert [r for r in res["results"] if r["status"] == "error"] == [
        {"uri": "wiki://wiki/b.md", "status": "error", "error": "RuntimeError"}
    ]


def test_wiki_refresh_merges_new_page_tags_into_stored_tags(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    wiki = tmp_path / "wiki"
    wiki.mkdir()
    page = wiki / "a.md"
    page.write_text("# A\n\nOne", encoding="utf-8")
    store = _DocStore()
    svc = _service(monkeypatch, store, docs_dir=str(tmp_path))

    async def run() -> None:
        await svc.ingest_wiki("wiki", tags=["ops"])
        page.write_text("---\ntags: [infra]\n---\n\n# A\n\nTwo", encoding="utf-8")
        await svc.ingest_wiki("wiki", refresh=True)
        assert [d["tags"] for d in store.docs.values()] == [["ops", "infra"]]

    asyncio.run(run())


def test_wiki_refresh_at_the_tag_limit_keeps_the_callers_tags(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    wiki = tmp_path / "wiki"
    wiki.mkdir()
    page_tags = ", ".join(f"t{i}" for i in range(32))
    (wiki / "a.md").write_text(f"---\ntags: [{page_tags}]\n---\n\n# A\n\nOne", encoding="utf-8")
    store = _DocStore()
    svc = _service(monkeypatch, store, docs_dir=str(tmp_path))

    async def run() -> None:
        await svc.ingest_wiki("wiki", tags=["ops"])
        await svc.ingest_wiki("wiki", refresh=True)
        (doc,) = store.docs.values()
        assert "ops" in doc["tags"]
        assert len(doc["tags"]) == 32

    asyncio.run(run())


def test_unexpected_git_history_errors_report_only_their_type(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    (tmp_path / "repo").mkdir()
    svc = _service(monkeypatch, _DocStore(), docs_dir=str(tmp_path))

    def broken(*_a: Any, **_kw: Any) -> Any:
        raise RuntimeError("secret detail")

    monkeypatch.setattr(repo_ingest, "read_git_history", broken)
    res = asyncio.run(svc.ingest_repo("repo"))
    assert res["history_warning"] == "RuntimeError"
