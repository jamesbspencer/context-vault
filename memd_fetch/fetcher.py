"""Policy-enforcing HTTP fetch: connects only to checked IPs, re-checks every redirect hop."""

from __future__ import annotations

import ssl
import time
import zlib
from dataclasses import dataclass
from urllib.parse import urldefrag, urljoin

import httpcore

from . import __version__
from .policy import Policy, PolicyError, Resolver, check_url, resolve_checked_all, system_resolver

USER_AGENT = f"memd-fetch/{__version__}"
ALLOWED_TYPES = ("text/html", "application/xhtml+xml", "application/pdf", "text/plain", "text/markdown", "text/x-markdown")


class FetchError(Exception):
    def __init__(self, message: str, code: str = "fetch_failed"):
        super().__init__(message)
        self.code = code


@dataclass
class Response:
    final_url: str
    status: int
    content_type: str
    charset: str | None
    body: bytes
    etag: str | None
    last_modified: str | None


class GuardedBackend(httpcore.SyncBackend):
    """Resolve and policy-check the host, then connect to that exact IP (no DNS rebinding window)."""

    def __init__(self, policy: Policy, resolver: Resolver):
        super().__init__()
        self.policy = policy
        self.resolver = resolver

    def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        ips = resolve_checked_all(self.policy, host, port, self.resolver)
        deadline = (time.monotonic() + timeout) if timeout is not None else None
        last_exc: Exception | None = None
        for idx, ip in enumerate(ips):
            attempt_timeout = None
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                remaining_ips = len(ips) - idx
                attempt_timeout = remaining / remaining_ips
            try:
                return super().connect_tcp(
                    ip, port, timeout=attempt_timeout, local_address=local_address, socket_options=socket_options
                )
            except (httpcore.ConnectError, httpcore.ConnectTimeout, OSError) as exc:
                last_exc = exc
        if last_exc is not None:
            raise last_exc
        if deadline is not None:
            raise httpcore.ConnectTimeout(f"timed out connecting to {host}:{port}")
        raise PolicyError(f"{host} has no addresses", "dns_error")


def _header(headers: list[tuple[bytes, bytes]], name: str) -> str | None:
    lname = name.lower().encode()
    for k, v in headers:
        if k.lower() == lname:
            return v.decode("latin-1").strip()
    return None


def _parse_content_type(value: str | None) -> tuple[str, str | None]:
    if not value:
        return "application/octet-stream", None
    parts = [p.strip() for p in value.split(";")]
    charset = None
    for p in parts[1:]:
        if p.lower().startswith("charset="):
            charset = p.split("=", 1)[1].strip("\"'") or None
    return parts[0].lower(), charset


def _decode_body(body: bytes, encoding: str | None, limit: int) -> bytes:
    if not encoding or encoding.lower() == "identity":
        return body
    enc = encoding.lower()
    if enc not in ("gzip", "x-gzip", "deflate"):
        raise FetchError(f"unsupported content-encoding {encoding}", "unsupported_encoding")
    # "deflate" should be zlib-wrapped (RFC 9110), but many servers send raw deflate: try both.
    if "gzip" in enc:
        wbits_options = (16 + zlib.MAX_WBITS,)
    else:
        wbits_options = (zlib.MAX_WBITS, -zlib.MAX_WBITS)
    last: zlib.error | None = None
    for wbits in wbits_options:
        d = zlib.decompressobj(wbits)
        try:
            out = d.decompress(body, limit + 1)
        except zlib.error as exc:
            last = exc
            continue
        if len(out) > limit or d.unconsumed_tail:
            raise FetchError(f"decompressed body exceeds {limit:,} bytes", "too_large")
        if not d.eof:
            # A truncated stream decompresses without error: don't store a partial page.
            last = zlib.error("compressed stream ends early")
            continue
        return out
    raise FetchError(f"could not decode the {encoding} body: {last}", "bad_encoding")


def _fetch_hop(
    pool: httpcore.ConnectionPool,
    policy: Policy,
    url: str,
    *,
    etag: str | None,
    last_modified: str | None,
    deadline: float,
) -> Response | str | None:
    """Execute one guarded GET hop; returns Response, next redirect URL (str), or None (304)."""
    check_url(policy, url)
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise FetchError("timed out", "timeout")
    headers = [
        (b"User-Agent", USER_AGENT.encode()),
        (b"Accept", b"text/html,application/xhtml+xml,application/pdf,text/plain,text/markdown;q=0.9,*/*;q=0.1"),
        (b"Accept-Encoding", b"gzip, deflate"),
    ]
    if etag:
        headers.append((b"If-None-Match", etag.encode("latin-1", "ignore")))
    if last_modified:
        headers.append((b"If-Modified-Since", last_modified.encode("latin-1", "ignore")))
    timeouts = {
        "connect": min(policy.connect_timeout, remaining),
        "read": min(15.0, remaining),
        "write": min(10.0, remaining),
        "pool": min(10.0, remaining),
    }
    try:
        with pool.stream("GET", url, headers=headers, extensions={"timeout": timeouts}) as resp:
            status = resp.status
            rheaders = resp.headers
            if status in (301, 302, 303, 307, 308):
                location = _header(rheaders, "location")
                if not location:
                    raise FetchError(f"HTTP {status} without Location", "bad_redirect")
                next_url, _ = urldefrag(urljoin(url, location))
                return next_url
            if status == 304:
                return None
            if status >= 400:
                raise FetchError(f"HTTP {status}", "http_error")
            ctype, charset = _parse_content_type(_header(rheaders, "content-type"))
            if ctype not in ALLOWED_TYPES:
                raise FetchError(f"content type {ctype} is not supported", "unsupported_type")
            declared = _header(rheaders, "content-length")
            if declared and declared.isascii() and declared.isdigit():
                digits = declared.lstrip("0") or "0"
                if len(digits) > 10 or int(digits) > policy.max_bytes:
                    detail = f"over {10**10 - 1:,}" if len(digits) > 10 else f"{int(digits):,}"
                    raise FetchError(f"body is {detail} bytes (limit {policy.max_bytes:,})", "too_large")
            buf = bytearray()
            for part in resp.iter_stream():
                buf += part
                if len(buf) > policy.max_bytes:
                    raise FetchError(f"body exceeds {policy.max_bytes:,} bytes", "too_large")
                if time.monotonic() > deadline:
                    raise FetchError("timed out while downloading", "timeout")
            body = _decode_body(bytes(buf), _header(rheaders, "content-encoding"), policy.max_bytes)
            return Response(
                final_url=url,
                status=status,
                content_type=ctype,
                charset=charset,
                body=body,
                etag=_header(rheaders, "etag"),
                last_modified=_header(rheaders, "last-modified"),
            )
    except PolicyError:
        raise
    except httpcore.TimeoutException as exc:
        raise FetchError(f"timed out: {exc}", "timeout") from exc
    except httpcore.ConnectError as exc:
        # GuardedBackend raises PolicyError, which httpcore may wrap; surface the policy reason.
        cause = exc.__cause__ or exc.__context__
        if isinstance(cause, PolicyError):
            raise cause from None
        raise FetchError(f"connection failed: {exc}", "connect_error") from exc
    except httpcore.NetworkError as exc:
        raise FetchError(f"network error: {exc}", "network_error") from exc
    except httpcore.ProtocolError as exc:
        raise FetchError(f"protocol error: {exc}", "protocol_error") from exc
    except OSError as exc:
        raise FetchError(f"connection failed: {exc}", "connect_error") from exc


def fetch(
    policy: Policy,
    url: str,
    etag: str | None = None,
    last_modified: str | None = None,
    resolver: Resolver = system_resolver,
) -> Response | None:
    """GET `url` under `policy`. Returns None for 304 Not Modified."""
    deadline = time.monotonic() + policy.total_timeout
    url, _ = urldefrag(url)
    ctx = ssl.create_default_context()
    with httpcore.ConnectionPool(network_backend=GuardedBackend(policy, resolver), ssl_context=ctx, retries=0) as pool:
        for _hop in range(policy.max_redirects + 1):
            result = _fetch_hop(
                pool,
                policy,
                url,
                etag=etag,
                last_modified=last_modified,
                deadline=deadline,
            )
            if not isinstance(result, str):
                return result
            if result != url:
                etag = None
                last_modified = None
            url = result
        raise FetchError(f"more than {policy.max_redirects} redirects", "too_many_redirects")
