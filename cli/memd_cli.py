#!/usr/bin/env python3
"""Host CLI for memd: diagnostics (doctor), search, inspection, history, restore, export, and import.

Standard library only. Talks directly to memd's loopback HTTP API without using
http_proxy, disables redirects and non-HTTP URL handlers, and reads the bearer
token from MEMD_TOKEN_FILE without echoing it.

Environment (all optional):
    MEMD_RPC_URL     default http://127.0.0.1:7811/api/rpc
    MEMD_TOKEN_FILE  default /opt/memd/secrets/api_token
"""

from __future__ import annotations

import argparse
import errno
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
from datetime import datetime, timezone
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
    if isinstance(scope, str) and scope.startswith("user:"):
        slug = _safe_segment(scope.removeprefix("user:"), "user slug")
        return Path("users") / slug / f"{safe_name}.md"
    if isinstance(scope, str) and scope.startswith("team:"):
        slug = _safe_segment(scope.removeprefix("team:"), "team slug")
        return Path("teams") / slug / f"{safe_name}.md"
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


def _expect_dict(data: Any, op: str) -> dict[str, Any]:
    if not isinstance(data, dict):
        raise CLIError(f"unexpected {op} response from server")
    return data


def _expect_list(data: Any, op: str) -> list[dict[str, Any]]:
    if data is None:
        return []
    if not isinstance(data, list) or not all(isinstance(r, dict) for r in data):
        raise CLIError(f"unexpected {op} response from server")
    return data


def cmd_whoami(args: argparse.Namespace) -> int:
    token = read_token()
    info = _expect_dict(rpc_call("whoami", {}, token=token, timeout=args.timeout), "whoami")
    if args.json:
        _print_json(info)
        return 0
    identity = info.get("slug") or ("bootstrap" if info.get("is_bootstrap") else "unknown")
    print(f"user:     {identity}")
    print(f"role:     {info.get('instance_role', '?')}")
    print(f"readonly: {info.get('read_only', False)}")
    if isinstance(info.get("team_roles"), dict) and info["team_roles"]:
        print("teams:    " + ", ".join(f"{k}={v}" for k, v in sorted(info["team_roles"].items())))
    if info.get("owned_projects"):
        print("projects: " + ", ".join(info["owned_projects"]))
    if isinstance(info.get("team_projects"), dict) and info["team_projects"]:
        print("team-projects: " + ", ".join(f"{k}={v}" for k, v in sorted(info["team_projects"].items())))
    return 0


def cmd_user_create(args: argparse.Namespace) -> int:
    token = read_token()
    res = _expect_dict(
        rpc_call(
            "user_create",
            {"slug": args.slug, "display_name": args.display_name, "role": args.role},
            token=token,
            timeout=args.timeout,
        ),
        "user_create",
    )
    if args.json:
        _print_json(res)
        return 0
    print(f"Created user {res.get('slug')} (role={res.get('role')}, id={res.get('id')})")
    return 0


def cmd_user_list(args: argparse.Namespace) -> int:
    token = read_token()
    rows = _expect_list(
        rpc_call(
            "user_list",
            {"include_inactive": not args.active_only},
            token=token,
            timeout=args.timeout,
        ),
        "user_list",
    )
    if args.json:
        _print_json(rows)
        return 0
    for r in rows:
        status = "active" if r.get("active") else "inactive"
        name = f"  ({r['display_name']})" if r.get("display_name") else ""
        print(f"{r.get('slug')}\t{r.get('role')}\t{status}{name}")
    return 0


def cmd_user_deactivate(args: argparse.Namespace) -> int:
    token = read_token()
    res = _expect_dict(
        rpc_call("user_deactivate", {"user": args.user}, token=token, timeout=args.timeout),
        "user_deactivate",
    )
    if args.json:
        _print_json(res)
        return 0
    print(f"Deactivated user {res.get('slug')}")
    return 0


def cmd_team_create(args: argparse.Namespace) -> int:
    token = read_token()
    res = _expect_dict(
        rpc_call(
            "team_create",
            {"slug": args.slug, "display_name": args.display_name},
            token=token,
            timeout=args.timeout,
        ),
        "team_create",
    )
    if args.json:
        _print_json(res)
        return 0
    print(f"Created team {res.get('slug')} (id={res.get('id')})")
    return 0


def cmd_team_list(args: argparse.Namespace) -> int:
    token = read_token()
    rows = _expect_list(rpc_call("team_list", {}, token=token, timeout=args.timeout), "team_list")
    if args.json:
        _print_json(rows)
        return 0
    for r in rows:
        name = f"  ({r['display_name']})" if r.get("display_name") else ""
        print(f"{r.get('slug')}{name}")
    return 0


def cmd_team_add_member(args: argparse.Namespace) -> int:
    token = read_token()
    res = _expect_dict(
        rpc_call(
            "team_add_member",
            {"team_slug": args.team_slug, "user_slug": args.user_slug, "role": args.role},
            token=token,
            timeout=args.timeout,
        ),
        "team_add_member",
    )
    if args.json:
        _print_json(res)
        return 0
    print(f"Added {res.get('user_slug')} to {res.get('team_slug')} as {res.get('role')}")
    return 0


def cmd_team_remove_member(args: argparse.Namespace) -> int:
    token = read_token()
    res = _expect_dict(
        rpc_call(
            "team_remove_member",
            {"team_slug": args.team_slug, "user_slug": args.user_slug},
            token=token,
            timeout=args.timeout,
        ),
        "team_remove_member",
    )
    if args.json:
        _print_json(res)
        return 0
    state = "Removed" if res.get("removed") else "Not a member:"
    print(f"{state} {res.get('user_slug')} in {res.get('team_slug')}")
    return 0


def cmd_token_issue(args: argparse.Namespace) -> int:
    token = read_token()
    payload: dict[str, Any] = {
        "user_slug": args.user_slug,
        "label": args.label,
        "read_only": args.read_only,
    }
    if args.expires_at is not None:
        payload["expires_at"] = args.expires_at
    res = _expect_dict(rpc_call("token_issue", payload, token=token, timeout=args.timeout), "token_issue")
    if args.json:
        _print_json(res)
        return 0
    info = _expect_dict(res.get("token_info"), "token_issue")
    print(f"Token (shown once): {res.get('token')}")
    print(f"id:       {info.get('id')}")
    print(f"user:     {info.get('user_slug')}")
    print(f"prefix:   {info.get('token_prefix')}")
    print(f"readonly: {info.get('read_only')}")
    if info.get("expires_at"):
        print(f"expires:  {info['expires_at']}")
    return 0


def cmd_token_list(args: argparse.Namespace) -> int:
    token = read_token()
    payload: dict[str, Any] = {"include_revoked": args.include_revoked}
    if args.user is not None:
        payload["user_slug"] = args.user
    rows = _expect_list(rpc_call("token_list", payload, token=token, timeout=args.timeout), "token_list")
    if args.json:
        _print_json(rows)
        return 0
    for r in rows:
        status = "revoked" if r.get("revoked_at") else "active"
        mode = "ro" if r.get("read_only") else "rw"
        label = f"  [{r['label']}]" if r.get("label") else ""
        print(f"{r.get('id')}\t{r.get('user_slug')}\t{r.get('token_prefix')}\t{mode}\t{status}{label}")
    return 0


def cmd_token_revoke(args: argparse.Namespace) -> int:
    token = read_token()
    payload: dict[str, Any] = {"token_id": args.token_id}
    if args.user is not None:
        payload["user_slug"] = args.user
    res = _expect_dict(rpc_call("token_revoke", payload, token=token, timeout=args.timeout), "token_revoke")
    if args.json:
        _print_json(res)
        return 0
    state = "Revoked" if res.get("revoked") else "No live token revoked for"
    print(f"{state} {res.get('token_id')}")
    return 0


def cmd_project_assign(args: argparse.Namespace) -> int:
    token = read_token()
    payload: dict[str, Any] = {"project_key": args.project_key}
    if not args.clear:
        if args.user is not None:
            payload["owner_user_slug"] = args.user
        elif args.team is not None:
            payload["team_slug"] = args.team
    res = _expect_dict(
        rpc_call("project_assign", payload, token=token, timeout=args.timeout),
        "project_assign",
    )
    if args.json:
        _print_json(res)
        return 0
    owner = (
        f"user:{res['owner_user_slug']}"
        if res.get("owner_user_slug")
        else (f"team:{res['team_slug']}" if res.get("team_slug") else "unassigned (admin-only)")
    )
    print(f"project:{res.get('project_key')} -> {owner}")
    return 0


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


_IMPORT_TYPES = ("user", "feedback", "project", "reference")
_IMPORT_STATUSES = ("active", "archived", "pending_review")


def _slugify_import(raw: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", raw.strip().lower()).strip("-")
    if not slug:
        raise CLIError(f"invalid memory name {raw!r}: must contain letters or digits")
    return slug[:100]


def _parse_yaml_scalar(raw: str) -> Any:
    val = raw.strip()
    if val in ("", "null", "Null", "NULL", "~"):
        return None
    if val in ("true", "True", "TRUE"):
        return True
    if val in ("false", "False", "FALSE"):
        return False
    if val.startswith('"') and val.endswith('"'):
        try:
            return json.loads(val)
        except json.JSONDecodeError:
            return val[1:-1]
    if val.startswith("'") and val.endswith("'") and len(val) >= 2:
        return val[1:-1].replace("''", "'")
    if val.startswith("[") and val.endswith("]"):
        try:
            parsed = json.loads(val)
            if isinstance(parsed, list):
                return parsed
        except json.JSONDecodeError:
            pass
        inner = val[1:-1].strip()
        if not inner:
            return []
        return [item.strip().strip("'\"") for item in inner.split(",") if item.strip()]
    return val


def parse_markdown_frontmatter(text: str) -> tuple[dict[str, Any], str]:
    """Parse minimal YAML frontmatter (matching ``render_markdown``) with stdlib only."""
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}, text
    end_idx: int | None = None
    for idx in range(1, len(lines)):
        if lines[idx].strip() == "---":
            end_idx = idx
            break
    if end_idx is None:
        return {}, text
    meta: dict[str, Any] = {}
    current_list_key: str | None = None
    for line in lines[1:end_idx]:
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if line.startswith(("  - ", "- ")) and current_list_key is not None:
            item_raw = line.split("-", 1)[1].strip()
            meta.setdefault(current_list_key, []).append(_parse_yaml_scalar(item_raw))
            continue
        if ":" not in line:
            current_list_key = None
            continue
        key, raw_val = line.split(":", 1)
        key = key.strip()
        if not key:
            current_list_key = None
            continue
        if not raw_val.strip():
            meta[key] = []
            current_list_key = key
        else:
            meta[key] = _parse_yaml_scalar(raw_val)
            current_list_key = None
    body = "\n".join(lines[end_idx + 1 :]).strip()
    return meta, body


_IMPORT_MAX_BYTES = 2 * 1024 * 1024  # matches server MAX_RPC_BODY_BYTES
_IMPORT_MAX_SCAN = 10_000


def _norm_instant(raw: Any) -> str | None:
    if not raw:
        return None
    s = str(raw).strip()
    if not s:
        return None
    norm = s[:-1] + "+00:00" if s.endswith(("Z", "z")) else s
    try:
        dt = datetime.fromisoformat(norm)
        if dt.tzinfo is not None:
            return dt.astimezone(timezone.utc).isoformat()
    except ValueError:
        pass
    return s


def _read_regular_md(path: Path, in_root: Path, *, max_bytes: int = _IMPORT_MAX_BYTES) -> str:
    if path.is_symlink():
        raise CLIError(f"refusing symlink file: {path}")
    try:
        rel = path.relative_to(in_root)
    except ValueError:
        raise CLIError(f"refusing file outside import root: {path}") from None
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise CLIError(f"refusing symlink file: {rel.as_posix()}") from None
        raise CLIError(f"cannot open {rel.as_posix()}: {exc.strerror or type(exc).__name__}") from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise CLIError(f"refusing non-regular file: {rel.as_posix()}")
        if st.st_size > max_bytes:
            raise CLIError(f"file exceeds max size ({max_bytes} bytes): {rel.as_posix()}")
        with os.fdopen(fd, "rb") as fh:
            fd = -1
            data = fh.read(max_bytes + 1)
    finally:
        if fd >= 0:
            os.close(fd)
    if len(data) > max_bytes:
        raise CLIError(f"file exceeds max size ({max_bytes} bytes): {rel.as_posix()}")
    if b"\x00" in data:
        raise CLIError(f"refusing binary file: {rel.as_posix()}")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise CLIError(f"file is not valid UTF-8: {rel.as_posix()}") from exc


def _collect_import_files(in_dir: str, *, max_scan: int = _IMPORT_MAX_SCAN) -> tuple[Path, list[Path]]:
    raw = Path(in_dir).expanduser()
    if raw.is_symlink():
        raise CLIError(f"refusing symlink import directory: {raw}")
    if not raw.exists() or not raw.is_dir():
        raise CLIError(f"import directory does not exist: {raw}")
    in_root = raw.resolve()
    files: list[Path] = []
    scanned = 0
    for dirpath, dirnames, filenames in os.walk(in_root, followlinks=False):
        cur = Path(dirpath)
        kept_dirs: list[str] = []
        for d in sorted(dirnames):
            scanned += 1
            if scanned > max_scan:
                raise CLIError(f"import directory scan exceeded limit ({max_scan} entries)")
            if not d.startswith(".") and not (cur / d).is_symlink():
                kept_dirs.append(d)
        dirnames[:] = kept_dirs
        for fname in sorted(filenames):
            scanned += 1
            if scanned > max_scan:
                raise CLIError(f"import directory scan exceeded limit ({max_scan} entries)")
            if fname.startswith(".") or not fname.lower().endswith(".md"):
                continue
            fpath = cur / fname
            if fpath.is_symlink():
                raise CLIError(f"refusing symlink inside import directory: {fpath}")
            files.append(fpath)
    return in_root, files


def _normalize_import_tags(raw: Any) -> list[str]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise CLIError("frontmatter 'tags' must be a list of strings")
    out: list[str] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, str):
            raise CLIError("each tag must be a string")
        slug = re.sub(r"[^a-z0-9]+", "-", item.strip().lower()).strip("-")[:64]
        if slug and slug not in seen:
            seen.add(slug)
            out.append(slug)
    return out


def cmd_import(args: argparse.Namespace) -> int:
    in_root, files = _collect_import_files(args.in_dir)
    token = read_token()
    apply = bool(args.apply)
    results: list[dict[str, Any]] = []
    counts = {"create": 0, "update": 0, "unchanged": 0, "error": 0}

    for fpath in files:
        rel = fpath.relative_to(in_root).as_posix()
        try:
            text = _read_regular_md(fpath, in_root)
            meta, body = parse_markdown_frontmatter(text)
            raw_name = meta.get("name") or fpath.stem
            name = _slugify_import(str(raw_name))
            scope = str(meta.get("scope") or args.scope or "").strip()
            if not scope:
                raise CLIError("missing 'scope' (set in frontmatter or pass --scope)")
            mtype = str(meta.get("type") or args.default_type or "").strip()
            if mtype not in _IMPORT_TYPES:
                raise CLIError(f"type must be one of {', '.join(_IMPORT_TYPES)}")
            description = str(meta.get("description") or "").strip()
            if not description:
                raise CLIError("missing non-empty 'description' in frontmatter")
            if not body:
                raise CLIError("missing non-empty markdown body")
            tags = _normalize_import_tags(meta.get("tags"))
            expires_at = meta.get("expires_at")
            supersedes = meta.get("supersedes")
            status = str(meta.get("status") or "").strip() or None
            if status is not None and status not in _IMPORT_STATUSES:
                raise CLIError(f"status must be one of {', '.join(_IMPORT_STATUSES)}")

            existing: dict[str, Any] | None = None
            try:
                resp = rpc_call("get", {"name": name, "scope": scope, "count_access": False}, token=token, timeout=args.timeout)
                if isinstance(resp, dict):
                    existing = resp
            except CLIError as exc:
                if "no memory named" not in str(exc).lower():
                    raise

            if existing is None:
                action = "create"
                if apply:
                    save_args: dict[str, Any] = {
                        "name": name,
                        "scope": scope,
                        "type": mtype,
                        "description": description,
                        "body": body,
                        "tags": tags,
                    }
                    if expires_at is not None:
                        save_args["expires_at"] = str(expires_at)
                    if supersedes is not None:
                        save_args["supersedes"] = str(supersedes)
                    if status not in (None, "active"):
                        save_args["status"] = status
                    if args.force:
                        save_args["force"] = True
                    saved = rpc_call("save", save_args, token=token, timeout=args.timeout)
                    if isinstance(saved, dict) and saved.get("status") == "duplicate":
                        twin = saved.get("existing") or {}
                        raise CLIError(
                            f"not saved: nearly identical to {twin.get('scope')}/{twin.get('name')} (use --force to save anyway)"
                        )
            else:
                ex_tags = _normalize_import_tags(existing.get("tags"))
                ex_exp = existing.get("expires_at")
                ex_sup = existing.get("supersedes")
                same = (
                    existing.get("type") == mtype
                    and (existing.get("description") or "").strip() == description
                    and (existing.get("body") or "").strip() == body
                    and sorted(ex_tags) == sorted(tags)
                    and _norm_instant(ex_exp) == _norm_instant(expires_at)
                    and (status is None or (existing.get("status") or "active") == status)
                    and (str(ex_sup).strip() if ex_sup else None) == (str(supersedes).strip() if supersedes else None)
                )
                if same:
                    action = "unchanged"
                else:
                    action = "update"
                    if apply:
                        upd_args: dict[str, Any] = {
                            "name": name,
                            "scope": scope,
                            "reason": args.reason,
                            "type": mtype,
                            "description": description,
                            "body": body,
                            "tags": tags,
                        }
                        if status is not None:
                            upd_args["status"] = status
                        if expires_at is not None:
                            upd_args["expires_at"] = str(expires_at)
                        elif ex_exp is not None:
                            upd_args["expires_at"] = ""
                        if supersedes is not None:
                            upd_args["supersedes"] = str(supersedes)
                        elif ex_sup is not None:
                            upd_args["supersedes"] = ""
                        rpc_call("update", upd_args, token=token, timeout=args.timeout)
            counts[action] += 1
            results.append({"file": rel, "action": action, "scope": scope, "name": name})
        except CLIError as exc:
            counts["error"] += 1
            results.append({"file": rel, "action": "error", "error": str(exc)})

    payload = {
        "in_dir": str(in_root),
        "applied": apply,
        "dry_run": not apply,
        "counts": counts,
        "items": results,
    }
    if args.json:
        _print_json(payload)
    else:
        mode = "APPLIED" if apply else "DRY-RUN"
        print(
            f"[{mode}] {len(files)} file(s): "
            f"{counts['create']} create, {counts['update']} update, "
            f"{counts['unchanged']} unchanged, {counts['error']} error"
        )
        for item in results:
            if item["action"] == "error":
                print(f"  ERROR     {item['file']}: {item['error']}", file=sys.stderr)
            else:
                print(f"  {item['action'].upper():<9} {item['scope']}/{item['name']} ({item['file']})")
    return 1 if counts["error"] else 0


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
    sp.add_argument("--scope", help="Filter by scope ('global', 'project:<key>', 'user:<slug>', or 'team:<slug>')")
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
    sp.add_argument("--scope", help="Scope ('global', 'project:<key>', 'user:<slug>', or 'team:<slug>')")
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
    sp.add_argument("--scope", help="Filter by scope ('global', 'project:<key>', 'user:<slug>', or 'team:<slug>')")
    sp.add_argument(
        "--status",
        default="active",
        choices=("active", "archived", "pending_review", "all"),
        help="Memory status to export (default: active)",
    )
    sp.add_argument("--exact-scope", action="store_true", help="Match only the given scope (do not include global)")
    sp.add_argument("--json", action="store_true", help="Output JSON manifest of exported files")
    sp.set_defaults(func=cmd_export)

    sp = sub.add_parser("whoami", help="Show the authenticated caller's Principal summary")
    sp.add_argument("--json", action="store_true", help="Output raw JSON")
    sp.set_defaults(func=cmd_whoami)

    user_p = sub.add_parser("user", help="Manage users (admin only)")
    user_sub = user_p.add_subparsers(dest="user_command", required=True)
    sp = user_sub.add_parser("create", help="Create a user")
    sp.add_argument("slug", help="User slug (lowercase kebab-case)")
    sp.add_argument("--display-name", default="", help="Optional display name")
    sp.add_argument("--role", choices=("admin", "member"), default="member", help="Instance role (default: member)")
    sp.add_argument("--json", action="store_true", help="Output raw JSON")
    sp.set_defaults(func=cmd_user_create)
    sp = user_sub.add_parser("list", help="List users")
    sp.add_argument("--active-only", action="store_true", help="Exclude deactivated users")
    sp.add_argument("--json", action="store_true", help="Output raw JSON")
    sp.set_defaults(func=cmd_user_list)
    sp = user_sub.add_parser("deactivate", help="Deactivate a user and revoke their live tokens")
    sp.add_argument("user", help="User slug or UUID")
    sp.add_argument("--json", action="store_true", help="Output raw JSON")
    sp.set_defaults(func=cmd_user_deactivate)

    team_p = sub.add_parser("team", help="Manage teams and memberships")
    team_sub = team_p.add_subparsers(dest="team_command", required=True)
    sp = team_sub.add_parser("create", help="Create a team (admin only)")
    sp.add_argument("slug", help="Team slug (lowercase kebab-case)")
    sp.add_argument("--display-name", default="", help="Optional display name")
    sp.add_argument("--json", action="store_true", help="Output raw JSON")
    sp.set_defaults(func=cmd_team_create)
    sp = team_sub.add_parser("list", help="List teams (admin only)")
    sp.add_argument("--json", action="store_true", help="Output raw JSON")
    sp.set_defaults(func=cmd_team_list)
    sp = team_sub.add_parser("add-member", help="Add or update a team member (admin or team owner)")
    sp.add_argument("team_slug", help="Team slug")
    sp.add_argument("user_slug", help="User slug")
    sp.add_argument("--role", choices=("owner", "editor", "viewer"), default="viewer", help="Team role (default: viewer)")
    sp.add_argument("--json", action="store_true", help="Output raw JSON")
    sp.set_defaults(func=cmd_team_add_member)
    sp = team_sub.add_parser("remove-member", help="Remove a member from a team (admin or team owner)")
    sp.add_argument("team_slug", help="Team slug")
    sp.add_argument("user_slug", help="User slug")
    sp.add_argument("--json", action="store_true", help="Output raw JSON")
    sp.set_defaults(func=cmd_team_remove_member)

    tok_p = sub.add_parser("token", help="Manage API tokens")
    tok_sub = tok_p.add_subparsers(dest="token_command", required=True)
    sp = tok_sub.add_parser("issue", help="Issue a new API token (admin only; raw token printed once)")
    sp.add_argument("user_slug", help="User slug")
    sp.add_argument("--label", default="", help="Optional label")
    sp.add_argument("--read-only", action="store_true", help="Issue a read-only token")
    sp.add_argument("--expires-at", help="Optional ISO-8601 expiration timestamp with timezone")
    sp.add_argument("--json", action="store_true", help="Output raw JSON")
    sp.set_defaults(func=cmd_token_issue)
    sp = tok_sub.add_parser("list", help="List API token metadata (never prints raw tokens)")
    sp.add_argument("--user", help="Filter by user slug (non-admins can only list their own)")
    sp.add_argument("--include-revoked", action="store_true", help="Include revoked tokens")
    sp.add_argument("--json", action="store_true", help="Output raw JSON")
    sp.set_defaults(func=cmd_token_list)
    sp = tok_sub.add_parser("revoke", help="Revoke an API token")
    sp.add_argument("token_id", help="Token UUID")
    sp.add_argument("--user", help="Optional owner user slug (non-admins can only revoke their own)")
    sp.add_argument("--json", action="store_true", help="Output raw JSON")
    sp.set_defaults(func=cmd_token_revoke)

    proj_p = sub.add_parser("project", help="Manage project ownership (admin only)")
    proj_sub = proj_p.add_subparsers(dest="project_command", required=True)
    sp = proj_sub.add_parser("assign", help="Assign or clear ownership of a project:<key>")
    sp.add_argument("project_key", help="Canonical project key")
    owner_grp = sp.add_mutually_exclusive_group(required=True)
    owner_grp.add_argument("--user", help="Assign to user slug")
    owner_grp.add_argument("--team", help="Assign to team slug")
    owner_grp.add_argument("--clear", action="store_true", help="Clear ownership (revert to admin-only)")
    sp.add_argument("--json", action="store_true", help="Output raw JSON")
    sp.set_defaults(func=cmd_project_assign)

    sp = sub.add_parser("import", help="Import Markdown vault files into memd (dry-run by default)")
    sp.add_argument("in_dir", help="Input directory containing Markdown files with YAML frontmatter")
    sp.add_argument("--scope", help="Default scope when frontmatter omits 'scope'")
    sp.add_argument("--default-type", choices=_IMPORT_TYPES, help="Default memory type when omitted")
    sp.add_argument("--reason", default="cli import", help="History reason recorded on updates")
    sp.add_argument("--apply", action="store_true", help="Apply creates/updates (default is dry-run)")
    sp.add_argument("--force", action="store_true", help="Save even if similar memories already exist")
    sp.add_argument("--json", action="store_true", help="Output raw JSON")
    sp.set_defaults(func=cmd_import)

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
