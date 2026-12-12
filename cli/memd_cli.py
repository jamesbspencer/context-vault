#!/usr/bin/env python3
"""Host CLI for memd: diagnostics (doctor), search, inspection, history, and restore.

Standard library only. Talks directly to memd's loopback HTTP API without using
http_proxy, disables redirects and non-HTTP URL handlers, and reads the bearer
token from MEMD_TOKEN_FILE without echoing it.

Environment (all optional):
    MEMD_RPC_URL     default http://127.0.0.1:7811/api/rpc
    MEMD_TOKEN_FILE  default /opt/memd/secrets/api_token
"""

from __future__ import annotations

import argparse
import json
import math
import os
import stat
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

DEFAULT_RPC_URL = "http://127.0.0.1:7811/api/rpc"
DEFAULT_TOKEN_FILE = "/opt/memd/secrets/api_token"
DEFAULT_TIMEOUT = 10.0
MAX_TOKEN_BYTES = 4096
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.URLError(f"unexpected HTTP {code} redirect (redirects are disabled)")


def _build_opener() -> urllib.request.OpenerDirector:
    """HTTP(S)-only opener: no proxy inheritance, no file:// handler, no redirects."""
    opener = urllib.request.OpenerDirector()
    for handler in (
        urllib.request.ProxyHandler({}),
        urllib.request.HTTPHandler(),
        urllib.request.HTTPSHandler(),
        _NoRedirectHandler(),
        urllib.request.HTTPErrorProcessor(),
        urllib.request.HTTPDefaultErrorHandler(),
    ):
        opener.add_handler(handler)
    return opener


_OPENER = _build_opener()


class CLIError(RuntimeError):
    """User-facing CLI error (prints cleanly without a traceback)."""


def validate_url(raw: str) -> str:
    """Require an http(s) loopback URL with no embedded credentials."""
    parts = urllib.parse.urlsplit(raw)
    host = (parts.hostname or "").rstrip(".").lower()
    if parts.scheme not in ("http", "https") or not parts.netloc or not host:
        raise CLIError(f"invalid URL (expected http:// or https://): {raw!r}")
    if parts.username or parts.password:
        raise CLIError("URLs with embedded credentials are not allowed")
    if host not in _LOOPBACK_HOSTS:
        raise CLIError(f"refusing non-loopback host {host!r} (memd is loopback-only)")
    return raw


def rpc_url() -> str:
    return validate_url(os.environ.get("MEMD_RPC_URL") or DEFAULT_RPC_URL)


def token_file() -> Path:
    return Path(os.environ.get("MEMD_TOKEN_FILE") or DEFAULT_TOKEN_FILE)


def healthz_url(url: str | None = None) -> str:
    raw = validate_url(url) if url is not None else rpc_url()
    parts = urllib.parse.urlsplit(raw)
    path = parts.path.rstrip("/")
    health_path = path[: -len("/api/rpc")] + "/healthz" if path.endswith("/api/rpc") else "/healthz"
    return urllib.parse.urlunsplit((parts.scheme, parts.netloc, health_path, "", ""))


def read_token(path: Path | None = None) -> str:
    p = path or token_file()
    try:
        st = p.stat()
    except OSError as exc:
        raise CLIError(f"cannot read token file {p}: {exc}") from None
    if not stat.S_ISREG(st.st_mode):
        raise CLIError(f"token path is not a regular file: {p}")
    try:
        with p.open("rb") as fh:
            raw = fh.read(MAX_TOKEN_BYTES + 1)
    except OSError as exc:
        raise CLIError(f"cannot read token file {p}: {exc}") from None
    if len(raw) > MAX_TOKEN_BYTES:
        raise CLIError(f"token file {p} exceeds {MAX_TOKEN_BYTES} bytes")
    try:
        token = raw.decode("utf-8").strip()
    except UnicodeDecodeError:
        raise CLIError(f"token file {p} is not valid UTF-8") from None
    if not token:
        raise CLIError(f"token file {p} is empty")
    if any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in token):
        raise CLIError(f"token file {p} contains invalid whitespace or control characters")
    return token


def http_get_json(url: str, timeout: float = DEFAULT_TIMEOUT) -> dict[str, Any]:
    target = validate_url(url)
    try:
        req = urllib.request.Request(target, method="GET")
        with _OPENER.open(req, timeout=timeout) as resp:
            body = json.load(resp)
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace").strip()
        raise CLIError(f"HTTP {exc.code} from {target}: {detail or exc.reason}") from None
    except (urllib.error.URLError, OSError, ValueError, json.JSONDecodeError) as exc:
        raise CLIError(f"request to {target} failed: {exc}") from None
    if not isinstance(body, dict):
        raise CLIError(f"unexpected non-object JSON response from {target}")
    return body


def rpc_call(
    op: str,
    args: dict[str, Any] | None = None,
    *,
    url: str | None = None,
    token: str | None = None,
    timeout: float = DEFAULT_TIMEOUT,
) -> Any:
    target = validate_url(url) if url is not None else rpc_url()
    tok = read_token() if token is None else token
    try:
        req = urllib.request.Request(
            target,
            data=json.dumps({"op": op, "args": args or {}}).encode("utf-8"),
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {tok}"},
            method="POST",
        )
        with _OPENER.open(req, timeout=timeout) as resp:
            body = json.load(resp)
    except urllib.error.HTTPError as exc:
        try:
            detail = json.load(exc).get("error")
        except Exception:
            detail = None
        raise CLIError(f"HTTP {exc.code}: {detail or exc.reason}") from None
    except (urllib.error.URLError, OSError, ValueError, json.JSONDecodeError) as exc:
        raise CLIError(f"RPC call {op!r} failed: {exc}") from None
    if not isinstance(body, dict):
        raise CLIError("unexpected non-object JSON response from server")
    if "error" in body:
        raise CLIError(str(body["error"]))
    return body.get("result")


def _print_json(data: Any) -> None:
    print(json.dumps(data, indent=2))


def cmd_doctor(args: argparse.Namespace) -> int:
    ok = True
    tok_path = token_file()
    token: str | None = None

    try:
        lst = tok_path.lstat()
    except FileNotFoundError:
        print(f"[FAIL] token file missing: {tok_path}")
        ok = False
    except OSError as exc:
        print(f"[FAIL] cannot stat token file {tok_path}: {exc}")
        ok = False
    else:
        if stat.S_ISLNK(lst.st_mode):
            print(f"[WARN] token path {tok_path} is a symlink")
        try:
            st = tok_path.stat()
        except FileNotFoundError:
            print(f"[FAIL] token symlink target missing: {tok_path}")
            ok = False
        except OSError as exc:
            print(f"[FAIL] cannot stat token file {tok_path}: {exc}")
            ok = False
        else:
            if not stat.S_ISREG(st.st_mode):
                print(f"[FAIL] token path is not a regular file: {tok_path}")
                ok = False
            else:
                mode = stat.S_IMODE(st.st_mode)
                if mode & 0o077:
                    print(f"[WARN] token file {tok_path} permissions are {oct(mode)} (recommend 0o400)")
                else:
                    print(f"[ OK ] token file {tok_path} permissions ({oct(mode)})")
                try:
                    token = read_token(tok_path)
                    print(f"[ OK ] token readable (length {len(token)})")
                except CLIError as exc:
                    print(f"[FAIL] {exc}")
                    ok = False

    try:
        h_url = healthz_url()
        health = http_get_json(h_url, timeout=args.timeout)
        if health.get("status") == "ok":
            print(f"[ OK ] healthz ({h_url}): ok (version {health.get('version', '?')})")
        else:
            print(f"[FAIL] healthz ({h_url}): {health}")
            ok = False
    except CLIError as exc:
        print(f"[FAIL] healthz: {exc}")
        ok = False

    if token is not None:
        try:
            st_data = rpc_call("stats", token=token, timeout=args.timeout)
            print(
                f"[ OK ] RPC auth & stats: {st_data.get('memories', 0)} active, "
                f"{st_data.get('archived', 0)} archived, {st_data.get('documents', 0)} docs, "
                f"{st_data.get('inbox_pending', 0)} inbox pending"
            )
            unreadable = st_data.get("inbox_unreadable", 0)
            if unreadable:
                print(
                    f"[WARN] {unreadable} unreadable inbox transcript(s) parked "
                    "(use memd_review_inbox with retry_unreadable=true or dismiss_unreadable=true)"
                )
        except CLIError as exc:
            print(f"[FAIL] RPC stats: {exc}")
            ok = False

    return 0 if ok else 1


def cmd_stats(args: argparse.Namespace) -> int:
    res = rpc_call("stats", timeout=args.timeout)
    if args.json:
        _print_json(res)
        return 0
    for key, value in res.items():
        print(f"{key}: {value}")
    return 0


def cmd_list(args: argparse.Namespace) -> int:
    payload: dict[str, Any] = {"status": args.status}
    if args.scope:
        payload["scope"] = args.scope
    if args.type:
        payload["type"] = args.type
    if args.exact_scope:
        payload["exact_scope"] = True
    rows = rpc_call("list", payload, timeout=args.timeout)
    if args.json:
        _print_json(rows)
        return 0
    if not rows:
        print("(no memories)")
        return 0
    for r in rows:
        print(f"{r['scope']}\t{r['type']}\t{r['name']}\t{r['description']}")
    return 0


def cmd_search(args: argparse.Namespace) -> int:
    payload: dict[str, Any] = {"query": args.query, "k": args.k}
    if args.scope:
        payload["scope"] = args.scope
    if args.type:
        payload["type"] = args.type
    hits = rpc_call("search", payload, timeout=args.timeout)
    if args.json:
        _print_json(hits)
        return 0
    if not hits:
        print("(no results)")
        return 0
    for h in hits:
        if h.get("kind") == "memory":
            print(f"[memory {h['similarity']:.3f}] {h['scope']} / {h['name']} ({h['type']}): {h['description']}")
        else:
            print(f"[doc    {h['similarity']:.3f}] {h.get('title', '')} ({h.get('url', '')}) chunk {h.get('chunk')}")
    return 0


def cmd_get(args: argparse.Namespace) -> int:
    payload: dict[str, Any] = {"name": args.name}
    if args.scope:
        payload["scope"] = args.scope
    mem = rpc_call("get", payload, timeout=args.timeout)
    if args.json:
        _print_json(mem)
        return 0
    print(f"# {mem['name']} ({mem['scope']}, {mem['type']}, {mem['status']})")
    print(f"Description: {mem['description']}")
    if mem.get("links_to"):
        print(f"Links to: {', '.join(mem['links_to'])}")
    if mem.get("linked_from"):
        print(f"Linked from: {', '.join(mem['linked_from'])}")
    print()
    print(mem["body"])
    return 0


def cmd_history(args: argparse.Namespace) -> int:
    payload: dict[str, Any] = {"name": args.name}
    if args.scope:
        payload["scope"] = args.scope
    hist = rpc_call("history", payload, timeout=args.timeout)
    if args.json:
        _print_json(hist)
        return 0
    cur = hist["current"]
    print(f"Current: {cur['name']} ({cur['scope']}, {cur['status']}, updated {cur.get('updated_at', '?')})")
    versions = hist.get("versions") or []
    if not versions:
        print("(no prior versions)")
        return 0
    for v in versions:
        print(f"  v{v['version']}  {v['changed_at']}  {v['reason']}")
    return 0


def cmd_restore(args: argparse.Namespace) -> int:
    payload: dict[str, Any] = {"name": args.name, "version": args.version}
    if args.scope:
        payload["scope"] = args.scope
    res = rpc_call("restore", payload, timeout=args.timeout)
    if args.json:
        _print_json(res)
        return 0
    mem = res.get("memory") or res
    print(f"Restored {mem['name']} ({mem['scope']}) to version {args.version} (status={mem['status']}).")
    return 0


def cmd_rpc(args: argparse.Namespace) -> int:
    try:
        rpc_args = json.loads(args.args_json)
    except json.JSONDecodeError as exc:
        raise CLIError(f"invalid JSON args: {exc}") from None
    if not isinstance(rpc_args, dict):
        raise CLIError("RPC args must be a JSON object")
    res = rpc_call(args.op, rpc_args, timeout=args.timeout)
    _print_json(res)
    return 0


def _positive_timeout(value: str) -> float:
    try:
        v = float(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"invalid float value: {value!r}") from exc
    if not math.isfinite(v) or v <= 0:
        raise argparse.ArgumentTypeError("timeout must be a finite number > 0")
    return v


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="memd", description="Host CLI for the local memd memory service.")
    p.add_argument(
        "--timeout", type=_positive_timeout, default=DEFAULT_TIMEOUT, help="HTTP timeout in seconds (default: 10)"
    )
    sub = p.add_subparsers(dest="command", required=True)

    sp = sub.add_parser("doctor", help="Check token permissions, /healthz, and authenticated RPC stats")
    sp.set_defaults(func=cmd_doctor)

    sp = sub.add_parser("stats", help="Show active memories, archived count, documents, and inbox counts")
    sp.add_argument("--json", action="store_true", help="Output raw JSON")
    sp.set_defaults(func=cmd_stats)

    sp = sub.add_parser("list", help="List memories")
    sp.add_argument("--scope", help="Filter by scope ('global' or 'project:<key>')")
    sp.add_argument("--type", choices=("user", "feedback", "project", "reference"), help="Filter by memory type")
    sp.add_argument("--status", default="active", choices=("active", "archived", "pending_review"))
    sp.add_argument("--exact-scope", action="store_true", help="Match only the given scope (do not include global)")
    sp.add_argument("--json", action="store_true", help="Output raw JSON")
    sp.set_defaults(func=cmd_list)

    sp = sub.add_parser("search", help="Hybrid search over memories and ingested documents")
    sp.add_argument("query", help="Search query")
    sp.add_argument("--scope", help="Scope ('global' or 'project:<key>')")
    sp.add_argument("--type", choices=("user", "feedback", "project", "reference"), help="Filter memories by type")
    sp.add_argument("-k", type=int, default=5, help="Maximum results (1..25, default: 5)")
    sp.add_argument("--json", action="store_true", help="Output raw JSON")
    sp.set_defaults(func=cmd_search)

    sp = sub.add_parser("get", help="Print a memory's full body and links")
    sp.add_argument("name", help="Memory name (slug)")
    sp.add_argument("--scope", help="Scope (required if name exists in multiple scopes)")
    sp.add_argument("--json", action="store_true", help="Output raw JSON")
    sp.set_defaults(func=cmd_get)

    sp = sub.add_parser("history", help="Show version history for a memory")
    sp.add_argument("name", help="Memory name (slug)")
    sp.add_argument("--scope", help="Scope")
    sp.add_argument("--json", action="store_true", help="Output raw JSON")
    sp.set_defaults(func=cmd_history)

    sp = sub.add_parser("restore", help="Restore a memory to a previous history version")
    sp.add_argument("name", help="Memory name (slug)")
    sp.add_argument("version", type=int, help="History version ID (from `memd history`)")
    sp.add_argument("--scope", help="Scope")
    sp.add_argument("--json", action="store_true", help="Output raw JSON")
    sp.set_defaults(func=cmd_restore)

    sp = sub.add_parser("rpc", help="Call any /api/rpc op directly with JSON args")
    sp.add_argument("op", help="RPC op name (e.g., stats, doc_list, inbox_review)")
    sp.add_argument("args_json", nargs="?", default="{}", help="JSON object of arguments (default: '{}')")
    sp.set_defaults(func=cmd_rpc)

    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except CLIError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except BrokenPipeError:
        devnull = os.open(os.devnull, os.O_WRONLY)
        try:
            os.dup2(devnull, sys.stdout.fileno())
        except (OSError, ValueError):
            pass
        finally:
            os.close(devnull)
        return 141
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
