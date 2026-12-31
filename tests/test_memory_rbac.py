"""End-to-end RBAC and attribution tests for Memd memory operations (#53)."""

from __future__ import annotations

import asyncio
import types

import pytest
from fake_store import FakeMemoryStore
from test_move import _load_service_module

from memd.errors import MemdError
from memd.policy import BOOTSTRAP_ADMIN, Principal
from memd.search import scope_allow_sql


def _make_svc(svc_mod, store: FakeMemoryStore, principal: Principal | None = None):
    settings = types.SimpleNamespace(dedup_threshold=0.95)
    embedder = types.SimpleNamespace(
        query=lambda text: [0.0, 1.0],
        passages=lambda texts: [[0.0, 1.0] for _ in texts],
    )
    return svc_mod.Memd(settings, object(), embedder, store=store, principal=principal)


def test_scope_allow_sql_contracts():
    assert scope_allow_sql(frozenset()) == ("FALSE", [])
    sql, args = scope_allow_sql(frozenset({"team:a", "global"}), "m.scope")
    assert sql == "m.scope = ANY(%s::text[])"
    assert args == [["global", "team:a"]]
    sql_admin, args_admin = scope_allow_sql(None, "scope", owner_user_slug="root")
    assert sql_admin == "(scope NOT LIKE 'user:%%' OR scope = %s)"
    assert args_admin == ["user:root"]
    assert scope_allow_sql(None, "scope") == ("scope NOT LIKE 'user:%%'", [])


def test_memory_rbac_strict_privacy_roles_and_read_only(monkeypatch):
    svc_mod = _load_service_module(monkeypatch)
    store = FakeMemoryStore()

    alice_p = Principal(
        user_id="uid-alice",
        slug="alice",
        instance_role="member",
        team_roles={"alpha": "editor", "gamma": "viewer"},
        owned_projects=frozenset({"solo"}),
        team_projects={"shared": "alpha", "readonly": "gamma"},
    )
    bob_p = Principal(
        user_id="uid-bob",
        slug="bob",
        instance_role="member",
        team_roles={"beta": "owner"},
        team_projects={"beta-proj": "beta"},
    )
    ro_alice_p = Principal(
        user_id="uid-alice",
        slug="alice",
        instance_role="member",
        read_only=True,
        team_roles={"alpha": "editor"},
        owned_projects=frozenset({"solo"}),
        team_projects={"shared": "alpha"},
    )
    root_p = Principal(user_id="uid-root", slug="root", instance_role="admin")

    boot = _make_svc(svc_mod, store, BOOTSTRAP_ADMIN)
    root = _make_svc(svc_mod, store, root_p)
    alice = _make_svc(svc_mod, store, alice_p)
    bob = _make_svc(svc_mod, store, bob_p)
    ro_alice = _make_svc(svc_mod, store, ro_alice_p)

    # Seed memories across scopes with attribution + client source preserved
    asyncio.run(boot.save("global-rule", "feedback", "global rule", "shared guidance", "global", source="claude"))
    asyncio.run(alice.save("alice-note", "user", "alice private", "secret preference", "user:alice", source="gemini"))
    asyncio.run(bob.save("bob-note", "user", "bob private", "bob secret", "user:bob", source="codex"))
    asyncio.run(alice.save("alpha-doc", "project", "alpha team", "team alpha fact", "team:alpha", source="mcp"))
    asyncio.run(alice.save("shared-fact", "project", "shared proj", "see [[alpha-doc]]", "project:shared", source="mcp"))
    asyncio.run(alice.save("solo-fact", "project", "solo proj", "alice solo project", "project:solo", source="mcp"))
    asyncio.run(root.save("gamma-fact", "project", "gamma team", "viewer readable", "team:gamma", source="cli"))
    asyncio.run(root.save("unassigned-fact", "project", "unassigned", "admin only", "project:unassigned", source="cli"))

    # Attribution recorded on save (NULL for bootstrap, user_id for members/admins) while preserving source
    g_out = asyncio.run(alice.get("global-rule", "global"))
    assert g_out["source"] == "claude"
    assert "created_by" not in g_out and "updated_by" not in g_out
    a_out = asyncio.run(alice.get("alice-note", "user:alice"))
    assert a_out["source"] == "gemini"
    assert a_out["created_by"] == "uid-alice"
    assert a_out["updated_by"] == "uid-alice"

    # Strict privacy: even admin and BOOTSTRAP_ADMIN cannot read/write user:alice or user:bob
    for privileged in (boot, root):
        with pytest.raises(MemdError, match="no read access"):
            asyncio.run(privileged.get("alice-note", "user:alice"))
        with pytest.raises(MemdError, match="no write access"):
            asyncio.run(privileged.save("x", "user", "d", "b", "user:alice"))
        admin_list = {(m["scope"], m["name"]) for m in asyncio.run(privileged.list())}
        assert ("user:alice", "alice-note") not in admin_list
        assert ("user:bob", "bob-note") not in admin_list
        assert ("project:unassigned", "unassigned-fact") in admin_list

    # Omitted-scope list and search intersect strictly with visible_scopes(None)
    alice_list = {(m["scope"], m["name"]) for m in asyncio.run(alice.list())}
    assert alice_list == {
        ("global", "global-rule"),
        ("user:alice", "alice-note"),
        ("team:alpha", "alpha-doc"),
        ("project:shared", "shared-fact"),
        ("project:solo", "solo-fact"),
        ("team:gamma", "gamma-fact"),
    }
    alice_hits = {(r["scope"], r["name"]) for r in asyncio.run(alice.search("secret"))}
    assert alice_hits == {("user:alice", "alice-note")}

    # Viewer role and unassigned project deny writes (and unassigned denies reads)
    with pytest.raises(MemdError, match="no write access"):
        asyncio.run(alice.update("gamma-fact", scope="team:gamma", body="hijack", reason="nope"))
    with pytest.raises(MemdError, match="no write access"):
        asyncio.run(alice.forget("global-rule", "nope", scope="global"))
    with pytest.raises(MemdError, match="no read access"):
        asyncio.run(alice.get("unassigned-fact", "project:unassigned"))

    # read_only token can read authorized scopes, denied all writes
    assert asyncio.run(ro_alice.get("alice-note", "user:alice"))["name"] == "alice-note"
    for fn in (
        lambda: ro_alice.save("ro", "user", "d", "b", "user:alice"),
        lambda: ro_alice.update("alice-note", scope="user:alice", body="new", reason="r"),
        lambda: ro_alice.forget("alice-note", "r", scope="user:alice"),
        lambda: ro_alice.move("alice-note", "r", from_scope="user:alice", to_scope="project:solo"),
    ):
        with pytest.raises(MemdError, match="read-only"):
            asyncio.run(fn())

    # Link resolution from project:shared sees team:alpha/alpha-doc
    shared_out = asyncio.run(alice.get("shared-fact", "project:shared"))
    assert "team:alpha/alpha-doc" in shared_out["links_to"]

    # Supersession cannot cross into unauthorized scope
    with pytest.raises(MemdError, match="outside scope visibility"):
        asyncio.run(alice.save("bad-sup", "project", "d", "b", "user:alice", supersedes="user:bob/bob-note"))

    # Backlink/supersession privacy: alice's personal memory linking/superseding global is hidden from bob/root
    asyncio.run(
        alice.save(
            "alice-override",
            "feedback",
            "override",
            "refs [[global-rule]]",
            "user:alice",
            supersedes="global/global-rule",
        )
    )
    assert "user:alice/alice-override" in asyncio.run(alice.get("global-rule", "global"))["linked_from"]
    assert "user:alice/alice-override" in asyncio.run(alice.get("global-rule", "global"))["superseded_by"]
    assert "user:alice/alice-override" not in asyncio.run(bob.get("global-rule", "global"))["linked_from"]
    assert "user:alice/alice-override" not in asyncio.run(root.get("global-rule", "global")).get("superseded_by", [])

    # Move rules: allowed between writable non-global scopes, forbidden into/out of global or viewer or other user
    moved = asyncio.run(alice.move("solo-fact", "promote to team", from_scope="project:solo", to_scope="project:shared"))
    assert moved["memory"]["scope"] == "project:shared"
    with pytest.raises(MemdError, match="no write access"):
        asyncio.run(alice.move("alice-note", "nope", from_scope="user:alice", to_scope="global"))
    with pytest.raises(MemdError, match="no write access"):
        asyncio.run(alice.move("global-rule", "nope", from_scope="global", to_scope="team:alpha"))
    with pytest.raises(MemdError, match="no write access"):
        asyncio.run(alice.move("alice-note", "nope", from_scope="user:alice", to_scope="team:gamma"))
    with pytest.raises(MemdError, match="no write access"):
        asyncio.run(root.move("global-rule", "nope", from_scope="global", to_scope="user:alice"))

    # Update, history changed_by, restore, and forget attribution
    asyncio.run(alice.update("alice-note", scope="user:alice", body="updated body", reason="edit"))
    hist = asyncio.run(alice.history("alice-note", "user:alice"))
    assert hist["versions"][0]["snapshot"]["changed_by"] == "uid-alice"
    assert hist["current"]["updated_by"] == "uid-alice"

    ver = hist["versions"][0]["version"]
    restored = asyncio.run(alice.restore("alice-note", ver, scope="user:alice"))
    assert restored["status"] == "updated"
    assert asyncio.run(alice.get("alice-note", "user:alice"))["body"] == "secret preference"

    asyncio.run(alice.forget("alice-note", "cleanup", scope="user:alice"))
    hist2 = asyncio.run(alice.history("alice-note", "user:alice"))
    assert hist2["versions"][0]["snapshot"]["changed_by"] == "uid-alice"
    assert hist2["current"]["status"] == "archived"

    # Bob cannot read alice's history or restore her memory
    with pytest.raises(MemdError, match="no read access"):
        asyncio.run(bob.history("alice-note", "user:alice"))
    with pytest.raises(MemdError, match="no write access"):
        asyncio.run(bob.restore("alice-note", ver, scope="user:alice"))
