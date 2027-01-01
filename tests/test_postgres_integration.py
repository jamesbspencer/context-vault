"""Integration tests that run memd's real SQL against Postgres + pgvector.

Skipped unless ``MEMD_TEST_DSN`` points at a server where a scratch database may be
created, e.g. ``postgresql://memd:pw@127.0.0.1:5432/memd``. Every test creates its own
database and drops it afterwards; the database named in the DSN is never written to.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import datetime, timezone
import os
from pathlib import Path
import threading
import time
from typing import Any
import uuid

import pytest

DSN = os.environ.get("MEMD_TEST_DSN", "")
if not DSN:
    pytest.skip("MEMD_TEST_DSN is not set", allow_module_level=True)

from psycopg import AsyncConnection  # noqa: E402
from psycopg.conninfo import conninfo_to_dict, make_conninfo  # noqa: E402

from memd import db, temporal  # noqa: E402
from memd.auth import Authenticator  # noqa: E402
from memd.config import Settings  # noqa: E402
from memd.embed import FakeEmbedder  # noqa: E402
from memd.errors import MemdError  # noqa: E402
from memd.policy import BOOTSTRAP_ADMIN  # noqa: E402
from memd.service import Memd  # noqa: E402
from memd.store import _LINK_LOCK  # noqa: E402


def _settings() -> Settings:
    return Settings(
        db_host="", db_port=0, db_name="", db_user="", db_password="", api_token="t",
        listen_host="127.0.0.1", listen_port=0, fetch_url="http://127.0.0.1:1", embedder="fake",
        model_name="fake", model_dir=None, host_transcripts_dir="", transcripts_dir="/transcripts",
        hook_min_sim_memory=0.1, hook_min_sim_doc=0.1, dedup_threshold=0.95, max_chunks=400,
        max_text_bytes=1_000_000,
    )


def _with_service(body: Callable[[Memd], Awaitable[None]]) -> None:
    async def run() -> None:
        name = f"memd_test_{uuid.uuid4().hex}"
        async with await AsyncConnection.connect(DSN, autocommit=True) as admin:
            await admin.execute(f'CREATE DATABASE "{name}"')
            try:
                dsn = make_conninfo(**{**conninfo_to_dict(DSN), "dbname": name})
                assert await db.migrate(dsn)
                assert await db.migrate(dsn) == []  # applied once
                pool = await db.open_pool(dsn)
                try:
                    await body(Memd(_settings(), pool, FakeEmbedder()))
                finally:
                    await pool.close()
            finally:
                await admin.execute(f'DROP DATABASE "{name}" WITH (FORCE)')

    asyncio.run(run())


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


async def _member(svc: Memd, slug: str) -> Memd:
    """A service bound to a real member token with the editor role in team `core`."""
    await svc.user_create(slug)
    await svc.team_add_member("core", slug, "editor")
    raw = (await svc.token_issue(slug, label="test"))["token"]
    principal = await Authenticator("bootstrap", lambda: svc.store).resolve(raw)
    assert principal is not None
    return svc.with_principal(principal)


def test_save_search_move_and_history_roundtrip() -> None:
    async def body(svc: Memd) -> None:
        assert (await svc.save("deploy", "project", "deploy steps", "run the deploy script", "project:app"))["status"] == "saved"
        await svc.update("deploy", "project:app", body="run the new deploy script", reason="v2")
        hits = await svc.search("deploy script", scope="project:app", explain=True)
        assert hits[0]["name"] == "deploy"
        await svc.move("deploy", "shared", from_scope="project:app", to_scope="global", new_name="deploy-all")
        hist = await svc.history("deploy-all")
        assert [v["snapshot"]["name"] for v in hist["versions"]] == ["deploy", "deploy"]
        oldest = hist["versions"][-1]["version"]
        assert (await svc.restore("deploy-all", oldest))["status"] == "updated"
        assert (await svc.get("deploy-all"))["body"] == "run the deploy script"

    _with_service(body)


def test_search_as_of_returns_old_text_and_scores_off_the_event_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    threads: set[int] = set()
    real = temporal.keyword_score

    def spy(*args: Any) -> float:
        threads.add(threading.get_ident())
        return real(*args)

    monkeypatch.setattr(temporal, "keyword_score", spy)

    async def body(svc: Memd) -> None:
        await svc.save("stable", "project", "postgres backup", "use pg_dump nightly", "global")
        await svc.save("edited", "project", "cache policy", "redis evicts old keys", "global")
        then = _now()
        await svc.update("edited", "global", body="memcached now", reason="switch")
        hits = await svc.search("postgres backup pg_dump", as_of=then, explain=True)
        assert hits[0]["name"] == "stable"
        assert hits[0]["similarity"] > 0.5
        hits = await svc.search("redis evicts", as_of=then)
        assert hits[0]["name"] == "edited"
        assert "redis" in hits[0]["excerpt"]
        now_hits = await svc.search("postgres backup pg_dump")
        old = next(h for h in await svc.search("postgres backup pg_dump", as_of=_now()) if h["name"] == "stable")
        assert old["similarity"] == pytest.approx(now_hits[0]["similarity"], abs=0.002)
        assert threading.get_ident() not in threads

    _with_service(body)


def test_get_as_of_reads_only_the_memory_and_its_lineage(monkeypatch: pytest.MonkeyPatch) -> None:
    resolved: list[str] = []
    real = temporal.resolve_memory_as_of

    def spy(row: Any, *args: Any) -> Any:
        resolved.append(row["name"])
        return real(row, *args)

    async def body(svc: Memd) -> None:
        for i in range(10):
            await svc.save(f"noise-{i}", "project", f"noise {i}", f"filler{i} text{i}", "global")
        await svc.save("base", "project", "base rule", "original", "global")
        await svc.save("rule", "project", "the rule", "second", "global", supersedes="base")
        await svc.save("newer", "project", "newest rule", "third", "global", supersedes="rule")
        then = _now()
        await svc.move("rule", "rename", new_name="rule-v2")
        await svc.update("newer", "global", supersedes="", reason="unlink")
        monkeypatch.setattr(temporal, "resolve_memory_as_of", spy)
        got = await svc.get("rule", as_of=then)
        assert got["body"] == "second"
        assert got["supersedes"] == "global/base"
        assert got["superseded_by"] == ["global/newer"]
        assert not [n for n in resolved if n.startswith("noise")]
        with pytest.raises(MemdError, match="did not exist as of"):
            await svc.get("rule-v2", as_of=then)

    _with_service(body)


def test_concurrent_hook_prompts_do_not_exhaust_the_pool() -> None:
    async def body(svc: Memd) -> None:
        await svc.save("deploy", "project", "deploy steps", "run the deploy script", "project:app")
        started = time.monotonic()
        out = await asyncio.gather(
            *(svc.hook_prompt("how do I run the deploy script", "app", f"session-{i}") for i in range(20))
        )
        assert time.monotonic() - started < 10
        assert all("deploy" in text for text in out)

    _with_service(body)


def test_forward_links_connect_when_the_target_appears() -> None:
    async def body(svc: Memd) -> None:
        await svc.team_create("core")
        await svc.project_assign("app", team_slug="core")
        await svc.save("source", "project", "src", "see [[causes:Later Note]], [[renamed]], [[shared]]", "project:app")
        await svc.save("outsider", "project", "out", "links [[later-note]] [[shared]]", "project:other")
        await svc.save("later-note", "project", "later", "alpha beta", "project:app")
        got = await svc.get("source")
        assert got["links_to"] == ["project:app/later-note"]
        assert got["link_edges"][0]["relation"] == "causes"
        assert (await svc.get("outsider"))["links_to"] == []

        await svc.save("old-name", "project", "old", "gamma delta", "project:app")
        await svc.move("old-name", "rename", from_scope="project:app", new_name="renamed")
        # A team memory is visible from the project the team owns, and from nowhere else.
        await svc.save("shared", "project", "team copy", "epsilon", "team:core")
        assert (await svc.get("source"))["links_to"] == [
            "project:app/later-note", "project:app/renamed", "team:core/shared",
        ]
        # Global reaches every project, but must not replace a closer match.
        await svc.save("shared", "project", "global copy", "zeta", "global")
        assert (await svc.get("source"))["links_to"] == [
            "project:app/later-note", "project:app/renamed", "team:core/shared",
        ]
        assert (await svc.get("outsider"))["links_to"] == ["global/shared"]
        # A closer match does replace a farther one, as it would when the source is saved again.
        await svc.save("shared", "project", "other copy", "eta", "project:other")
        assert (await svc.get("outsider"))["links_to"] == ["project:other/shared"]
        # Moving the target farther away falls back to the closest remaining match.
        await svc.save("far", "project", "team far", "iota", "team:core")
        await svc.save("far", "project", "app far", "kappa", "project:app")
        await svc.save("far-source", "project", "fs", "see [[far]]", "project:app")
        await svc.move("far", "widen", from_scope="project:app", to_scope="global")
        assert (await svc.get("far-source"))["links_to"] == ["team:core/far"]
        # An earlier rename keeps its backlinks even though the text has the old name.
        await svc.move("later-note", "rename", from_scope="project:app", new_name="later-v2")
        await svc.save("unrelated", "project", "u", "theta", "project:app")
        assert "project:app/later-v2" in (await svc.get("source"))["links_to"]

    _with_service(body)


def test_private_versions_stay_private_after_a_move() -> None:
    async def body(svc: Memd) -> None:
        await svc.team_create("core")
        alice, bob = await _member(svc, "alice"), await _member(svc, "bob")
        await alice.save("plan", "project", "draft", "PRIVATE-DRAFT", "user:alice")
        await alice.update("plan", "user:alice", body="public", reason="clean")
        await alice.move("plan", "share", from_scope="user:alice", to_scope="team:core")
        mine = await alice.history("plan", "team:core")
        assert len(mine["versions"]) == 2
        for view in (bob, svc.with_principal(BOOTSTRAP_ADMIN)):
            assert (await view.history("plan", "team:core"))["versions"] == []
            with pytest.raises(MemdError, match="does not belong"):
                await view.restore("plan", mine["versions"][-1]["version"], "team:core")

    _with_service(body)


def test_wiki_ingest_and_refresh_against_real_documents(tmp_path: Path) -> None:
    page = tmp_path / "wiki" / "a.md"
    page.parent.mkdir()
    page.write_text("# A\n\nFirst text", encoding="utf-8")

    async def body(svc: Memd) -> None:
        svc.s = replace(svc.s, docs_dir=str(tmp_path))
        await svc.ingest_wiki("wiki", tags=["ops"])
        page.write_text("# A\n\nSecond text", encoding="utf-8")
        res = await svc.ingest_wiki("wiki", refresh=True)
        assert (res["ingested"], res["refreshed"]) == (0, 1)
        await svc.doc_forget((await svc.doc_list(tag="ops"))[0]["document_id"])
        assert (await svc.ingest_wiki("wiki"))["restored"] == 1
        docs = await svc.doc_list(tag="ops")
        assert len(docs) == 1
        assert "Second text" in (await svc.doc_search("second text"))[0]["content"]

    _with_service(body)


def test_concurrent_saves_moves_and_updates_keep_links_without_deadlocks() -> None:
    async def body(svc: Memd) -> None:
        await svc.team_create("core")
        await svc.project_assign("app", team_slug="core")
        for i in range(8):
            # Two renames whose bodies mention each other's new name.
            await svc.save(f"a{i}", "project", f"a {i}", f"see [[b{i}-new]]", "project:app", force=True)
            await svc.save(f"b{i}", "project", f"b {i}", f"see [[a{i}-new]]", "project:app", force=True)
            await asyncio.gather(
                svc.move(f"a{i}", "r", from_scope="project:app", new_name=f"a{i}-new"),
                svc.move(f"b{i}", "r", from_scope="project:app", new_name=f"b{i}-new"),
            )
            assert (await svc.get(f"a{i}-new"))["links_to"] == [f"project:app/b{i}-new"]
            assert (await svc.get(f"b{i}-new"))["links_to"] == [f"project:app/a{i}-new"]
            # A source updated while its target is renamed.
            await svc.save(f"src{i}", "project", f"s {i}", f"[[t{i}]] [[t{i}-new]]", "project:app", force=True)
            await svc.save(f"t{i}", "project", f"t {i}", f"target {i}", "project:app", force=True)
            await asyncio.gather(
                svc.update(f"src{i}", "project:app", body=f"[[t{i}]] [[t{i}-new]] more", reason="edit"),
                svc.move(f"t{i}", "r", from_scope="project:app", new_name=f"t{i}-new"),
            )
            assert (await svc.get(f"src{i}"))["links_to"] == [f"project:app/t{i}-new"]
            # A source and both of its possible targets saved together.
            await asyncio.gather(
                svc.save(f"s{i}", "project", f"x {i}", f"see [[x{i}]]", "project:app", force=True),
                svc.save(f"x{i}", "project", f"team {i}", f"team {i}", "team:core", force=True),
                svc.save(f"x{i}", "project", f"glob {i}", f"glob {i}", "global", force=True),
            )
            assert (await svc.get(f"s{i}"))["links_to"] == [f"team:core/x{i}"]

    _with_service(body)


def test_archived_near_duplicates_can_be_saved_with_their_status() -> None:
    async def body(svc: Memd) -> None:
        await svc.save("deploy", "project", "deploy steps", "run the deploy script", "global")
        again = ("project", "deploy steps", "run the deploy script", "global")
        assert (await svc.save("twin", *again))["status"] == "duplicate"
        assert (await svc.save("old", *again, status="archived"))["memory"]["status"] == "archived"
        assert [h["name"] for h in await svc.search("deploy script")] == ["deploy"]

    _with_service(body)


def test_writers_waiting_for_the_link_lock_leave_connections_for_readers() -> None:
    async def body(svc: Memd) -> None:
        async with svc.pool.connection() as blocker:
            async with blocker.transaction():
                await blocker.execute("SELECT pg_advisory_xact_lock(%s)", (_LINK_LOCK,))
                writers = [
                    asyncio.create_task(svc.save(f"w{i}", "project", f"w {i}", f"b {i}", "global", force=True))
                    for i in range(12)
                ]
                await asyncio.sleep(0.3)
                assert not any(w.done() for w in writers)
                await asyncio.wait_for(svc.list(), timeout=3)
        await asyncio.gather(*writers)
        assert len(await svc.list()) == 12

    _with_service(body)


def test_access_counts_lock_memories_in_id_order() -> None:
    """Parallel searches with the same hits deadlock if each locks them in its own order."""
    async def body(svc: Memd) -> None:
        ids = [f"00000000-0000-0000-0000-{i:012d}" for i in range(1, 21)]
        async with svc.pool.connection() as first, svc.pool.connection() as probe:
            for i in reversed(ids):  # stored in the opposite order
                await first.execute(
                    "INSERT INTO memories (id, name, scope, type, description, body, content_hash, embedding) "
                    "VALUES (%s, %s, 'global', 'project', 'd', 'b', 'x', %s)",
                    (i, f"m-{i}", await svc._embed_query("b")),
                )
            await first.commit()
            await first.execute("SELECT 1 FROM memories WHERE id = %s FOR UPDATE", (ids[0],))
            counting = asyncio.create_task(svc.store.record_access(ids))
            await asyncio.sleep(0.3)
            assert not counting.done()
            free = await (await probe.execute("SELECT id FROM memories FOR UPDATE SKIP LOCKED")).fetchall()
            assert len(free) == len(ids) - 1  # blocked on the lowest id before locking any other
            await probe.rollback()
            await first.rollback()
            await counting

    _with_service(body)


def test_unexpected_subpage_errors_report_only_their_type(monkeypatch: pytest.MonkeyPatch) -> None:
    async def body(svc: Memd) -> None:
        async def one(url: str, *_a: Any, **_kw: Any) -> Any:
            if url.endswith("/docs/"):
                page = {"status": "ingested", "document_id": "d", "url": url, "title": "t", "chunks": 1}
                return page, [f"{url}child"]
            raise RuntimeError("secret detail")

        monkeypatch.setattr(svc, "_ingest_one", one)
        res = await svc.ingest_url("https://example.com/docs/", scope="global")
        assert "RuntimeError" in str(res)
        assert "secret detail" not in str(res)

    _with_service(body)
