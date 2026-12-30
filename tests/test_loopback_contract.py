"""Shared parameterized contract tests for loopback URL validation across clients."""

from __future__ import annotations

import importlib
import sys
import types

import pytest

from cli import memd_cli
from hooks import memd_hook
from memd_ui import config as ui_config


def _load_openwebui_filter():
    try:
        return importlib.import_module("integrations.openwebui.memd_filter")
    except ModuleNotFoundError:
        pydantic_mod = types.ModuleType("pydantic")
        pydantic_mod.BaseModel = type("BaseModel", (), {})
        pydantic_mod.Field = lambda default=None, **kw: default
        sys.modules["pydantic"] = pydantic_mod
        return importlib.import_module("integrations.openwebui.memd_filter")


memd_filter = _load_openwebui_filter()

_VALID_LOOPBACK = [
    "http://127.0.0.1:7811/api/rpc",
    "https://localhost:7811/api/rpc",
    "http://[::1]:7811/api/rpc",
]

_INVALID_URLS = [
    "file:///etc/passwd",
    "ftp://127.0.0.1:7811/api/rpc",
    "http://user:pass@127.0.0.1:7811/api/rpc",
    "http://127.0.0.1:7811/api/rpc\r\nX-Injected: 1",
    "http://127.0.0.1:0/api/rpc",
    "http://127.0.0.1:99999/api/rpc",
    "http://127.0.0.1:notaport/api/rpc",
    "http://example.com:7811/api/rpc",
]

_VALIDATORS = [
    ("memd_hook", memd_hook.validate_rpc_url, True),
    ("memd_cli", memd_cli.validate_url, True),
    ("openwebui_filter", memd_filter.validate_rpc_url, True),
    # memd_ui/config allows non-loopback docker service names for MEMD_RPC_URL (its *listener* is loopback-only).
    ("memd_ui_config", ui_config.validate_rpc_url, False),
]


@pytest.mark.parametrize("name,validator,_loopback_only", _VALIDATORS)
@pytest.mark.parametrize("url", _VALID_LOOPBACK)
def test_valid_loopback_urls_accepted(name: str, validator, _loopback_only: bool, url: str):
    assert validator(url) == url


@pytest.mark.parametrize("name,validator,loopback_only", _VALIDATORS)
@pytest.mark.parametrize("url", _INVALID_URLS)
def test_invalid_urls_rejected(name: str, validator, loopback_only: bool, url: str):
    if url == "http://example.com:7811/api/rpc" and not loopback_only:
        pytest.skip(f"{name} permits non-loopback container hostnames")
    with pytest.raises((ValueError, memd_cli.CLIError)):
        validator(url)
