"""Runtime settings for memd-ui, read once from the environment."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit


def _read_secret(var: str, file_var: str) -> str:
    """Return a secret from `<var>` or from the file named by `<file_var>`."""
    if os.environ.get(var):
        return os.environ[var]
    path = os.environ.get(file_var)
    if path:
        return Path(path).read_text(encoding="utf-8").strip()
    return ""


def _int(name: str, default: int) -> int:
    return int(os.environ.get(name, default))


def _float(name: str, default: float) -> float:
    return float(os.environ.get(name, default))


def validate_rpc_url(url: str) -> str:
    """Require an http(s) URL with no embedded credentials, query, or fragment."""
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https"):
        raise ValueError(f"MEMD_RPC_URL must use http:// or https:// (got {parts.scheme!r})")
    if not parts.hostname:
        raise ValueError("MEMD_RPC_URL must include a host")
    if parts.username is not None or parts.password is not None:
        raise ValueError("MEMD_RPC_URL must not contain credentials")
    if parts.query or parts.fragment:
        raise ValueError("MEMD_RPC_URL must not contain query or fragment")
    return url


@dataclass(frozen=True)
class Settings:
    listen_host: str
    listen_port: int
    rpc_url: str
    api_token: str
    timeout: float = 15.0


def load() -> Settings:
    rpc_url = validate_rpc_url(os.environ.get("MEMD_RPC_URL") or "http://127.0.0.1:7811/api/rpc")
    return Settings(
        listen_host=os.environ.get("MEMD_UI_LISTEN_HOST") or "127.0.0.1",
        listen_port=_int("MEMD_UI_LISTEN_PORT", 8080),
        rpc_url=rpc_url,
        api_token=_read_secret("MEMD_API_TOKEN", "MEMD_API_TOKEN_FILE"),
        timeout=_float("MEMD_UI_TIMEOUT", 15.0),
    )
