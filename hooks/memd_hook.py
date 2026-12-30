#!/usr/bin/env python3
"""Lifecycle hooks for memd (Claude Code, Gemini CLI, Codex CLI). Standard library only.

    python3 memd_hook.py [--client {claude,gemini,codex}] session-start
    python3 memd_hook.py [--client {claude,gemini,codex}] prompt
    python3 memd_hook.py [--client {claude,gemini,codex}] pre-compact
    python3 memd_hook.py [--client {claude,gemini,codex}] session-end

Events:
    session-start   inject <memd-context> (hook_session_start)
    prompt          inject <memd-recall>  (hook_prompt; Gemini BeforeAgent)
    pre-compact     queue transcript before compaction (Claude Code only)
    session-end     queue transcript for daydream (Claude Code only)

Reads the hook payload (JSON) on stdin and calls memd's /api/rpc. Fails open: if memd
is unreachable or anything goes wrong, it prints a one-line note to stderr and exits 0,
so the host CLI is never blocked by memd. At session start it also tells the session.

Project key: the git repository's directory name (worktrees use the main checkout's),
or the directory's own name outside a repository. `git config memd.key <name>` in a
repository overrides it.

Environment (all optional):
    MEMD_RPC_URL     default http://127.0.0.1:7811/api/rpc
    MEMD_TOKEN_FILE  default /opt/memd/secrets/api_token
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

RPC_URL = os.environ.get("MEMD_RPC_URL", "http://127.0.0.1:7811/api/rpc")
TOKEN_FILE = os.environ.get("MEMD_TOKEN_FILE", "/opt/memd/secrets/api_token")
# Per-event time budget (seconds) for the whole hook run, git lookup included; enforced by
# running the work in a thread (see run). Each must stay under the matching `timeout` in
# client settings (10 / 5 / 10 / 10 s for Claude Code and Codex CLI; 10000 / 5000 ms for
# Gemini CLI), with room for Python start-up.
TIMEOUTS = {"session-start": 5, "prompt": 3, "pre-compact": 5, "session-end": 5}
GIT_TIMEOUT = 1.0
# Pre-compact and session-end have budget to spare and decide where the transcript's facts go.
GIT_TIMEOUTS = {"session-start": GIT_TIMEOUT, "prompt": GIT_TIMEOUT, "pre-compact": 3.0, "session-end": 3.0}
# Same rule as hooks_inbox.hook_prompt (memd/hooks_inbox.py): keep the two in step. Checking it here
# saves the git call and the HTTP round trip for prompts the server would ignore anyway.
MIN_PROMPT_CHARS = 15
PROMPT_MAX_CHARS = 2000  # the server only embeds this much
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


def validate_rpc_url(raw: str) -> str:
    """Require an http(s) loopback URL with no embedded credentials or control chars."""
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in raw):
        raise ValueError("MEMD_RPC_URL must not contain control characters")
    parts = urllib.parse.urlsplit(raw)
    host = (parts.hostname or "").removesuffix(".").lower()
    if parts.scheme not in ("http", "https") or not parts.netloc or not host:
        raise ValueError("invalid MEMD_RPC_URL (expected http:// or https:// loopback URL)")
    if parts.username is not None or parts.password is not None:
        raise ValueError("MEMD_RPC_URL must not contain embedded credentials")
    try:
        port = parts.port
    except ValueError:
        raise ValueError("MEMD_RPC_URL has an invalid port") from None
    if port is not None and not (1 <= port <= 65535):
        raise ValueError("MEMD_RPC_URL port must be between 1 and 65535")
    if host not in _LOOPBACK_HOSTS:
        raise ValueError(f"refusing non-loopback MEMD_RPC_URL host {host!r}")
    return raw


# Talk to memd directly: never send the bearer token through an http_proxy or redirect.
_OPENER = _build_opener()
EVENT_NAMES = {"session-start": "SessionStart", "prompt": "UserPromptSubmit"}
DEFAULT_CLIENT = "claude"
CLIENTS: dict[str, dict] = {
    "claude": {
        "event_names": EVENT_NAMES,
        "inbox_enabled": True,
    },
    "gemini": {
        "event_names": {"session-start": "SessionStart", "prompt": "BeforeAgent"},
        # memd/inbox.py only maps and parses Claude Code JSONL transcripts under MEMD_HOST_TRANSCRIPTS_DIR.
        "inbox_enabled": False,
    },
    "codex": {
        "event_names": {"session-start": "SessionStart", "prompt": "UserPromptSubmit"},
        "inbox_enabled": False,
    },
}
_KEY_CHARS = re.compile(r"[^A-Za-z0-9._-]+")
# Last identity resolved per directory, used when git doesn't answer in time.
CACHE_FILE = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "memd" / "identity.json"
CACHE_MAX = 500


class GitUnavailable(Exception):
    """git timed out or couldn't be started: the answer is unknown, not negative."""


def _git(cwd: str, *args: str, deadline: float) -> str | None:
    """stdout of a git command, or None when git exits non-zero (not a repository, config
    key not set). Raises GitUnavailable when git doesn't answer: a timeout, or a failure to
    start it (EMFILE, ENOMEM, …), which must not be mistaken for "not a repository"."""
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise GitUnavailable("git time budget used up")
    try:
        res = subprocess.run(["git", "-C", cwd, *args], capture_output=True, text=True, timeout=remaining)
    except (OSError, subprocess.SubprocessError) as exc:
        raise GitUnavailable(str(exc)) from exc
    return res.stdout if res.returncode == 0 else None


def _normalize_remote(url: str) -> str:
    """Comparable form of a remote URL: host/path, without credentials, scheme, port, `.git` or case."""
    url = url.strip()
    m = re.match(r"^[A-Za-z][A-Za-z0-9+.-]*://([^/]*)(.*)$", url)
    if m:  # scheme://[user[:password]@]host[:port]/path
        host = re.sub(r":\d*$", "", m.group(1).rsplit("@", 1)[-1])
        path = m.group(2)
    elif re.match(r"^[^/:]+:", url):  # scp-style [user@]host:path (no port syntax)
        hostpart, _, path = url.partition(":")
        host = hostpart.rsplit("@", 1)[-1]
    else:  # a local path used as a remote
        host, path = "", url
    path = re.sub(r"(\.git)?/*$", "", path.strip("/"))
    return f"{host}/{path}".lower()


def _id(kind: str, value: str) -> str:
    return hashlib.sha256(f"{kind}:{value}".encode()).hexdigest()[:32]


def _sanitize(name: str) -> str | None:
    return _KEY_CHARS.sub("-", name).strip("-")[:200] or None


def _load_cache() -> dict:
    try:
        data = json.loads(CACHE_FILE.read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_cache(cwd: str, ident: tuple[str | None, list[str]]) -> None:
    cache = _load_cache()
    if cache.get(cwd) == list(ident):
        return
    cache.pop(cwd, None)
    cache[cwd] = list(ident)
    while len(cache) > CACHE_MAX:
        cache.pop(next(iter(cache)))
    tmp_path: Path | None = None
    try:
        CACHE_FILE.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(CACHE_FILE.parent, 0o700)
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=CACHE_FILE.parent,
            prefix=".identity.",
            suffix=".tmp",
            delete=False,
        ) as fh:
            tmp_path = Path(fh.name)
            fh.write(json.dumps(cache))
        os.replace(tmp_path, CACHE_FILE)
        tmp_path = None
    except OSError:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass


def project_identity(
    cwd: str | None, timeout: float = GIT_TIMEOUT, update_cache: bool = False
) -> tuple[str | None, list[str], bool]:
    """(key, repo_ids, unknown) for `cwd`; see _identity. When git doesn't answer in time, the
    last answer for this directory is reused; without one, no project key is sent and
    `unknown` is True: a guess (such as the bare directory name) could land in another
    repository's scope. The cache is written only when update_cache is set (session start),
    to keep the per-prompt path to one small read at most."""
    if not cwd:
        return None, [], False
    try:
        key, ids = _identity(cwd, timeout)
    except GitUnavailable:
        cached = _load_cache().get(cwd)
        if isinstance(cached, list) and len(cached) == 2 and isinstance(cached[1], list):
            return cached[0], cached[1], False
        return None, [], True
    if update_cache:
        _save_cache(cwd, (key, ids))
    return key, ids, False


def _identity(cwd: str, timeout: float) -> tuple[str | None, list[str]]:
    """(key, repo_ids) for `cwd`.

    key is the git repository's directory name (linked worktrees map to the main checkout via
    the common .git directory), else the directory's own name. repo_ids are hashes of the
    origin URL and of the checkout's path that memd uses to tell apart repositories with the
    same name; sending both lets memd recognise a repository whose remote or location changed.
    repo_ids is empty when the key was set with `git config memd.key`: then memd uses the key
    as given. Returns (None, []) for the home directory, which memd treats as global scope.
    Raises GitUnavailable when git doesn't answer in time.
    """
    deadline = time.monotonic() + timeout
    path = Path(cwd)
    if shutil.which("git") is None:  # no git at all: nothing is a repository
        out = None
    else:
        out = _git(cwd, "rev-parse", "--show-toplevel", "--git-common-dir", deadline=deadline)
    if out is None:  # not a git repository: the directory is the project
        config = ""
    else:
        top, common = (out.splitlines() + ["", ""])[:2]
        top = top or cwd
        common_path = Path(common)
        if not common_path.is_absolute():
            # Relative to cwd (git >= 2.13) or to the top level (older git); one call either way.
            common_path = Path(cwd, common) if Path(cwd, common).is_dir() else Path(top, common)
        common_path = common_path.resolve()
        # <repo>/.git is the usual layout (linked worktrees share it); anything else
        # (submodules, unusual GIT_DIRs) falls back to the work tree's own top level.
        path = common_path.parent if common_path.name == ".git" else Path(top)
        config = _git(cwd, "config", "--get-regexp", r"^(remote\.origin\.url|memd\.key)$", deadline=deadline) or ""
    if path in (Path.home(), Path("/")):
        return None, []
    settings = dict(line.split(" ", 1) for line in config.splitlines() if " " in line)
    if settings.get("memd.key", "").strip():
        return _sanitize(settings["memd.key"].strip()), []
    key = _sanitize(path.name)
    if not key:
        return None, []
    ids = []
    if settings.get("remote.origin.url", "").strip():
        ids.append(_id("remote", _normalize_remote(settings["remote.origin.url"])))
    ids.append(_id("path", str(path.resolve())))
    return key, ids


def rpc(op: str, args: dict, deadline: float, newer: dict | None = None):
    """Call an RPC op. `newer` holds arguments an older server may not accept: if it rejects
    them as unknown, the call is repeated without them, so the hook keeps working on a
    rolled-back image."""
    try:
        return _rpc(op, {**args, **(newer or {})}, deadline)
    except RuntimeError as exc:
        if newer and "unknown arguments" in str(exc):
            return _rpc(op, args, deadline)
        raise


def _rpc(op: str, args: dict, deadline: float):
    target_url = validate_rpc_url(RPC_URL)
    token = Path(TOKEN_FILE).read_text().strip()
    if not token:
        raise RuntimeError(f"{TOKEN_FILE} is empty")
    timeout = deadline - time.monotonic()
    if timeout <= 0:
        raise TimeoutError("time budget used up before the RPC call")
    req = urllib.request.Request(
        target_url,
        data=json.dumps({"op": op, "args": args}).encode(),
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"},
        method="POST",
    )
    try:
        with _OPENER.open(req, timeout=timeout) as resp:
            body = json.load(resp)
    except urllib.error.HTTPError as exc:
        # /api/rpc reports errors with a 4xx/5xx status and a JSON {"error": ...} body.
        try:
            detail = json.load(exc).get("error")
        except Exception:
            detail = None
        raise RuntimeError(f"HTTP {exc.code}: {detail or exc.reason}") from None
    if "error" in body:
        raise RuntimeError(body["error"])
    return body["result"]


_out_lock = threading.Lock()
_finished = False


def _parse_args(argv: list[str]) -> tuple[str, str] | None:
    """Parse `[--client <name>] <event>` (flag allowed before or after the event).
    Returns (client, event), or None on invalid input so the caller can fail open."""
    client: str | None = None
    event: str | None = None
    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg == "--client":
            if client is not None or i + 1 >= len(argv):
                return None
            client = argv[i + 1]
            i += 2
        elif arg.startswith("--client="):
            if client is not None:
                return None
            client = arg.split("=", 1)[1]
            i += 1
        elif arg.startswith("-"):
            return None
        elif event is None:
            event = arg
            i += 1
        else:
            return None
    resolved_client = DEFAULT_CLIENT if client is None else client
    if resolved_client not in CLIENTS or event not in TIMEOUTS:
        return None
    return resolved_client, event


def emit_context(event: str, text: str, client: str = DEFAULT_CLIENT) -> None:
    """Print the hook output once; ignored after the time budget has run out."""
    global _finished
    if not text:
        return
    if not _out_lock.acquire(timeout=0.5):
        return
    try:
        if _finished:
            return
        _finished = True
        event_name = CLIENTS[client]["event_names"][event]
        print(json.dumps({"hookSpecificOutput": {"hookEventName": event_name, "additionalContext": text}}))
        sys.stdout.flush()
    except OSError:
        pass
    finally:
        _out_lock.release()


def main(event: str, payload: dict, deadline: float, client: str = DEFAULT_CLIENT) -> None:
    session_id = payload.get("session_id")
    prompt = (payload.get("prompt") or "").strip()
    transcript = payload.get("transcript_path")
    if event == "prompt" and (len(prompt) < MIN_PROMPT_CHARS or prompt.startswith("/")):
        return
    if event in ("session-end", "pre-compact"):
        if not CLIENTS[client]["inbox_enabled"]:
            try:
                print(
                    f"memd hook ({client}:{event}) skipped: transcript inbox is only supported for Claude Code",
                    file=sys.stderr,
                )
            except OSError:
                pass
            return
        if not (session_id and transcript):
            return

    key, repo_ids, unknown = project_identity(
        payload.get("cwd"), min(GIT_TIMEOUTS[event], deadline - time.monotonic() - 0.5),
        update_cache=event == "session-start",
    )
    base = {"project_key": key, "session_id": session_id}
    # scope_unknown tells memd that "no key" means "couldn't tell", not "not a project": recall
    # then stays in global scope and a queued session is marked for daydream to ask about.
    newer = {"repo_ids": repo_ids, **({"scope_unknown": True} if unknown else {})}

    if event == "session-start":
        emit_context(event, rpc("hook_session_start", base, deadline, {**newer, "source": payload.get("source")}), client)
    elif event == "prompt":
        emit_context(event, rpc("hook_prompt", {**base, "prompt": prompt[:PROMPT_MAX_CHARS]}, deadline, newer), client)
    elif event in ("session-end", "pre-compact"):
        rpc("inbox_add", {**base, "transcript_path": transcript}, deadline, newer)


def _event_label(event: str, client: str = DEFAULT_CLIENT) -> str:
    return event if client == DEFAULT_CLIENT else f"{client}:{event}"


def _fail(event: str, note: str, client: str = DEFAULT_CLIENT) -> None:
    try:
        print(note, file=sys.stderr)
    except OSError:
        pass
    if event == "session-start":
        # stderr from a hook that exits 0 isn't shown, so say it where the session sees it;
        # otherwise a rotated token or a stopped stack goes unnoticed for days.
        emit_context(
            event,
            f"<memd-status>memd is unavailable this session ({note}). Memory tools and recall may not "
            "work; tell the user once so they can check the memd stack.</memd-status>",
            client=client,
        )


def run(event: str, client: str = DEFAULT_CLIENT) -> None:
    deadline = time.monotonic() + TIMEOUTS[event]
    payload = json.load(sys.stdin)
    errors: list[BaseException] = []

    def work() -> None:
        try:
            main(event, payload, deadline, client=client)
        except BaseException as exc:  # reported by the main thread
            errors.append(exc)

    # urllib's timeout applies per socket operation, so a slow server could keep a request
    # alive well past the budget. The thread lets the hook give up on time regardless.
    worker = threading.Thread(target=work, daemon=True)
    worker.start()
    worker.join(max(0.0, deadline - time.monotonic()))
    label = _event_label(event, client)
    if worker.is_alive():
        _fail(event, f"memd hook ({label}) skipped: no answer within {TIMEOUTS[event]} s", client=client)
    elif errors:
        exc = errors[0]
        _fail(event, f"memd hook ({label}) skipped: {type(exc).__name__}: {str(exc)[:200]}", client=client)


if __name__ == "__main__":
    parsed = _parse_args(sys.argv[1:])
    if parsed is None:
        try:
            print(
                f"usage: {sys.argv[0]} [--client {{{'|'.join(CLIENTS)}}}] {{{'|'.join(TIMEOUTS)}}}",
                file=sys.stderr,
            )
        except OSError:
            pass
        sys.exit(0)
    _client, _event = parsed
    try:
        run(_event, client=_client)
    except Exception as exc:  # fail open: memd must never block the host CLI
        label = _event_label(_event, _client)
        _fail(_event, f"memd hook ({label}) skipped: {type(exc).__name__}: {str(exc)[:200]}", client=_client)
    # Let a worker that is mid-print finish (briefly), then stop any later output. Never wait
    # indefinitely: a worker stuck writing to a full pipe must not keep the hook alive.
    if _out_lock.acquire(timeout=0.5):
        _finished = True
        for stream in (sys.stdout, sys.stderr):
            try:
                stream.flush()
            except Exception:
                pass
    os._exit(0)  # don't wait for a worker thread still stuck on the network
