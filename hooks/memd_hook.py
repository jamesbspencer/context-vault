#!/usr/bin/env python3
"""Claude Code hooks for memd. Standard library only.

    python3 memd_hook.py session-start   # SessionStart: inject <memd-context>
    python3 memd_hook.py prompt          # UserPromptSubmit: inject <memd-recall>
    python3 memd_hook.py session-end     # SessionEnd: queue the transcript for daydream

Reads the hook payload (JSON) on stdin and calls memd's /api/rpc. Fails open: if memd
is unreachable or anything goes wrong, it prints a one-line note to stderr and exits 0,
so Claude Code is never blocked by memd.

Environment (all optional):
    MEMD_RPC_URL     default http://127.0.0.1:7811/api/rpc
    MEMD_TOKEN_FILE  default /opt/memd/secrets/api_token
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import urllib.request
from pathlib import Path

RPC_URL = os.environ.get("MEMD_RPC_URL", "http://127.0.0.1:7811/api/rpc")
TOKEN_FILE = os.environ.get("MEMD_TOKEN_FILE", "/opt/memd/secrets/api_token")
# Per-event time budget (seconds). The prompt hook runs before every message, so keep it short.
TIMEOUTS = {"session-start": 5, "prompt": 3, "session-end": 5}
EVENT_NAMES = {"session-start": "SessionStart", "prompt": "UserPromptSubmit"}


def project_key(cwd: str | None) -> str | None:
    """The git repository's directory name for `cwd`, else the directory's own name.

    Returns None for the home directory (or no cwd), which memd treats as global scope.
    """
    if not cwd:
        return None
    path = Path(cwd)
    try:
        top = subprocess.run(
            ["git", "-C", cwd, "rev-parse", "--show-toplevel"],
            capture_output=True, text=True, timeout=2, check=True,
        ).stdout.strip()
        if top:
            path = Path(top)
    except (OSError, subprocess.SubprocessError):
        pass
    if path == Path.home() or path == Path("/"):
        return None
    key = re.sub(r"[^A-Za-z0-9._-]+", "-", path.name).strip("-")
    return key[:200] or None


def rpc(op: str, args: dict, timeout: float):
    token = Path(TOKEN_FILE).read_text().strip()
    if not token:
        raise RuntimeError(f"{TOKEN_FILE} is empty")
    req = urllib.request.Request(
        RPC_URL,
        data=json.dumps({"op": op, "args": args}).encode(),
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        body = json.load(resp)
    if "error" in body:
        raise RuntimeError(body["error"])
    return body["result"]


def emit_context(event: str, text: str) -> None:
    if text:
        print(json.dumps({"hookSpecificOutput": {"hookEventName": EVENT_NAMES[event], "additionalContext": text}}))


def main(event: str) -> None:
    payload = json.load(sys.stdin)
    session_id = payload.get("session_id")
    key = project_key(payload.get("cwd"))
    timeout = TIMEOUTS[event]

    if event == "session-start":
        emit_context(event, rpc("hook_session_start", {"project_key": key, "session_id": session_id}, timeout))
    elif event == "prompt":
        prompt = payload.get("prompt") or ""
        emit_context(event, rpc("hook_prompt", {"prompt": prompt, "project_key": key, "session_id": session_id}, timeout))
    elif event == "session-end":
        transcript = payload.get("transcript_path")
        if session_id and transcript:
            rpc("inbox_add", {"session_id": session_id, "transcript_path": transcript, "project_key": key}, timeout)


if __name__ == "__main__":
    if len(sys.argv) != 2 or sys.argv[1] not in TIMEOUTS:
        print(f"usage: {sys.argv[0]} {{{'|'.join(TIMEOUTS)}}}", file=sys.stderr)
        sys.exit(0)
    try:
        main(sys.argv[1])
    except Exception as exc:  # fail open: memd must never block Claude Code
        print(f"memd hook ({sys.argv[1]}) skipped: {type(exc).__name__}: {str(exc)[:200]}", file=sys.stderr)
    sys.exit(0)
