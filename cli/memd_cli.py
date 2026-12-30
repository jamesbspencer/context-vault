#!/usr/bin/env python3
"""Host CLI for memd: diagnostics (doctor), search, inspection, history, restore, and export.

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
import re
import stat
import sys
import tempfile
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
    """Require an http(s) loopback URL with no embedded credentials or control chars."""
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in raw):
        raise CLIError("URL must not contain control characters")
    parts = urllib.parse.urlsplit(raw)
    host = (parts.hostname or "").rstrip(".").lower()
    if parts.scheme not in ("http", "https") or not parts.netloc or not host:
        raise CLIError(f"invalid URL (expected http:// or https://): {raw!r}")
    if parts.username or parts.password:
        raise CLIError("URLs with embedded credentials are not allowed")
    try:
        port = parts.port
    except ValueError:
        raise CLIError("URL has an invalid port") from None
    if port is not None and not (1 <= port <= 65535):
        raise CLIError("URL port must be between 1 and 65535")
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
    if args.tags:
        payload["tags"] = args.tags
        payload["tag_mode"] = args.tag_mode
    if args.since:
        payload["since"] = args.since
    if args.until:
        payload["until"] = args.until
    if args.include_expired:
        payload["include_expired"] = True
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
    if args.tags:
        payload["tags"] = args.tags
        payload["tag_mode"] = args.tag_mode
    if args.since:
        payload["since"] = args.since
    if args.until:
        payload["until"] = args.until
    if args.include_expired:
        payload["include_expired"] = True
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
    if mem.get("tags"):
        print(f"Tags: {', '.join(mem['tags'])}")
    if mem.get("expires_at"):
        print(f"Expires at: {mem['expires_at']}")
    if mem.get("supersedes"):
        print(f"Supersedes: {mem['supersedes']}")
    if mem.get("superseded_by"):
        print(f"Superseded by: {', '.join(mem['superseded_by'])}")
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
    if res.get("warning"):
        print(f"Warning: {res['warning']}")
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


_WINDOWS_RESERVED = frozenset(
    {"con", "prn", "aux", "nul"} | {f"com{i}" for i in range(1, 10)} | {f"lpt{i}" for i in range(1, 10)}
)
_WINDOWS_ILLEGAL = frozenset(':*?"<>|')
_YAML_UNSAFE_RE = re.compile(r"[\x7f-\x9f\u2028\u2029]")


def _safe_segment(value: Any, label: str) -> str:
    if (
        not isinstance(value, str)
        or not value
        or value in (".", "..")
        or value.startswith(".")
        or value.endswith((".", " "))
        or "/" in value
        or "\\" in value
        or "\x00" in value
        or any(ch in _WINDOWS_ILLEGAL or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value)
        or value.split(".", 1)[0].lower() in _WINDOWS_RESERVED
    ):
        raise CLIError(f"unsafe {label} for filesystem export: {value!r}")
    return value


def _export_relpath(scope: Any, name: Any) -> Path:
    safe_name = _safe_segment(name, "memory name")
    if scope == "global":
        return Path("global") / f"{safe_name}.md"
    if isinstance(scope, str) and scope.startswith("project:"):
        key = _safe_segment(scope.removeprefix("project:"), "project key")
        return Path("projects") / key / f"{safe_name}.md"
    raise CLIError(f"unsupported scope for export: {scope!r}")


def _yaml_scalar(value: Any) -> str:
    raw = json.dumps(str(value), ensure_ascii=False)
    return _YAML_UNSAFE_RE.sub(lambda m: f"\\u{ord(m.group(0)):04x}", raw)


def render_markdown(mem: dict[str, Any]) -> str:
    """Render a memory dict as Markdown with YAML 1.2 frontmatter (stdlib-only)."""
    lines = ["---"]
    for key in (
        "name", "scope", "type", "status", "description", "source",
        "created_at", "updated_at", "expires_at", "supersedes",
    ):
        val = mem.get(key)
        if val is not None:
            lines.append(f"{key}: {_yaml_scalar(val)}")
    for list_key in ("tags", "links_to", "linked_from", "superseded_by"):
        items = mem.get(list_key) or []
        if items:
            lines.append(f"{list_key}:")
            for item in sorted(items):
                lines.append(f"  - {_yaml_scalar(item)}")
    lines.append("---")
    body = str(mem.get("body") or "").rstrip()
    if body:
        lines.append("")
        lines.append(body)
    return "\n".join(lines) + "\n"


def _atomic_write_text(target: Path, content: str) -> None:
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="\n",
            dir=target.parent,
            prefix=f".{target.name}.",
            suffix=".tmp",
            delete=False,
        ) as fh:
            tmp_path = Path(fh.name)
            fh.write(content)
        os.replace(tmp_path, target)
        tmp_path = None
    except OSError as exc:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
        raise CLIError(f"failed to write {target}: {exc}") from None


def _get_for_export(name: str, scope: str, *, token: str, timeout: float) -> dict[str, Any]:
    """Fetch a memory without inflating access_count (falls back on older servers)."""
    try:
        mem = rpc_call("get", {"name": name, "scope": scope, "count_access": False}, token=token, timeout=timeout)
    except CLIError as exc:
        if "unknown arguments" in str(exc):
            mem = rpc_call("get", {"name": name, "scope": scope}, token=token, timeout=timeout)
        else:
            raise
    if not isinstance(mem, dict) or "name" not in mem or "scope" not in mem:
        raise CLIError(f"unexpected get response for {scope}/{name}")
    return mem


def _resolve_export_root(out_dir: str) -> Path:
    try:
        raw_out = Path(out_dir).expanduser()
        if raw_out.is_symlink() and not raw_out.exists():
            raise CLIError(f"export target is a dangling symlink: {raw_out}")
        out_root = raw_out.resolve()
        if out_root.exists() and not out_root.is_dir():
            raise CLIError(f"export target exists and is not a directory: {out_root}")
    except (OSError, RuntimeError) as exc:
        raise CLIError(f"cannot access export target {out_dir!r}: {exc}") from None
    return out_root


def _collect_export_items(args: argparse.Namespace, *, token: str) -> tuple[tuple[str, ...], list[dict[str, Any]]]:
    statuses = ("active", "archived", "pending_review") if args.status == "all" else (args.status,)
    items: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for st in statuses:
        payload: dict[str, Any] = {"status": st}
        if args.scope:
            payload["scope"] = args.scope
        if args.exact_scope:
            payload["exact_scope"] = True
        if st == "active":
            payload["include_expired"] = True
        try:
            rows = rpc_call("list", payload, token=token, timeout=args.timeout) or []
        except CLIError as exc:
            if st == "active" and "unknown arguments" in str(exc):
                payload.pop("include_expired", None)
                rows = rpc_call("list", payload, token=token, timeout=args.timeout) or []
            else:
                raise
        for r in rows:
            if not isinstance(r, dict) or "scope" not in r or "name" not in r:
                raise CLIError("unexpected list entry from server")
            key = (r["scope"], r["name"])
            if key not in seen:
                seen.add(key)
                items.append(r)
    return statuses, items


def _stage_export_files(
    items: list[dict[str, Any]],
    *,
    statuses: tuple[str, ...],
    status_arg: str,
    token: str,
    timeout: float,
) -> list[tuple[Path, str]]:
    staged: list[tuple[Path, str]] = []
    seen_folded: dict[str, str] = {}
    for r in items:
        mem = _get_for_export(r["name"], r["scope"], token=token, timeout=timeout)
        if status_arg != "all" and mem.get("status") not in statuses:
            continue
        rel = _export_relpath(mem["scope"], mem["name"])
        rel_posix = rel.as_posix()
        folded = rel_posix.casefold()
        if folded in seen_folded:
            raise CLIError(f"case-insensitive export path collision: {seen_folded[folded]!r} vs {rel_posix!r}")
        seen_folded[folded] = rel_posix
        staged.append((rel, render_markdown(mem)))
    return staged


def _write_staged_export(out_root: Path, staged: list[tuple[Path, str]]) -> list[str]:
    try:
        out_root.mkdir(parents=True, exist_ok=True, mode=0o700)
    except OSError as exc:
        raise CLIError(f"cannot create export directory {out_root}: {exc}") from None

    written: list[str] = []
    for rel, content in staged:
        cur = out_root
        for part in rel.parts:
            cur = cur / part
            try:
                if cur.is_symlink():
                    raise CLIError(f"refusing to write through symlink: {cur}")
            except OSError as exc:
                raise CLIError(f"cannot inspect export path {cur}: {exc}") from None
        target = (out_root / rel).resolve()
        if not target.is_relative_to(out_root):
            raise CLIError(f"export path escapes target directory: {rel}")
        if target.exists() and target.is_dir():
            raise CLIError(f"export file path is an existing directory: {target}")
        try:
            target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        except OSError as exc:
            raise CLIError(f"cannot create directory {target.parent}: {exc}") from None
        _atomic_write_text(target, content)
        written.append(rel.as_posix())
    return written


def cmd_export(args: argparse.Namespace) -> int:
    out_root = _resolve_export_root(args.out_dir)
    token = read_token()
    statuses, items = _collect_export_items(args, token=token)
    # Fetch and validate all memories before mutating the export directory.
    staged = _stage_export_files(
        items,
        statuses=statuses,
        status_arg=args.status,
        token=token,
        timeout=args.timeout,
    )
    written = _write_staged_export(out_root, staged)

    if args.json:
        _print_json({"out_dir": str(out_root), "count": len(written), "files": written})
        return 0
    print(f"Exported {len(written)} memories to {out_root}")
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
    sp.add_argument("--tag", action="append", dest="tags", help="Filter by tag (repeatable)")
    sp.add_argument("--tag-mode", choices=("any", "all"), default="any", help="Match any (OR) or all (AND) --tag values")
    sp.add_argument("--since", help="Only memories updated at or after this ISO-8601 timestamp with timezone")
    sp.add_argument("--until", help="Only memories updated at or before this ISO-8601 timestamp with timezone")
    sp.add_argument("--include-expired", action="store_true", help="Include active memories past expires_at")
    sp.add_argument("--json", action="store_true", help="Output raw JSON")
    sp.set_defaults(func=cmd_list)

    sp = sub.add_parser("search", help="Hybrid search over memories and ingested documents")
    sp.add_argument("query", help="Search query")
    sp.add_argument("--scope", help="Scope ('global' or 'project:<key>')")
    sp.add_argument("--type", choices=("user", "feedback", "project", "reference"), help="Filter memories by type")
    sp.add_argument("--tag", action="append", dest="tags", help="Filter by tag (repeatable)")
    sp.add_argument("--tag-mode", choices=("any", "all"), default="any", help="Match any (OR) or all (AND) --tag values")
    sp.add_argument("--since", help="Only memories updated at or after this ISO-8601 timestamp with timezone")
    sp.add_argument("--until", help="Only memories updated at or before this ISO-8601 timestamp with timezone")
    sp.add_argument("--include-expired", action="store_true", help="Include active memories past expires_at")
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

    sp = sub.add_parser("export", help="Export memories to Markdown files with YAML frontmatter")
    sp.add_argument("out_dir", help="Target directory for exported Markdown vault")
    sp.add_argument("--scope", help="Filter by scope ('global' or 'project:<key>')")
    sp.add_argument(
        "--status",
        default="active",
        choices=("active", "archived", "pending_review", "all"),
        help="Memory status to export (default: active)",
    )
    sp.add_argument("--exact-scope", action="store_true", help="Match only the given scope (do not include global)")
    sp.add_argument("--json", action="store_true", help="Output JSON manifest of exported files")
    sp.set_defaults(func=cmd_export)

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
