"""Pure principal, RBAC access policy, and token helpers for memd (zero I/O, no adapter)."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import secrets
from types import MappingProxyType
from typing import Any, Literal
import uuid

from .errors import MemdError
from .validation import check_scope

INSTANCE_ROLES = ("admin", "member")
TEAM_ROLES = ("owner", "editor", "viewer")
_TEAM_WRITE_ROLES = frozenset(("owner", "editor"))
TOKEN_PREFIX = "memd_"
TOKEN_DISPLAY_PREFIX_LEN = 12
MAX_DISPLAY_TEXT_LEN = 200


def hash_token(raw_token: str) -> str:
    """Return the lowercase SHA-256 hex digest of a raw bearer token."""
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def generate_token() -> tuple[str, str, str]:
    """Generate ``(raw_token, token_hash, token_prefix)`` for a new API token."""
    raw = f"{TOKEN_PREFIX}{secrets.token_urlsafe(32)}"
    return raw, hash_token(raw), raw[:TOKEN_DISPLAY_PREFIX_LEN]


def check_entity_slug(kind: Literal["user", "team", "project"], value: str) -> str:
    """Validate a ``user``/``team`` slug or ``project`` key as a string matching scope rules."""
    if not isinstance(value, str):
        raise MemdError(f"{kind} {'key' if kind == 'project' else 'slug'} must be a string")
    check_scope(f"{kind}:{value}")
    return value


def check_role(value: str, allowed: tuple[str, ...], field: str = "role") -> str:
    """Validate that ``value`` is one of the allowed role names."""
    if not isinstance(value, str) or value not in allowed:
        raise MemdError(f"{field} must be one of {', '.join(allowed)}")
    return value


def check_display_text(value: str, field: str, max_len: int = MAX_DISPLAY_TEXT_LEN) -> str:
    """Validate a short human-readable label/display_name with no control characters."""
    if not isinstance(value, str):
        raise MemdError(f"{field} must be a string")
    if len(value) > max_len:
        raise MemdError(f"{field} must be at most {max_len} characters")
    if any(ord(c) < 32 or ord(c) == 127 for c in value):
        raise MemdError(f"{field} must not contain control characters")
    return value


def check_expires_at(expires_at: datetime | None) -> datetime | None:
    """Validate an optional expiration timestamp is timezone-aware and normalize to UTC."""
    if expires_at is None:
        return None
    if not isinstance(expires_at, datetime) or expires_at.tzinfo is None or expires_at.utcoffset() is None:
        raise MemdError("expires_at must be a timezone-aware datetime or None")
    return expires_at.astimezone(timezone.utc)


def is_uuid(value: str) -> bool:
    """Return True if ``value`` parses as a UUID."""
    try:
        uuid.UUID(value)
        return True
    except ValueError:
        return False


def scope_visible(
    row_scope: str,
    allowed_scopes: frozenset[str] | None,
    owner_user_slug: str | None = None,
) -> bool:
    """Return True if a row in ``row_scope`` is visible to the caller.

    Strictly isolates ``user:<other>`` even for admin principals
    (``allowed_scopes is None``).
    """
    if allowed_scopes is not None:
        return row_scope in allowed_scopes
    if row_scope.startswith("user:"):
        return owner_user_slug is not None and row_scope == f"user:{owner_user_slug}"
    return True


def visible_history(
    current_scope: str,
    versions: list[dict[str, Any]],
    allowed_scopes: frozenset[str] | None,
    owner_user_slug: str | None = None,
) -> list[dict[str, Any]]:
    """Drop versions (newest first) from scopes the caller can't read.

    Each version holds the state before a change, while its reason describes the result, so
    hide the reason as well when the change moved the memory to an unreadable scope.
    """
    out: list[dict[str, Any]] = []
    scope_after = current_scope
    for h in versions:
        scope = h["snapshot"].get("scope", current_scope)
        if scope_visible(scope, allowed_scopes, owner_user_slug):
            readable = scope_visible(scope_after, allowed_scopes, owner_user_slug)
            out.append(h if readable else {**h, "reason": "moved to a scope you can't read"})
        scope_after = scope
    return out


def resolve_link_scopes(scope: str, team_projects: Mapping[str, str]) -> tuple[str, ...]:
    """Scope Visibility order for Memory Links and Supersession from ``scope``."""
    kind, value = parse_scope(scope)
    if kind == "global":
        return ("global",)
    if kind == "project":
        assert value is not None
        team_slug = team_projects.get(value)
        if team_slug is not None:
            return (scope, f"team:{team_slug}", "global")
    return (scope, "global")


@dataclass(frozen=True)
class Principal:
    """Authenticated caller identity and preloaded authorization grants."""

    user_id: str | None
    slug: str | None
    instance_role: Literal["admin", "member"]
    is_bootstrap: bool = False
    read_only: bool = False
    team_roles: Mapping[str, str] = field(default_factory=dict)
    owned_projects: frozenset[str] = frozenset()
    team_projects: Mapping[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.instance_role not in INSTANCE_ROLES:
            raise MemdError(f"invalid instance_role: {self.instance_role!r}")
        if self.slug is not None:
            if not isinstance(self.slug, str):
                raise MemdError("principal slug must be a string or None")
            check_scope(f"user:{self.slug}")
        for team_slug, role in self.team_roles.items():
            if not isinstance(team_slug, str):
                raise MemdError("team slug must be a string")
            check_scope(f"team:{team_slug}")
            if role not in TEAM_ROLES:
                raise MemdError(f"invalid team role {role!r} for team {team_slug!r}")
        if not isinstance(self.team_roles, MappingProxyType):
            object.__setattr__(self, "team_roles", MappingProxyType(dict(self.team_roles)))
        if not isinstance(self.owned_projects, frozenset):
            object.__setattr__(self, "owned_projects", frozenset(self.owned_projects))
        if not isinstance(self.team_projects, MappingProxyType):
            object.__setattr__(self, "team_projects", MappingProxyType(dict(self.team_projects)))


BOOTSTRAP_ADMIN = Principal(
    user_id=None,
    slug=None,
    instance_role="admin",
    is_bootstrap=True,
    read_only=False,
)


def parse_scope(scope: str) -> tuple[str, str | None]:
    """Validate and split a scope into ``(kind, value)``."""
    check_scope(scope)
    if scope == "global":
        return ("global", None)
    kind, value = scope.split(":", 1)
    return (kind, value)


class AccessPolicy:
    """Single source of truth for multi-user and team authorization rules."""

    def __init__(self, principal: Principal) -> None:
        self.principal = principal

    @property
    def is_admin(self) -> bool:
        return self.principal.instance_role == "admin"

    def require_admin(self, action: str = "perform this action") -> None:
        if not self.is_admin:
            raise MemdError(f"forbidden: admin privileges required to {action}")

    def require_writable(self) -> None:
        if self.principal.read_only:
            raise MemdError("forbidden: read-only token cannot write")

    def require_team_owner_or_admin(self, team_slug: str) -> None:
        check_entity_slug("team", team_slug)
        self.require_writable()
        if not self.is_admin and self.principal.team_roles.get(team_slug) != "owner":
            raise MemdError("forbidden: admin or team owner privileges required to manage team members")

    def can_read(self, scope: str) -> bool:
        kind, value = parse_scope(scope)
        if kind == "global":
            return True
        if kind == "user":
            # Strictly private: even admin (including BOOTSTRAP_ADMIN) cannot read user:<other>.
            return self.principal.slug is not None and value == self.principal.slug
        if kind == "team":
            assert value is not None
            return self.is_admin or value in self.principal.team_roles
        # kind == "project"
        assert value is not None
        if value in self.principal.owned_projects:
            return True
        team_slug = self.principal.team_projects.get(value)
        if team_slug is not None and team_slug in self.principal.team_roles:
            return True
        return self.is_admin

    def require_read(self, scope: str) -> str:
        check_scope(scope)
        if not self.can_read(scope):
            raise MemdError(f"forbidden: no read access to scope {scope!r}")
        return scope

    def can_write(self, scope: str) -> bool:
        kind, value = parse_scope(scope)
        if self.principal.read_only:
            return False
        if kind == "global":
            return self.is_admin
        if kind == "user":
            # Strictly private: even admin (including BOOTSTRAP_ADMIN) cannot write user:<other>.
            return self.principal.slug is not None and value == self.principal.slug
        if kind == "team":
            assert value is not None
            if self.is_admin:
                return True
            return self.principal.team_roles.get(value) in _TEAM_WRITE_ROLES
        # kind == "project"
        assert value is not None
        if value in self.principal.owned_projects:
            return True
        team_slug = self.principal.team_projects.get(value)
        if team_slug is not None and self.principal.team_roles.get(team_slug) in _TEAM_WRITE_ROLES:
            return True
        return self.is_admin

    def require_write(self, scope: str) -> str:
        check_scope(scope)
        if self.principal.read_only:
            raise MemdError("forbidden: read-only token cannot write")
        if not self.can_write(scope):
            raise MemdError(f"forbidden: no write access to scope {scope!r}")
        return scope

    def require_move(self, src_scope: str, dst_scope: str) -> None:
        self.require_write(src_scope)
        self.require_write(dst_scope)

    def visible_scopes(self, requested: str | None) -> frozenset[str] | None:
        """Return allowed scopes for a query.

        Returns ``frozenset({requested})`` if an explicit scope is permitted (raises ``MemdError``
        otherwise). When ``requested`` is ``None``:
        - For ``member`` principals, returns the finite set of authorized scopes.
        - For ``admin`` principals, returns ``None`` (caller must still exclude ``user:<other>``
          at the store boundary so strict personal-scope privacy holds).
        """
        if requested is not None:
            self.require_read(requested)
            return frozenset({requested})
        if self.is_admin:
            return None
        scopes: set[str] = {"global"}
        if self.principal.slug is not None:
            scopes.add(f"user:{self.principal.slug}")
        for team_slug in self.principal.team_roles:
            scopes.add(f"team:{team_slug}")
        for project_key in self.principal.owned_projects:
            scopes.add(f"project:{project_key}")
        for project_key, team_slug in self.principal.team_projects.items():
            if team_slug in self.principal.team_roles:
                scopes.add(f"project:{project_key}")
        return frozenset(scopes)

    def link_scopes(self, source_scope: str) -> tuple[str, ...]:
        """Scope Visibility order for Memory Links and Supersession from ``source_scope``.

        Callers are responsible for authorizing ``source_scope`` first and populating
        ``team_projects`` on admin principals when team-owned project link resolution is needed.
        """
        kind, value = parse_scope(source_scope)
        if kind == "project":
            assert value is not None
            team_slug = self.principal.team_projects.get(value)
            if team_slug is not None and not (self.is_admin or team_slug in self.principal.team_roles):
                return (source_scope, "global")
        return resolve_link_scopes(source_scope, self.principal.team_projects)
