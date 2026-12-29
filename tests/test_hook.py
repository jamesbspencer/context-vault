"""Tests for hooks/memd_hook.py fail-open behavior and helpers."""

import importlib.util
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import time

import pytest

HOOK_PATH = Path(__file__).resolve().parent.parent / "hooks" / "memd_hook.py"


def _load_hook():
    spec = importlib.util.spec_from_file_location("memd_hook", HOOK_PATH)
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)
    return mod


def test_normalize_remote_variants():
    hook = _load_hook()
    assert hook._normalize_remote("git@github.com:User/Repo.git") == "github.com/user/repo"
    assert hook._normalize_remote("https://token@GitHub.com:443/User/Repo.git/") == "github.com/user/repo"


def test_save_cache_sets_restrictive_permissions(tmp_path: Path):
    hook = _load_hook()
    hook.CACHE_FILE = tmp_path / "memd" / "identity.json"
    hook._save_cache("/tmp/demo", ("demo", ["id1"]))
    assert hook.CACHE_FILE.exists()
    dir_mode = stat.S_IMODE(hook.CACHE_FILE.parent.stat().st_mode)
    file_mode = stat.S_IMODE(hook.CACHE_FILE.stat().st_mode)
    assert dir_mode == 0o700
    assert file_mode == 0o600
    assert json.loads(hook.CACHE_FILE.read_text()) == {"/tmp/demo": ["demo", ["id1"]]}


def test_emit_context_handles_broken_pipe(monkeypatch):
    hook = _load_hook()
    hook._finished = False

    class _BrokenStdout:
        def write(self, _s):
            raise BrokenPipeError("broken")

        def flush(self):
            raise BrokenPipeError("broken")

    monkeypatch.setattr(sys, "stdout", _BrokenStdout())
    # Must not raise
    hook.emit_context("session-start", "hello")


def test_hook_fails_open_on_unreachable_server(tmp_path: Path):
    env = {
        **os.environ,
        "XDG_CACHE_HOME": str(tmp_path),
        "MEMD_RPC_URL": "http://127.0.0.1:1/api/rpc",
        "MEMD_TOKEN_FILE": "/nonexistent/token",
    }
    res = subprocess.run(
        [sys.executable, str(HOOK_PATH), "session-start"],
        input=json.dumps({"session_id": "t", "cwd": str(HOOK_PATH.parent)}),
        text=True,
        capture_output=True,
        env=env,
        timeout=10,
    )
    assert res.returncode == 0
    assert "memd hook (session-start) skipped" in res.stderr
    out = json.loads(res.stdout)
    assert out["hookSpecificOutput"]["hookEventName"] == "SessionStart"
    assert "<memd-status>" in out["hookSpecificOutput"]["additionalContext"]


def test_pre_compact_budgets():
    hook = _load_hook()
    assert hook.TIMEOUTS["pre-compact"] == 5
    assert hook.GIT_TIMEOUTS["pre-compact"] == 3.0
    assert "pre-compact" not in hook.EVENT_NAMES


@pytest.mark.parametrize("event", ["session-end", "pre-compact"])
def test_queue_events_call_inbox_add(monkeypatch, event: str):
    hook = _load_hook()
    calls = []
    monkeypatch.setattr(hook, "project_identity", lambda cwd, timeout, update_cache=False: ("demo", ["r1"], False))
    monkeypatch.setattr(hook, "rpc", lambda op, args, deadline, newer=None: calls.append((op, args, newer)))

    payload = {
        "session_id": "sid-123",
        "transcript_path": "/tmp/transcript.jsonl",
        "cwd": "/tmp/demo",
        "trigger": "auto",
        "custom_instructions": "",
    }
    hook.main(event, payload, time.monotonic() + 5)

    assert calls == [
        (
            "inbox_add",
            {"project_key": "demo", "session_id": "sid-123", "transcript_path": "/tmp/transcript.jsonl"},
            {"repo_ids": ["r1"]},
        )
    ]


@pytest.mark.parametrize("event", ["session-end", "pre-compact"])
@pytest.mark.parametrize(
    "payload",
    [
        {"transcript_path": "/tmp/transcript.jsonl", "cwd": "/tmp/demo"},
        {"session_id": "sid-123", "cwd": "/tmp/demo"},
    ],
)
def test_queue_events_skip_missing_fields(monkeypatch, event: str, payload: dict):
    hook = _load_hook()
    calls = []
    monkeypatch.setattr(hook, "rpc", lambda *args, **kwargs: calls.append(args))
    hook.main(event, payload, time.monotonic() + 5)
    assert calls == []


def test_pre_compact_fails_open_on_unreachable_server(tmp_path: Path):
    env = {
        **os.environ,
        "XDG_CACHE_HOME": str(tmp_path),
        "MEMD_RPC_URL": "http://127.0.0.1:1/api/rpc",
        "MEMD_TOKEN_FILE": "/nonexistent/token",
    }
    res = subprocess.run(
        [sys.executable, str(HOOK_PATH), "pre-compact"],
        input=json.dumps({
            "session_id": "t",
            "cwd": str(HOOK_PATH.parent),
            "transcript_path": "/tmp/t.jsonl",
            "trigger": "auto",
            "custom_instructions": "",
        }),
        text=True,
        capture_output=True,
        env=env,
        timeout=10,
    )
    assert res.returncode == 0
    assert "memd hook (pre-compact) skipped" in res.stderr
    assert res.stdout == ""
