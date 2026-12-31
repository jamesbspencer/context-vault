"""Bearer token authenticator resolving raw tokens to immutable Principals."""

from __future__ import annotations

import hmac
from collections.abc import Callable
from typing import TYPE_CHECKING

from .policy import BOOTSTRAP_ADMIN, Principal

if TYPE_CHECKING:
    from .store import MemdStore


class Authenticator:
    """Resolve raw Bearer tokens to ``Principal`` instances at the HTTP seam.

    1. Constant-time match against ``MEMD_API_TOKEN`` first → ``BOOTSTRAP_ADMIN``.
    2. Otherwise delegate to ``store.lookup_token(raw_token)`` (SHA-256 hash lookup
       enforcing active user, unrevoked, and unexpired).
    """

    def __init__(
        self,
        bootstrap_token: str,
        store_getter: Callable[[], MemdStore | None] | None = None,
    ):
        self._bootstrap_token = bootstrap_token.encode("utf-8") if bootstrap_token else b""
        self._store_getter = store_getter

    async def resolve(self, raw_token: str) -> Principal | None:
        if not raw_token:
            return None
        try:
            raw_bytes = raw_token.encode("utf-8")
        except UnicodeEncodeError:
            return None
        if self._bootstrap_token and hmac.compare_digest(raw_bytes, self._bootstrap_token):
            return BOOTSTRAP_ADMIN
        store = self._store_getter() if self._store_getter is not None else None
        if store is None:
            return None
        row = await store.lookup_token(raw_token)
        if not row:
            return None
        return Principal(
            user_id=row["user_id"],
            slug=row["slug"],
            instance_role=row["instance_role"],
            is_bootstrap=False,
            read_only=bool(row["read_only"]),
            team_roles=row.get("team_roles") or {},
            owned_projects=row.get("owned_projects") or frozenset(),
            team_projects=row.get("team_projects") or {},
        )
