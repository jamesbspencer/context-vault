"""Shared test helpers for importing memd modules without DB/runtime packages installed."""

from __future__ import annotations

import importlib
import sys
import types
from typing import Any

import pytest

_OPTIONAL_DEPS = ("anyio", "numpy", "httpx", "psycopg", "psycopg_pool")
_CACHED_MEMD = ("memd.store", "memd.service", "memd.hooks_inbox", "memd.documents", "memd.ingest", "memd.config")


def _install_missing_stubs(
    monkeypatch: pytest.MonkeyPatch,
    unique_violation: type[Exception] | None = None,
) -> bool:
    missing = []
    for mod in _OPTIONAL_DEPS:
        try:
            importlib.import_module(mod)
        except ImportError:
            missing.append(mod)

    if not missing:
        return False

    if "httpx" in missing:
        monkeypatch.setitem(sys.modules, "httpx", types.ModuleType("httpx"))

    if "numpy" in missing:
        np_mod = types.ModuleType("numpy")
        np_mod.float32 = float
        np_mod.asarray = lambda v, dtype=None: list(v)
        monkeypatch.setitem(sys.modules, "numpy", np_mod)

    if "anyio" in missing:
        anyio_mod = types.ModuleType("anyio")
        to_thread_mod = types.ModuleType("anyio.to_thread")

        async def _run_sync(fn, *args):
            return fn(*args)

        to_thread_mod.run_sync = _run_sync
        anyio_mod.to_thread = to_thread_mod
        monkeypatch.setitem(sys.modules, "anyio", anyio_mod)
        monkeypatch.setitem(sys.modules, "anyio.to_thread", to_thread_mod)

    if "psycopg" in missing:
        psycopg_mod = types.ModuleType("psycopg")
        psycopg_mod.__path__ = []
        errors_mod = types.ModuleType("psycopg.errors")
        errors_mod.UniqueViolation = unique_violation or type("UniqueViolation", (Exception,), {})
        conninfo_mod = types.ModuleType("psycopg.conninfo")
        conninfo_mod.make_conninfo = lambda **kw: ""
        psycopg_mod.errors = errors_mod
        psycopg_mod.conninfo = conninfo_mod
        monkeypatch.setitem(sys.modules, "psycopg", psycopg_mod)
        monkeypatch.setitem(sys.modules, "psycopg.errors", errors_mod)
        monkeypatch.setitem(sys.modules, "psycopg.conninfo", conninfo_mod)

    if "psycopg_pool" in missing:
        pool_mod = types.ModuleType("psycopg_pool")
        pool_mod.AsyncConnectionPool = object
        monkeypatch.setitem(sys.modules, "psycopg_pool", pool_mod)

    return True


def load_memd_modules(
    monkeypatch: pytest.MonkeyPatch,
    *,
    unique_violation: type[Exception] | None = None,
) -> tuple[Any, Any]:
    """Import `(memd.config, memd.service)` with minimal stubs for absent optional packages."""
    stubbed = _install_missing_stubs(monkeypatch, unique_violation=unique_violation)
    if stubbed:
        for cached in _CACHED_MEMD:
            if cached in sys.modules:
                monkeypatch.delitem(sys.modules, cached)
        cfg_mod = importlib.import_module("memd.config")
        svc_mod = importlib.import_module("memd.service")
        for cached in _CACHED_MEMD:
            monkeypatch.delitem(sys.modules, cached, raising=False)
        return cfg_mod, svc_mod

    return importlib.import_module("memd.config"), importlib.import_module("memd.service")


def load_service_module(
    monkeypatch: pytest.MonkeyPatch,
    *,
    unique_violation: type[Exception] | None = None,
) -> Any:
    """Import `memd.service` with minimal stubs for absent optional packages."""
    _, svc_mod = load_memd_modules(monkeypatch, unique_violation=unique_violation)
    return svc_mod
