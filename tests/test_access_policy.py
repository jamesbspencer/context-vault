"""Pure unit tests for memd.policy (Principal, BOOTSTRAP_ADMIN, and AccessPolicy)."""

from __future__ import annotations

import pytest

from memd.errors import MemdError
from memd.policy import BOOTSTRAP_ADMIN, AccessPolicy, Principal, parse_scope


def _member(
    slug: str = "alice",
    *,
    read_only: bool = False,
    team_roles: dict[str, str] | None = None,
    owned_projects: frozenset[str] | None = None,
    team_projects: dict[str, str] | None = None,
) -> Principal:
    return Principal(
        user_id=f"uid-{slug}",
        slug=slug,
        instance_role="member",
        is_bootstrap=False,
        read_only=read_only,
        team_roles=team_roles or {},
        owned_projects=owned_projects or frozenset(),
        team_projects=team_projects or {},
    )


def _admin(slug: str = "root", *, read_only: bool = False) -> Principal:
    return Principal(
        user_id=f"uid-{slug}",
        slug=slug,
        instance_role="admin",
        is_bootstrap=False,
        read_only=read_only,
    )


def test_principal_immutability_and_validation():
    raw_teams = {"core": "editor"}
    raw_projects = {"app": "core"}
    raw_owned = {"solo"}
    p = _member("alice", team_roles=raw_teams, owned_projects=raw_owned, team_projects=raw_projects)  # type: ignore[arg-type]
    # Mutating caller containers does not mutate Principal grants.
    raw_teams["core"] = "owner"
    raw_projects["other"] = "core"
    raw_owned.add("injected")
    assert p.team_roles["core"] == "editor"
    assert "other" not in p.team_projects
    assert p.owned_projects == frozenset({"solo"})
    with pytest.raises(TypeError):
        p.team_roles["x"] = "viewer"  # type: ignore[index]
    with pytest.raises(TypeError):
        p.team_projects["x"] = "core"  # type: ignore[index]

    with pytest.raises(MemdError, match="invalid instance_role"):
        Principal(user_id="1", slug="a", instance_role="superadmin")  # type: ignore[arg-type]
    with pytest.raises(MemdError, match="invalid team role"):
        Principal(user_id="1", slug="a", instance_role="member", team_roles={"core": "admin"})
    with pytest.raises(MemdError, match="scope must be"):
        Principal(user_id="1", slug="", instance_role="member")
    with pytest.raises(MemdError, match="scope must be"):
        Principal(user_id="1", slug="Alice", instance_role="member")
    with pytest.raises(MemdError, match="scope must be"):
        Principal(user_id="1", slug="alice", instance_role="member", team_roles={"BadTeam": "viewer"})
    with pytest.raises(MemdError, match="must be a string or None"):
        Principal(user_id="1", slug=123, instance_role="member")  # type: ignore[arg-type]


def test_parse_scope():
    assert parse_scope("global") == ("global", None)
    assert parse_scope("project:my-repo_1.0") == ("project", "my-repo_1.0")
    assert parse_scope("user:alice") == ("user", "alice")
    assert parse_scope("team:core") == ("team", "core")
    for bad in ("user:BadSlug", "global\n", "user:alice\n"):
        with pytest.raises(MemdError, match="scope must be"):
            parse_scope(bad)


def test_bootstrap_admin_and_strict_user_privacy():
    policy = AccessPolicy(BOOTSTRAP_ADMIN)
    assert BOOTSTRAP_ADMIN.instance_role == "admin"
    assert BOOTSTRAP_ADMIN.read_only is False
    assert BOOTSTRAP_ADMIN.is_bootstrap is True
    assert BOOTSTRAP_ADMIN.user_id is None
    assert BOOTSTRAP_ADMIN.slug is None
    policy.require_admin("manage users")

    assert policy.visible_scopes(None) is None
    assert policy.can_read("global") is True
    assert policy.can_write("global") is True
    assert policy.can_read("project:unassigned") is True
    assert policy.can_write("project:unassigned") is True
    assert policy.can_read("team:core") is True
    assert policy.can_write("team:core") is True

    # Strict privacy: even bootstrap admin cannot read/write user:<slug>.
    assert policy.can_read("user:alice") is False
    assert policy.can_write("user:alice") is False
    with pytest.raises(MemdError, match="no read access"):
        policy.require_read("user:alice")
    with pytest.raises(MemdError, match="no write access"):
        policy.require_write("user:alice")
    with pytest.raises(MemdError, match="no read access"):
        policy.visible_scopes("user:alice")


def test_admin_can_access_own_user_scope_only():
    policy = AccessPolicy(_admin("root"))
    assert policy.can_read("user:root") is True
    assert policy.can_write("user:root") is True
    assert policy.can_read("user:alice") is False
    assert policy.can_write("user:alice") is False
    assert policy.can_read("project:unassigned") is True
    assert policy.can_write("project:unassigned") is True
    assert policy.can_read("team:core") is True
    assert policy.can_write("team:core") is True
    assert policy.can_read("global") is True
    assert policy.can_write("global") is True


def test_member_permissions_and_unassigned_project_fail_closed():
    alice = _member(
        "alice",
        team_roles={"alpha": "owner", "beta": "editor", "gamma": "viewer"},
        owned_projects=frozenset({"alice-proj"}),
        team_projects={
            "alpha-proj": "alpha",
            "beta-proj": "beta",
            "gamma-proj": "gamma",
            "hidden-proj": "other-team",
        },
    )
    policy = AccessPolicy(alice)

    with pytest.raises(MemdError, match="admin privileges"):
        policy.require_admin("create users")

    # global: read allowed, write denied
    assert policy.can_read("global") is True
    assert policy.can_write("global") is False

    # personal scopes
    assert policy.can_read("user:alice") is True
    assert policy.can_write("user:alice") is True
    assert policy.can_read("user:bob") is False
    assert policy.can_write("user:bob") is False

    # team scopes
    assert (policy.can_read("team:alpha"), policy.can_write("team:alpha")) == (True, True)
    assert (policy.can_read("team:beta"), policy.can_write("team:beta")) == (True, True)
    assert (policy.can_read("team:gamma"), policy.can_write("team:gamma")) == (True, False)
    assert (policy.can_read("team:other"), policy.can_write("team:other")) == (False, False)

    # project scopes
    assert (policy.can_read("project:alice-proj"), policy.can_write("project:alice-proj")) == (True, True)
    assert (policy.can_read("project:alpha-proj"), policy.can_write("project:alpha-proj")) == (True, True)
    assert (policy.can_read("project:beta-proj"), policy.can_write("project:beta-proj")) == (True, True)
    assert (policy.can_read("project:gamma-proj"), policy.can_write("project:gamma-proj")) == (True, False)
    # unassigned / non-member team projects fail closed
    assert (policy.can_read("project:unassigned"), policy.can_write("project:unassigned")) == (False, False)
    assert (policy.can_read("project:hidden-proj"), policy.can_write("project:hidden-proj")) == (False, False)

    # member with slug=None fails closed on personal scopes and omits user: from visible_scopes
    no_slug = AccessPolicy(Principal(user_id="u0", slug=None, instance_role="member"))
    assert no_slug.can_read("user:alice") is False
    assert no_slug.can_write("user:alice") is False
    assert no_slug.visible_scopes(None) == frozenset({"global"})


def test_read_only_tokens_deny_all_writes():
    ro_member = AccessPolicy(_member("alice", read_only=True, team_roles={"core": "owner"}))
    assert ro_member.can_read("user:alice") is True
    assert ro_member.can_write("user:alice") is False
    assert ro_member.can_read("team:core") is True
    assert ro_member.can_write("team:core") is False
    with pytest.raises(MemdError, match="read-only"):
        ro_member.require_write("user:alice")
    with pytest.raises(MemdError, match="read-only"):
        ro_member.require_move("user:alice", "team:core")

    ro_admin = AccessPolicy(_admin("root", read_only=True))
    assert ro_admin.can_read("global") is True
    assert ro_admin.can_write("global") is False
    with pytest.raises(MemdError, match="read-only"):
        ro_admin.require_write("global")
    with pytest.raises(MemdError, match="read-only"):
        ro_admin.require_move("global", "team:core")


def test_require_move_rules():
    alice = AccessPolicy(
        _member(
            "alice",
            team_roles={"alpha": "editor", "gamma": "viewer"},
            owned_projects=frozenset({"alice-proj"}),
            team_projects={"alpha-proj": "alpha", "gamma-proj": "gamma"},
        )
    )
    # Allowed: write on both non-global scopes
    alice.require_move("user:alice", "project:alice-proj")
    alice.require_move("team:alpha", "project:alpha-proj")

    # Denied: viewer destination or source
    with pytest.raises(MemdError, match="no write access"):
        alice.require_move("user:alice", "team:gamma")
    with pytest.raises(MemdError, match="no write access"):
        alice.require_move("project:gamma-proj", "user:alice")

    # Denied: non-admin moving into or out of global
    with pytest.raises(MemdError, match="no write access"):
        alice.require_move("user:alice", "global")
    with pytest.raises(MemdError, match="no write access"):
        alice.require_move("global", "user:alice")

    # Admin can move between global and non-private scopes, still blocked on user:<other>
    admin = AccessPolicy(_admin("root"))
    admin.require_move("global", "team:alpha")
    admin.require_move("team:alpha", "global")
    with pytest.raises(MemdError, match="no write access"):
        admin.require_move("global", "user:alice")


def test_visible_scopes():
    admin = AccessPolicy(_admin("root"))
    assert admin.visible_scopes(None) is None
    assert admin.visible_scopes("global") == frozenset({"global"})
    assert admin.visible_scopes("user:root") == frozenset({"user:root"})
    with pytest.raises(MemdError, match="no read access"):
        admin.visible_scopes("user:alice")

    alice = AccessPolicy(
        _member(
            "alice",
            team_roles={"alpha": "viewer"},
            owned_projects=frozenset({"alice-proj"}),
            team_projects={"alpha-proj": "alpha", "hidden-proj": "other-team"},
        )
    )
    assert alice.visible_scopes(None) == frozenset(
        {"global", "user:alice", "team:alpha", "project:alice-proj", "project:alpha-proj"}
    )
    assert alice.visible_scopes("team:alpha") == frozenset({"team:alpha"})
    with pytest.raises(MemdError, match="no read access"):
        alice.visible_scopes("user:bob")
    with pytest.raises(MemdError, match="no read access"):
        alice.visible_scopes("project:unassigned")


def test_link_scopes():
    alice = AccessPolicy(
        _member(
            "alice",
            team_roles={"alpha": "editor"},
            owned_projects=frozenset({"solo"}),
            team_projects={"shared": "alpha", "hidden-proj": "other-team"},
        )
    )
    assert alice.link_scopes("global") == ("global",)
    assert alice.link_scopes("user:alice") == ("user:alice", "global")
    assert alice.link_scopes("team:alpha") == ("team:alpha", "global")
    assert alice.link_scopes("project:solo") == ("project:solo", "global")
    assert alice.link_scopes("project:shared") == ("project:shared", "team:alpha", "global")
    # Non-member team is not leaked into link resolution.
    assert alice.link_scopes("project:hidden-proj") == ("project:hidden-proj", "global")

    admin_empty = AccessPolicy(_admin("root"))
    assert admin_empty.link_scopes("project:shared") == ("project:shared", "global")
    admin_loaded = AccessPolicy(
        Principal(
            user_id="uid-root",
            slug="root",
            instance_role="admin",
            team_projects={"shared": "alpha"},
        )
    )
    assert admin_loaded.link_scopes("project:shared") == ("project:shared", "team:alpha", "global")


def test_invalid_scopes_rejected_by_policy_methods():
    policy = AccessPolicy(_member("alice"))
    for fn in (policy.require_read, policy.require_write, policy.visible_scopes, policy.link_scopes):
        with pytest.raises(MemdError, match="scope must be"):
            fn("user:alice\n")
    with pytest.raises(MemdError, match="scope must be"):
        policy.require_move("global\n", "user:alice")
