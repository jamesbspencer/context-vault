"""Unit tests for Phase B: typed [[link]] relations, 1-2 hop traversal, and bi-temporal as_of queries."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from memd import dream, temporal
from memd.embed import FakeEmbedder
from memd.errors import MemdError
from memd.policy import BOOTSTRAP_ADMIN, Principal, scope_visible
from tests.conftest import load_memd_modules
from tests.fake_store import FakeMemoryStore as FakeStore


def _make_svc(monkeypatch: pytest.MonkeyPatch, store: FakeStore | None = None):
    _cfg_mod, svc_mod = load_memd_modules(monkeypatch)
    st = store or FakeStore()
    settings = SimpleNamespace(
        dedup_threshold=0.92,
        hook_min_sim_memory=0.45,
        hook_min_sim_doc=0.45,
        max_chunks=400,
        max_text_bytes=1_000_000,
        reranker_top_k=40,
    )
    svc = svc_mod.Memd(
        pool=SimpleNamespace(),  # type: ignore[arg-type]
        embedder=FakeEmbedder(),
        settings=settings,
        store=st,
    )
    return svc, st


def _utc(iso_str: str) -> datetime:
    return datetime.fromisoformat(iso_str.replace("Z", "+00:00")).astimezone(timezone.utc)


def test_parse_links_typed_and_untyped() -> None:
    body = (
        "See [[alpha-note]], [[causes:bug-report]], [[fixes:My Issue]], "
        "[[depends_on:core-api]], [[contradicts:old-rule]], [[supersedes:v1-spec]]. "
        "Duplicate: [[bug-report]] and [[unknown:ignored]]."
    )
    parsed = dream.parse_links(body)
    assert parsed == {
        "alpha-note": "related",
        "bug-report": "causes",  # specific wins over untyped duplicate
        "core-api": "depends_on",
        "my-issue": "fixes",
        "old-rule": "contradicts",
        "v1-spec": "supersedes",
    }


def test_parse_links_tie_break_is_deterministic() -> None:
    body = "[[fixes:item]] and [[causes:item]]"
    assert dream.parse_links(body) == {"item": "causes"}


def test_parse_links_case_insensitive_relation_prefix() -> None:
    assert dream.parse_links("[[Causes:Bug Item]]") == {"bug-item": "causes"}


def test_broken_links_recognizes_typed_syntax() -> None:
    rows = [{"name": "a", "scope": "global", "body": "[[causes:missing-one]] and [[present]]"}]
    broken, total = dream.find_broken_links(rows, {("global", "present")})
    assert total == 1
    assert broken == [{"source_name": "a", "source_scope": "global", "missing_target": "missing-one"}]


def test_migration_013_exists() -> None:
    path = Path(__file__).resolve().parent.parent / "memd" / "migrations" / "013_link_relations.sql"
    sql = path.read_text(encoding="utf-8")
    assert "ADD COLUMN relation" in sql
    assert "depends_on" in sql
    assert "contradicts" in sql


def test_typed_links_and_neighbors_traversal(monkeypatch: pytest.MonkeyPatch) -> None:
    async def run() -> None:
        svc, _ = _make_svc(monkeypatch)
        await svc.save("mid-node", "project", "Middle", "Placeholder", "global")
        await svc.save("leaf-node", "project", "Leaf", "Placeholder", "global")
        await svc.save("root-node", "project", "Root", "Starts with [[causes:mid-node]]", "global")
        await svc.update("mid-node", "global", body="Then [[fixes:leaf-node]]", reason="link leaf")
        await svc.update("leaf-node", "global", body="Cycles back [[depends_on:root-node]]", reason="link root")
        await svc.save("other-node", "reference", "Other", "Unrelated [[mid-node]]", "global")

        got = await svc.get("root-node", "global")
        assert got["links_to"] == ["global/mid-node"]
        assert got["linked_from"] == ["global/leaf-node"]
        assert {"source": "global/root-node", "target": "global/mid-node", "relation": "causes", "direction": "out"} in got["link_edges"]
        assert {"source": "global/leaf-node", "target": "global/root-node", "relation": "depends_on", "direction": "in"} in got["link_edges"]

        # 1-hop outgoing
        n1 = await svc.neighbors("root-node", "global", depth=1, direction="out")
        assert [x["ref"] for x in n1["nodes"]] == ["global/mid-node"]
        assert n1["edges"] == [{"source": "global/root-node", "target": "global/mid-node", "relation": "causes"}]

        # 2-hop outgoing reaches leaf-node without looping back to root
        n2 = await svc.neighbors("root-node", "global", depth=2, direction="out")
        refs_2 = [x["ref"] for x in n2["nodes"]]
        assert "global/mid-node" in refs_2
        assert "global/leaf-node" in refs_2
        assert "global/root-node" not in refs_2

        # Filter by relation
        n_rel = await svc.neighbors("root-node", "global", depth=2, direction="both", relations=["fixes"])
        assert n_rel["nodes"] == []

        n_rel2 = await svc.neighbors("mid-node", "global", depth=1, direction="out", relations=["fixes"])
        assert [x["ref"] for x in n_rel2["nodes"]] == ["global/leaf-node"]

        # 2-hop incoming from leaf-node reaches root-node
        n_in = await svc.neighbors("leaf-node", "global", depth=2, direction="in")
        assert "global/mid-node" in [x["ref"] for x in n_in["nodes"]]

        # Updating body updates edge relation
        await svc.update("root-node", "global", body="Updated [[contradicts:mid-node]]", reason="changed relation")
        got2 = await svc.get("root-node", "global")
        assert any(e["relation"] == "contradicts" and e["direction"] == "out" for e in got2["link_edges"])

        # Validation errors
        with pytest.raises(MemdError, match="depth must be 1 or 2"):
            await svc.neighbors("root-node", "global", depth=3)
        with pytest.raises(MemdError, match="direction must be one of"):
            await svc.neighbors("root-node", "global", direction="sideways")
        with pytest.raises(MemdError, match="relation must be one of"):
            await svc.neighbors("root-node", "global", relations=["bogus"])

    asyncio.run(run())


def test_neighbors_respects_scope_rbac(monkeypatch: pytest.MonkeyPatch) -> None:
    async def run() -> None:
        svc, _ = _make_svc(monkeypatch)
        alice = Principal(
            user_id="u-alice",
            slug="alice",
            instance_role="member",
        )
        alice_svc = svc.with_principal(alice)
        await svc.save("shared", "reference", "Shared", "Public", "global")
        await alice_svc.save("secret-note", "reference", "Secret", "See [[depends_on:shared]]", "user:alice")

        bob = Principal(
            user_id="u-bob",
            slug="bob",
            instance_role="member",
        )
        bob_svc = svc.with_principal(bob)
        alice_n = await alice_svc.neighbors("shared", "global", depth=1, direction="in")
        bob_n = await bob_svc.neighbors("shared", "global", depth=1, direction="in")
        assert [x["ref"] for x in alice_n["nodes"]] == ["user:alice/secret-note"]
        assert bob_n["nodes"] == []

    asyncio.run(run())


def test_resolve_memory_as_of_pure_helper() -> None:
    t0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
    t1 = datetime(2026, 2, 1, tzinfo=timezone.utc)
    t2 = datetime(2026, 3, 1, tzinfo=timezone.utc)
    current = {
        "id": "m1",
        "name": "rule",
        "scope": "global",
        "type": "project",
        "description": "v2",
        "body": "body v2",
        "status": "archived",
        "source": "manual",
        "tags": ["new"],
        "expires_at": None,
        "supersedes": None,
        "created_at": t1,
        "updated_at": t2,
    }
    history = [
        {
            "id": 1,
            "changed_at": t2,
            "reason": "archive",
            "snapshot": {
                "name": "rule",
                "scope": "global",
                "type": "project",
                "description": "v1",
                "body": "body v1",
                "status": "active",
                "source": "manual",
                "tags": ["old"],
                "expires_at": None,
                "supersedes": None,
                "updated_at": t1.isoformat(),
            },
        }
    ]
    assert temporal.resolve_memory_as_of(current, history, t0) is None
    at_v1 = temporal.resolve_memory_as_of(current, history, t1 + timedelta(days=5))
    assert at_v1 is not None
    assert at_v1["description"] == "v1"
    assert at_v1["status"] == "active"
    assert at_v1["from_history"] is True
    at_v2 = temporal.resolve_memory_as_of(current, history, t2 + timedelta(days=5))
    assert at_v2 is not None
    assert at_v2["description"] == "v2"
    assert at_v2["status"] == "archived"
    assert at_v2["from_history"] is False


def test_neighbors_limit_drops_orphan_edges() -> None:
    root = {"scope": "global", "name": "root", "type": "project", "description": "r", "status": "active"}
    node_a = {"scope": "global", "name": "a", "type": "project", "description": "a", "status": "active"}
    node_b = {"scope": "global", "name": "b", "type": "project", "description": "b", "status": "active"}
    walk = [
        (1, node_a, "global/root", "global/a", "causes"),
        (1, node_b, "global/root", "global/b", "fixes"),
        (2, node_a, "global/b", "global/a", "depends_on"),
    ]
    res = dream.assemble_neighbors(root, walk, depth=2, direction="out", relations=None, limit=1)
    assert [n["ref"] for n in res["nodes"]] == ["global/a"]
    # Edge global/b -> global/a must be dropped because global/b was excluded by limit=1
    assert res["edges"] == [{"source": "global/root", "target": "global/a", "relation": "causes"}]


def test_scope_visible_blocks_admin_from_other_user_scope() -> None:
    assert scope_visible("global", None, None) is True
    assert scope_visible("user:alice", None, None) is False
    assert scope_visible("user:alice", None, "bob") is False
    assert scope_visible("user:alice", None, "alice") is True
    assert scope_visible("project:p1", frozenset({"global", "team:eng", "project:p1"}), "alice") is True


def test_as_of_get_and_search(monkeypatch: pytest.MonkeyPatch) -> None:
    async def run() -> None:
        svc, st = _make_svc(monkeypatch)
        await svc.save("db-choice", "project", "Original DB", "We use postgres for primary storage", "global")
        row = next(r for r in st.rows.values() if r["name"] == "db-choice")
        t_after_v1 = row["created_at"] + timedelta(milliseconds=1)

        await svc.update(
            "db-choice",
            "global",
            description="Migrated DB",
            body="We switched to sqlite for embedded tests",
            reason="changed db",
        )
        t_after_v2 = row["updated_at"] + timedelta(milliseconds=1)

        await svc.save(
            "late-note",
            "project",
            "Added later",
            "Mentions postgres migration notes",
            "global",
        )
        await svc.forget("db-choice", "retired", "global")
        t_after_forget = row["updated_at"] + timedelta(milliseconds=1)

        # Before creation -> error
        t_before = row["created_at"] - timedelta(days=1)
        with pytest.raises(MemdError, match="did not exist as of"):
            await svc.get("db-choice", "global", as_of=t_before.isoformat())

        # get as_of v1 returns original body and does not increment access_count
        before_access = row["access_count"]
        g1 = await svc.get("db-choice", "global", as_of=t_after_v1.isoformat())
        assert "postgres" in g1["body"]
        assert g1["status"] == "active"
        assert g1["from_history"] is True
        assert row["access_count"] == before_access

        # get as_of v2 returns sqlite body
        g2 = await svc.get("db-choice", "global", as_of=t_after_v2.isoformat())
        assert "sqlite" in g2["body"]
        assert g2["status"] == "active"

        # get as_of after forget returns archived status
        g3 = await svc.get("db-choice", "global", as_of=t_after_forget.isoformat())
        assert g3["status"] == "archived"

        # search as_of v1 finds db-choice (with old body) and excludes late-note
        s1 = await svc.search("postgres", scope="global", as_of=t_after_v1.isoformat(), explain=True)
        assert [h["name"] for h in s1] == ["db-choice"]
        assert "postgres" in s1[0]["excerpt"]
        assert s1[0]["from_history"] is True
        assert s1[0]["explain"]["source"] == "memory_as_of"

        # search as_of after forget excludes db-choice
        s3 = await svc.search("sqlite", scope="global", as_of=t_after_forget.isoformat())
        assert all(h["name"] != "db-choice" for h in s3)

        # kinds=["doc"] or mixed kinds with as_of is rejected; kinds=["memory"] succeeds
        with pytest.raises(MemdError, match="only supported for memories"):
            await svc.search("postgres", kinds=["doc"], as_of=t_after_v1.isoformat())
        with pytest.raises(MemdError, match="only supported for memories"):
            await svc.search("postgres", kinds=["memory", "doc"], as_of=t_after_v1.isoformat())
        mem_only = await svc.search("postgres", kinds=["memory"], as_of=t_after_v1.isoformat())
        assert [h["name"] for h in mem_only] == ["db-choice"]

    asyncio.run(run())


def test_as_of_respects_expires_at_and_move(monkeypatch: pytest.MonkeyPatch) -> None:
    async def run() -> None:
        svc, st = _make_svc(monkeypatch)
        now = datetime.now(timezone.utc)
        exp = now + timedelta(days=5)
        await svc.save("temp-flag", "project", "Temp flag", "Feature flag alpha", "global", expires_at=exp.isoformat())
        row = next(r for r in st.rows.values() if r["name"] == "temp-flag")
        t_valid = row["created_at"] + timedelta(milliseconds=1)

        # Still valid at t_valid
        s_valid = await svc.search("feature flag alpha", scope="global", as_of=t_valid.isoformat())
        assert [h["name"] for h in s_valid] == ["temp-flag"]

        # Expired at exp + 1 day unless include_expired=True
        t_expired = exp + timedelta(days=1)
        s_exp = await svc.search("feature flag alpha", scope="global", as_of=t_expired.isoformat())
        assert s_exp == []
        s_exp_inc = await svc.search(
            "feature flag alpha",
            scope="global",
            as_of=t_expired.isoformat(),
            include_expired=True,
        )
        assert [h["name"] for h in s_exp_inc] == ["temp-flag"]

        # Move/rename after t_valid: still discoverable under old name as_of t_valid
        await svc.move("temp-flag", from_scope="global", to_scope="global", new_name="renamed-flag", reason="cleanup")
        g_old = await svc.get("temp-flag", "global", as_of=t_valid.isoformat())
        assert g_old["name"] == "temp-flag"
        assert g_old["from_history"] is True

    asyncio.run(run())


def test_as_of_preserves_updated_by_and_team_project_scope(monkeypatch: pytest.MonkeyPatch) -> None:
    async def run() -> None:
        svc, st = _make_svc(monkeypatch)
        alice = Principal(
            user_id="u-alice",
            slug="alice",
            instance_role="member",
            team_roles={"eng": "editor"},
            team_projects={"proj": "eng"},
        )
        alice_svc = svc.with_principal(alice)
        admin_svc = svc.with_principal(BOOTSTRAP_ADMIN)

        await alice_svc.save("team-doc", "project", "Team doc", "Shared architecture rule", "team:eng")
        row = next(r for r in st.rows.values() if r["name"] == "team-doc")
        t_v1 = row["created_at"] + timedelta(milliseconds=1)

        # Admin modifies after t_v1; as_of t_v1 must still credit alice as updated_by.
        await admin_svc.update("team-doc", "team:eng", body="Updated by admin", reason="admin edit")
        g1 = await alice_svc.get("team-doc", "team:eng", as_of=t_v1.isoformat())
        assert g1["updated_by"] == "u-alice"

        # Searching team-owned project scope with as_of must include team:eng memories.
        s_proj = await alice_svc.search("architecture rule", scope="project:proj", as_of=t_v1.isoformat())
        assert [h["name"] for h in s_proj] == ["team-doc"]

    asyncio.run(run())


def test_as_of_rename_reuses_embedding(monkeypatch: pytest.MonkeyPatch) -> None:
    async def run() -> None:
        svc, st = _make_svc(monkeypatch)
        await svc.save("orig-name", "project", "Desc", "Unchanged body text", "global")
        row = next(r for r in st.rows.values() if r["name"] == "orig-name")
        t_v1 = row["created_at"] + timedelta(milliseconds=1)
        await svc.move("orig-name", from_scope="global", to_scope="global", new_name="new-name", reason="rename")
        row_with_emb = {**row, "embedding": [0.1, 0.2, 0.3]}
        resolved = temporal.resolve_memory_as_of(row_with_emb, st.history, t_v1)
        assert resolved is not None
        assert resolved["from_history"] is True
        assert resolved["needs_embedding"] is False
        assert resolved.get("embedding") == [0.1, 0.2, 0.3]

    asyncio.run(run())


def test_as_of_admin_cannot_read_moved_private_user_memory(monkeypatch: pytest.MonkeyPatch) -> None:
    async def run() -> None:
        svc, st = _make_svc(monkeypatch)
        alice = Principal(
            user_id="u-alice",
            slug="alice",
            instance_role="member",
            team_roles={"eng": "editor"},
        )
        alice_svc = svc.with_principal(alice)
        admin_svc = svc.with_principal(BOOTSTRAP_ADMIN)

        await alice_svc.save("priv-note", "reference", "Private", "Alice secret text", "user:alice")
        row = next(r for r in st.rows.values() if r["name"] == "priv-note")
        t_priv = row["created_at"] + timedelta(milliseconds=1)
        await alice_svc.move("priv-note", from_scope="user:alice", to_scope="team:eng", reason="publish")

        with pytest.raises(MemdError, match="forbidden"):
            await admin_svc.get("priv-note", "user:alice", as_of=t_priv.isoformat())
        with pytest.raises(MemdError, match="did not exist as of"):
            await admin_svc.get("priv-note", as_of=t_priv.isoformat())
        admin_hits = await admin_svc.search("Alice secret text", as_of=t_priv.isoformat())
        assert admin_hits == []

    asyncio.run(run())
