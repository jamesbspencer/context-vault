"""Direct pure unit tests for memd.validation (zero runtime stubs required)."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from memd import validation
from memd.errors import MemdError


def test_slugify_and_normalize_tags():
    assert validation.slugify("  Hello, World! ") == "hello-world"
    with pytest.raises(MemdError, match="letters or digits"):
        validation.slugify("!!!")

    assert validation.normalize_tags(None) is None
    assert validation.normalize_tags(["Foo Bar", "foo-bar", "Baz"]) == ["foo-bar", "baz"]
    with pytest.raises(MemdError, match="list of strings"):
        validation.normalize_tags("nope")  # type: ignore[arg-type]
    with pytest.raises(MemdError, match="at most"):
        validation.normalize_tags([f"tag-{i}" for i in range(validation.MAX_TAGS + 1)])


def test_tag_filter_modes():
    assert validation.tag_filter(None, "any") == ("", [])
    assert validation.tag_filter(["a", "b"], "any") == ("tags && %s::text[]", [["a", "b"]])
    assert validation.tag_filter(["a"], "all", col="m.tags") == ("m.tags @> %s::text[]", [["a"]])
    with pytest.raises(MemdError, match="tag_mode"):
        validation.tag_filter(["a"], "xor")


def test_scope_uuid_clamp_bool():
    assert validation.check_scope("global") == "global"
    assert validation.check_scope("project:my-repo_1.0") == "project:my-repo_1.0"
    assert validation.check_scope("user:alice") == "user:alice"
    assert validation.check_scope("user:alice-1") == "user:alice-1"
    assert validation.check_scope("user:a") == "user:a"
    assert validation.check_scope("user:0a") == "user:0a"
    assert validation.check_scope(f"user:{'a' * 64}") == f"user:{'a' * 64}"
    assert validation.check_scope("team:platform-eng") == "team:platform-eng"
    assert validation.check_scope("team:a") == "team:a"
    assert validation.check_scope("team:1st") == "team:1st"
    assert validation.check_scope(f"team:{'t' * 64}") == f"team:{'t' * 64}"
    for bad in (
        "",
        None,
        123,
        "bad scope",
        "global\n",
        "user:alice\n",
        "team:core\n",
        "project:app\n",
        "user:alice ",
        " team:core",
        "user:",
        "user:Alice",
        "user:-alice",
        "user:alice_1",
        f"user:{'a' * 65}",
        "team:",
        "team:Team",
        "team:-team",
        "team:team.one",
        f"team:{'t' * 65}",
        "org:acme",
    ):
        with pytest.raises(MemdError, match="scope must be"):
            validation.check_scope(bad)  # type: ignore[arg-type]

    uid = validation.check_uuid("12345678-1234-5678-1234-567812345678")
    assert uid == "12345678-1234-5678-1234-567812345678"
    with pytest.raises(MemdError, match="not a document id"):
        validation.check_uuid("not-a-uuid")

    assert validation.clamp_int(50, "k", 1, 10) == 10
    with pytest.raises(MemdError, match="integer"):
        validation.clamp_int(True, "k", 1, 10)

    assert validation.check_bool(False, "refresh") is False
    with pytest.raises(MemdError, match="boolean"):
        validation.check_bool(1, "refresh")


def test_timestamps_and_warnings():
    dt = validation.parse_timestamptz("2027-01-15T12:00:00Z", "expires_at")
    assert dt == datetime(2027, 1, 15, 12, 0, tzinfo=timezone.utc)
    with pytest.raises(MemdError, match="timezone"):
        validation.parse_timestamptz("2027-01-15T12:00:00", "expires_at")
    with pytest.raises(MemdError, match="earlier than or equal"):
        validation.parse_date_range("2027-02-01T00:00:00Z", "2027-01-01T00:00:00Z")

    assert validation.not_expired_sql() == "(expires_at IS NULL OR expires_at > now())"
    assert validation.not_expired_sql("m.") == "(m.expires_at IS NULL OR m.expires_at > now())"
    with pytest.raises(ValueError, match="unexpected alias"):
        validation.not_expired_sql("x.")

    past = datetime(2026, 1, 1, tzinfo=timezone.utc)
    now = datetime(2026, 12, 1, tzinfo=timezone.utc)
    assert validation.past_expiry_warning(past, now=now) is not None
    assert validation.combine_warnings(None, "a", "", "b") == "a b"


def test_hash_parts_iso_and_memory_out():
    assert validation.hash_parts("a", "b") != validation.hash_parts("ab", "")
    assert len(validation.hash_parts("a", "b")) == 64

    dt = datetime(2027, 1, 15, 12, 0, tzinfo=timezone.utc)
    assert validation.iso(None) is None
    assert validation.iso(dt) == "2027-01-15T12:00:00+00:00"

    row = {
        "name": "fact",
        "scope": "global",
        "type": "reference",
        "description": "desc",
        "status": "active",
        "tags": ["a"],
        "updated_at": dt,
        "created_at": dt,
        "body": "hello",
        "source": "mcp",
        "expires_at": dt,
    }
    compact = validation.memory_out(row, body=False)
    assert "body" not in compact
    assert compact["expires_at"] == "2027-01-15T12:00:00+00:00"
    full = validation.memory_out(row, body=True)
    assert full["body"] == "hello"
    assert full["source"] == "mcp"
    assert full["created_at"] == "2027-01-15T12:00:00+00:00"
