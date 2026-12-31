"""Unit tests for memd_fetch/app.py HTTP endpoint and log URL sanitization."""

from __future__ import annotations

import asyncio
import importlib
import json
import sys
import types
from typing import Any

import pytest

from memd_fetch.policy import PolicyError


class _FakeHeaders:
    def __init__(self, pairs: list[tuple[str, str]]):
        self._pairs = [(k.lower(), v) for k, v in pairs]

    def getlist(self, key: str) -> list[str]:
        low = key.lower()
        return [v for k, v in self._pairs if k == low]


class _FakeRequest:
    def __init__(self, body: bytes = b"{}", headers: list[tuple[str, str]] | None = None):
        self._body = body
        self.headers = _FakeHeaders(headers or [])

    async def stream(self):
        if self._body:
            yield self._body


class _FakeJSONResponse:
    def __init__(self, content: Any, status_code: int = 200):
        self.content = content
        self.status_code = status_code


def _load_fetch_app(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setitem(sys.modules, "uvicorn", types.ModuleType("uvicorn"))
    starlette_mod = types.ModuleType("starlette")
    starlette_apps = types.ModuleType("starlette.applications")
    starlette_apps.Starlette = lambda **kw: types.SimpleNamespace(**kw)
    starlette_conc = types.ModuleType("starlette.concurrency")

    async def _run_in_threadpool(fn, *args):
        return fn(*args)

    starlette_conc.run_in_threadpool = _run_in_threadpool
    starlette_req = types.ModuleType("starlette.requests")
    starlette_req.Request = object
    starlette_resp = types.ModuleType("starlette.responses")
    starlette_resp.JSONResponse = _FakeJSONResponse
    starlette_routing = types.ModuleType("starlette.routing")
    starlette_routing.Route = lambda *a, **kw: ("route", a, kw)
    for k, v in (
        ("starlette", starlette_mod),
        ("starlette.applications", starlette_apps),
        ("starlette.concurrency", starlette_conc),
        ("starlette.requests", starlette_req),
        ("starlette.responses", starlette_resp),
        ("starlette.routing", starlette_routing),
    ):
        monkeypatch.setitem(sys.modules, k, v)

    # Stub httpcore and memd_fetch.extract so tests run without runtime fetcher deps.
    if "httpcore" not in sys.modules:
        httpcore_mod = types.ModuleType("httpcore")
        httpcore_mod.NetworkError = type("NetworkError", (Exception,), {})
        httpcore_mod.TimeoutException = type("TimeoutException", (Exception,), {})
        httpcore_mod.ProtocolError = type("ProtocolError", (Exception,), {})
        httpcore_mod.ConnectionPool = object
        httpcore_mod.SyncBackend = object
        httpcore_mod.NetworkStream = object
        monkeypatch.setitem(sys.modules, "httpcore", httpcore_mod)

    extract_mod = types.ModuleType("memd_fetch.extract")
    extract_mod._decode = lambda body, charset=None: body.decode(charset or "utf-8", errors="replace")
    extract_mod.extract = lambda *a, **kw: ("Title", "Body")
    extract_mod.extract_links = lambda *a, **kw: []
    monkeypatch.setitem(sys.modules, "memd_fetch.extract", extract_mod)

    # Avoid reading /etc/memd-fetch/fetch.yaml at import time.
    monkeypatch.setenv("MEMD_FETCH_POLICY", "/nonexistent/fetch.yaml")
    monkeypatch.delitem(sys.modules, "memd_fetch.fetcher", raising=False)
    monkeypatch.delitem(sys.modules, "memd_fetch.app", raising=False)
    fetcher_mod = importlib.import_module("memd_fetch.fetcher")
    app_mod = importlib.import_module("memd_fetch.app")
    return app_mod, fetcher_mod.FetchError


def test_safe_log_url_strips_userinfo_query_fragment_and_control_chars(monkeypatch: pytest.MonkeyPatch):
    app, _ = _load_fetch_app(monkeypatch)
    cleaned = app._safe_log_url("HTTPS://user:pass@Example.COM:8443/docs/page\r\n?token=secret#frag")
    assert cleaned == "https://example.com:8443/docs/page"
    assert "user" not in cleaned
    assert "pass" not in cleaned
    assert "secret" not in cleaned
    assert "\r" not in cleaned and "\n" not in cleaned
    assert app._safe_log_url("not-a-url") == "<invalid-url>"


def test_fetch_endpoint_status_mapping(monkeypatch: pytest.MonkeyPatch):
    app, fetch_error = _load_fetch_app(monkeypatch)

    # Duplicate Content-Length -> 400
    resp = asyncio.run(
        app.fetch_endpoint(_FakeRequest(b"{}", headers=[("content-length", "2"), ("content-length", "2")]))
    )
    assert resp.status_code == 400
    assert resp.content["code"] == "bad_request"

    # Invalid Content-Length -> 400
    resp = asyncio.run(app.fetch_endpoint(_FakeRequest(b"{}", headers=[("content-length", "-1")])))
    assert resp.status_code == 400

    # Oversized Content-Length -> 413
    resp = asyncio.run(
        app.fetch_endpoint(_FakeRequest(b"{}", headers=[("content-length", str(app.MAX_REQUEST_BYTES + 1))]))
    )
    assert resp.status_code == 413
    assert resp.content["code"] == "too_large"

    # URL too long -> 400
    too_long = json.dumps({"url": "https://example.com/" + "a" * app.MAX_URL_LENGTH}).encode()
    resp = asyncio.run(app.fetch_endpoint(_FakeRequest(too_long)))
    assert resp.status_code == 400

    # Invalid JSON / missing url -> 400
    resp = asyncio.run(app.fetch_endpoint(_FakeRequest(b'{"etag":"x"}')))
    assert resp.status_code == 400

    # PolicyError -> 403
    def raise_policy(url, etag, lm):
        raise PolicyError("blocked host", "blocked_address")

    monkeypatch.setattr(app, "_do_fetch", raise_policy)
    resp = asyncio.run(app.fetch_endpoint(_FakeRequest(b'{"url":"https://127.0.0.1/secret"}')))
    assert resp.status_code == 403
    assert resp.content["code"] == "blocked_address"

    # FetchError -> 422
    def raise_fetch(url, etag, lm):
        raise fetch_error("too big", "too_large")

    monkeypatch.setattr(app, "_do_fetch", raise_fetch)
    resp = asyncio.run(app.fetch_endpoint(_FakeRequest(b'{"url":"https://example.com/big"}')))
    assert resp.status_code == 422
    assert resp.content["code"] == "too_large"

    # Success -> 200
    monkeypatch.setattr(app, "_do_fetch", lambda url, etag, lm: {"status": "ok", "final_url": url})
    resp = asyncio.run(app.fetch_endpoint(_FakeRequest(b'{"url":"https://example.com/ok"}')))
    assert resp.status_code == 200
    assert resp.content["status"] == "ok"
