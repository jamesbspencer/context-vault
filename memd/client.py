"""Client attribution helpers: resolve and sanitize `source` for saved memories."""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

from . import guard

DEFAULT_SOURCE = "mcp"
MAX_SOURCE_LEN = 64
_NON_SLUG = re.compile(r"[^a-z0-9._-]+")


def sanitize_source(raw: Any, default: str = DEFAULT_SOURCE) -> str:
    """Normalize a client identifier to a compact lowercase slug (or `default`).

    Drops secret-shaped values (per `memd.guard`) before lowercasing so a
    misconfigured header never persists a credential in `memories.source`.
    """
    if not isinstance(raw, str):
        return default
    stripped = raw.lstrip()
    if guard.find(stripped[:512]):
        return default
    bounded = stripped[: MAX_SOURCE_LEN * 4]
    cleaned = _NON_SLUG.sub("-", bounded.lower()).strip("._-")
    if not cleaned:
        return default
    return cleaned[:MAX_SOURCE_LEN].rstrip("._-") or default


def resolve_rpc_source(arg_source: Any, header_value: Any, default: str = "manual") -> str:
    """Resolve `source` for `/api/rpc` `save`: explicit arg -> X-Memd-Client header -> `default`."""
    cand = sanitize_source(arg_source, default="")
    if cand:
        return cand
    hdr = sanitize_source(header_value, default="")
    if hdr:
        return hdr
    return default


def resolve_mcp_source(ctx: Any, default: str = DEFAULT_SOURCE) -> str:
    """Resolve client attribution from X-Memd-Client header, then MCP clientInfo.name, else `default`."""
    if ctx is None:
        return default

    # 1. Explicit X-Memd-Client HTTP header
    try:
        headers = getattr(ctx, "headers", None)
        if not headers:
            req = getattr(getattr(ctx, "request_context", None), "request", None)
            headers = getattr(req, "headers", None)
        if isinstance(headers, Mapping):
            for k, v in headers.items():
                if isinstance(k, str) and k.lower() == "x-memd-client":
                    cand = sanitize_source(v, default="")
                    if cand:
                        return cand
    except Exception:
        pass

    # 2. MCP initialize clientInfo.name from ServerSession.client_params
    try:
        session = getattr(ctx, "session", None)
        if session is None:
            session = getattr(getattr(ctx, "request_context", None), "session", None)
        params = getattr(session, "client_params", None)
        info = getattr(params, "client_info", None) or getattr(params, "clientInfo", None)
        name = getattr(info, "name", None)
        cand = sanitize_source(name, default="")
        if cand:
            return cand
    except Exception:
        pass

    return default
