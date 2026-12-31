"""Tests for memd_fetch.fetcher IP fallback, fragment stripping, and redirect headers."""

from __future__ import annotations

import contextlib
import sys
import types
from unittest.mock import patch

import pytest

from memd_fetch import policy


def _load_fetcher():
    """Import memd_fetch.fetcher using a minimal httpcore shim when absent."""
    injected = False
    if "httpcore" not in sys.modules:
        try:
            import httpcore  # noqa: F401
        except ImportError:
            mod = types.ModuleType("httpcore")

            class _ConnectError(Exception):
                pass

            class _TimeoutException(Exception):
                pass

            class _ConnectTimeout(_TimeoutException):
                pass

            class _NetworkError(Exception):
                pass

            class _ProtocolError(Exception):
                pass

            class _SyncBackend:
                def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
                    raise NotImplementedError

            class _ConnectionPool:
                def __init__(self, **_kwargs):
                    pass

            mod.ConnectError = _ConnectError
            mod.TimeoutException = _TimeoutException
            mod.ConnectTimeout = _ConnectTimeout
            mod.NetworkError = _NetworkError
            mod.ProtocolError = _ProtocolError
            mod.SyncBackend = _SyncBackend
            mod.ConnectionPool = _ConnectionPool
            sys.modules["httpcore"] = mod
            injected = True
    try:
        from memd_fetch import fetcher as mod_fetcher

        return mod_fetcher
    finally:
        if injected:
            sys.modules.pop("httpcore", None)


fetcher = _load_fetcher()


def test_guarded_backend_falls_back_across_validated_ips():
    pol = policy.Policy()
    v6 = "2606:2800:220:1:248:1893:25c8:1946"
    backend = fetcher.GuardedBackend(pol, resolver=lambda _h, _p: [v6, "93.184.216.34"])
    attempted: list[str] = []

    def fake_connect(self, host, port, **_kwargs):
        attempted.append(host)
        if host == v6:
            raise fetcher.httpcore.ConnectError("Network is unreachable")
        return "connected-stream"

    with patch.object(fetcher.httpcore.SyncBackend, "connect_tcp", fake_connect):
        result = backend.connect_tcp("example.com", 443)

    assert result == "connected-stream"
    assert attempted == [v6, "93.184.216.34"]


def test_guarded_backend_raises_last_error_when_all_ips_fail():
    pol = policy.Policy()
    v6 = "2606:2800:220:1:248:1893:25c8:1946"
    backend = fetcher.GuardedBackend(pol, resolver=lambda _h, _p: [v6, "93.184.216.34"])

    def fake_connect(self, host, port, **_kwargs):
        raise OSError(f"failed {host}")

    with patch.object(fetcher.httpcore.SyncBackend, "connect_tcp", fake_connect):
        with pytest.raises(OSError, match="failed 93.184.216.34"):
            backend.connect_tcp("example.com", 443)


def test_guarded_backend_falls_back_on_connect_timeout_with_bounded_budget():
    pol = policy.Policy()
    v6 = "2606:2800:220:1:248:1893:25c8:1946"
    backend = fetcher.GuardedBackend(pol, resolver=lambda _h, _p: [v6, "93.184.216.34"])
    seen_timeouts: list[tuple[str, float | None]] = []

    def fake_connect(self, host, port, timeout=None, **_kwargs):
        seen_timeouts.append((host, timeout))
        if host == v6:
            raise fetcher.httpcore.ConnectTimeout("SYN timeout")
        return "connected-v4"

    with patch.object(fetcher.httpcore.SyncBackend, "connect_tcp", fake_connect):
        result = backend.connect_tcp("example.com", 443, timeout=10.0)

    assert result == "connected-v4"
    assert [h for h, _ in seen_timeouts] == [v6, "93.184.216.34"]
    # First IP gets half the total budget (5.0s), second gets the remaining budget (<= 10.0s).
    assert seen_timeouts[0][1] is not None and seen_timeouts[0][1] <= 5.01
    assert seen_timeouts[1][1] is not None and seen_timeouts[1][1] <= 10.01


def test_guarded_backend_rejects_blocked_ip_before_connecting():
    pol = policy.Policy()
    v6 = "2606:2800:220:1:248:1893:25c8:1946"
    backend = fetcher.GuardedBackend(pol, resolver=lambda _h, _p: [v6, "169.254.169.254"])

    with patch.object(fetcher.httpcore.SyncBackend, "connect_tcp") as mock_connect:
        with pytest.raises(policy.PolicyError) as exc:
            backend.connect_tcp("example.com", 443)
    assert exc.value.code == "blocked_address"
    mock_connect.assert_not_called()


class _FakeStreamResp:
    def __init__(self, status: int, headers: list[tuple[bytes, bytes]], body: bytes = b""):
        self.status = status
        self.headers = headers
        self._body = body

    def iter_stream(self):
        if self._body:
            yield self._body


class _FakePool:
    def __init__(self, responses: list[_FakeStreamResp], seen: list[tuple[str, dict[str, str]]]):
        self._responses = list(responses)
        self._seen = seen

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    @contextlib.contextmanager
    def stream(self, _method: str, url: str, headers: list[tuple[bytes, bytes]], **_kwargs):
        hdrs = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in headers}
        self._seen.append((url, hdrs))
        yield self._responses.pop(0)


def test_fetch_strips_fragments_and_drops_conditional_headers_on_redirect():
    seen: list[tuple[str, dict[str, str]]] = []
    responses = [
        _FakeStreamResp(302, [(b"Location", b"https://other.example.com/target#section")]),
        _FakeStreamResp(200, [(b"Content-Type", b"text/plain")], b"hello world"),
    ]
    pol = policy.Policy()
    with patch.object(fetcher.httpcore, "ConnectionPool", return_value=_FakePool(responses, seen)):
        resp = fetcher.fetch(
            pol,
            "https://example.com/start#frag",
            etag='"abc"',
            last_modified="Mon, 01 Jan 2026 00:00:00 GMT",
        )

    assert resp is not None
    assert resp.final_url == "https://other.example.com/target"
    assert seen[0][0] == "https://example.com/start"
    assert seen[0][1]["if-none-match"] == '"abc"'
    assert seen[0][1]["if-modified-since"] == "Mon, 01 Jan 2026 00:00:00 GMT"
    assert seen[1][0] == "https://other.example.com/target"
    assert "if-none-match" not in seen[1][1]
    assert "if-modified-since" not in seen[1][1]


def test_fetch_preserves_conditional_headers_on_same_url_redirect():
    seen: list[tuple[str, dict[str, str]]] = []
    responses = [
        _FakeStreamResp(302, [(b"Location", b"https://example.com/start#other")]),
        _FakeStreamResp(304, []),
    ]
    pol = policy.Policy()
    with patch.object(fetcher.httpcore, "ConnectionPool", return_value=_FakePool(responses, seen)):
        resp = fetcher.fetch(
            pol,
            "https://example.com/start",
            etag='"abc"',
            last_modified="Mon, 01 Jan 2026 00:00:00 GMT",
        )

    assert resp is None
    assert seen[1][0] == "https://example.com/start"
    assert seen[1][1]["if-none-match"] == '"abc"'
    assert seen[1][1]["if-modified-since"] == "Mon, 01 Jan 2026 00:00:00 GMT"


def test_fetch_error_and_redirect_guard_branches():
    pol = policy.Policy(max_redirects=1, max_bytes=10)

    # Redirect without Location
    with patch.object(
        fetcher.httpcore,
        "ConnectionPool",
        return_value=_FakePool([_FakeStreamResp(302, [])], []),
    ):
        with pytest.raises(fetcher.FetchError) as exc_info:
            fetcher.fetch(pol, "https://example.com/start")
        assert exc_info.value.code == "bad_redirect"

    # Too many redirects
    with patch.object(
        fetcher.httpcore,
        "ConnectionPool",
        return_value=_FakePool(
            [
                _FakeStreamResp(302, [(b"Location", b"https://example.com/hop1")]),
                _FakeStreamResp(302, [(b"Location", b"https://example.com/hop2")]),
            ],
            [],
        ),
    ):
        with pytest.raises(fetcher.FetchError) as exc_info:
            fetcher.fetch(pol, "https://example.com/start")
        assert exc_info.value.code == "too_many_redirects"

    # HTTP >= 400
    with patch.object(
        fetcher.httpcore,
        "ConnectionPool",
        return_value=_FakePool([_FakeStreamResp(404, [])], []),
    ):
        with pytest.raises(fetcher.FetchError) as exc_info:
            fetcher.fetch(pol, "https://example.com/missing")
        assert exc_info.value.code == "http_error"

    # Unsupported content type
    with patch.object(
        fetcher.httpcore,
        "ConnectionPool",
        return_value=_FakePool([_FakeStreamResp(200, [(b"Content-Type", b"application/octet-stream")])], []),
    ):
        with pytest.raises(fetcher.FetchError) as exc_info:
            fetcher.fetch(pol, "https://example.com/bin")
        assert exc_info.value.code == "unsupported_type"

    # Content-Length over max_bytes (normal, 11-digit, and >4300-digit headers all fail fast)
    for bad_cl in (b"100", b"99999999999", b"1" * 4301):
        with patch.object(
            fetcher.httpcore,
            "ConnectionPool",
            return_value=_FakePool(
                [_FakeStreamResp(200, [(b"Content-Type", b"text/plain"), (b"Content-Length", bad_cl)], b"hi")],
                [],
            ),
        ):
            with pytest.raises(fetcher.FetchError) as exc_info:
                fetcher.fetch(pol, "https://example.com/big-hdr")
            assert exc_info.value.code == "too_large"

    # Streamed body over max_bytes
    with patch.object(
        fetcher.httpcore,
        "ConnectionPool",
        return_value=_FakePool([_FakeStreamResp(200, [(b"Content-Type", b"text/plain")], b"0123456789ABCDEF")], []),
    ):
        with pytest.raises(fetcher.FetchError) as exc_info:
            fetcher.fetch(pol, "https://example.com/big-body")
        assert exc_info.value.code == "too_large"

    # Redirect to blocked URL (disallowed scheme) rejected by check_url on hop 2
    with patch.object(
        fetcher.httpcore,
        "ConnectionPool",
        return_value=_FakePool([_FakeStreamResp(302, [(b"Location", b"ftp://example.com/secret")])], []),
    ):
        with pytest.raises(policy.PolicyError):
            fetcher.fetch(pol, "https://example.com/start")

    # PolicyError wrapped in httpcore.ConnectError.__cause__ is unwrapped
    class _RaisingPool(_FakePool):
        @contextlib.contextmanager
        def stream(self, _method: str, _url: str, headers: list[tuple[bytes, bytes]], **_kwargs):
            pe = policy.PolicyError("blocked host", "ip_blocked")
            err = fetcher.httpcore.ConnectError("connect failed")
            err.__cause__ = pe
            raise err
            yield  # pragma: no cover

    with patch.object(fetcher.httpcore, "ConnectionPool", return_value=_RaisingPool([], [])):
        with pytest.raises(policy.PolicyError, match="blocked host"):
            fetcher.fetch(pol, "https://example.com/start")
