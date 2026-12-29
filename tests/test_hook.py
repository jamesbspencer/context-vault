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


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1:7811/api/rpc",
        "http://localhost:7811/api/rpc",
        "https://[::1]:7811/api/rpc",
    ],
)
def test_validate_rpc_url_accepts_loopback(url: str):
    hook = _load_hook()
    assert hook.validate_rpc_url(url) == url


@pytest.mark.parametrize(
    "url",
    [
        "file:///etc/passwd",
        "http://example.com/api/rpc",
        "http://user:pass@127.0.0.1:7811/api/rpc",
        "http://192.168.1.10:7811/api/rpc",
        "http://@127.0.0.1:7811/api/rpc",
        "http://:@127.0.0.1:7811/api/rpc",
        "http://127.0.0.1:99999/api/rpc",
        "http://127.0.0.1:badport/api/rpc",
        "http://127.0.0.1:7811/api/rpc\nX-Injected: 1",
    ],
)
def test_validate_rpc_url_rejects_unsafe(url: str):
    hook = _load_hook()
    with pytest.raises(ValueError):
        hook.validate_rpc_url(url)


def test_hook_opener_disables_redirects():
    import urllib.error
    import urllib.request

    hook = _load_hook()
    handler = hook._NoRedirectHandler()
    req = urllib.request.Request("http://127.0.0.1:7811/api/rpc")
    with pytest.raises(urllib.error.URLError, match="redirects are disabled"):
        handler.redirect_request(req, None, 302, "Found", {}, "http://evil.example/api/rpc")


def test_hook_rpc_refuses_non_loopback(tmp_path: Path):
    hook = _load_hook()
    tok = tmp_path / "tok"
    tok.write_text("dummy-token")
    hook.RPC_URL = "http://example.com/api/rpc"
    hook.TOKEN_FILE = str(tok)
    with pytest.raises(ValueError, match="non-loopback"):
        hook._rpc("stats", {}, time.monotonic() + 5)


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


@pytest.mark.parametrize(
    "argv,expected",
    [
        (["session-start"], ("claude", "session-start")),
        (["--client", "gemini", "prompt"], ("gemini", "prompt")),
        (["prompt", "--client", "codex"], ("codex", "prompt")),
        (["--client=gemini", "session-start"], ("gemini", "session-start")),
        (["session-start", "--client=codex"], ("codex", "session-start")),
        (["--client", "gemini", "--client", "codex", "prompt"], None),
        (["--client=gemini", "--client=codex", "prompt"], None),
        (["--client", "unknown", "session-start"], None),
        (["--client=", "session-start"], None),
        (["--client", "", "session-start"], None),
        (["--client", "gemini"], None),
        (["session-start", "--client"], None),
        (["--client"], None),
        (["--bogus", "session-start"], None),
        (["session-start", "extra"], None),
        (["", "session-start"], None),
        ([""], None),
        (["unknown-event"], None),
        ([], None),
    ],
)
def test_parse_args(argv: list[str], expected: tuple[str, str] | None):
    hook = _load_hook()
    assert hook._parse_args(argv) == expected


@pytest.mark.parametrize(
    "client,event,expected_event_name",
    [
        ("claude", "session-start", "SessionStart"),
        ("claude", "prompt", "UserPromptSubmit"),
        ("gemini", "session-start", "SessionStart"),
        ("gemini", "prompt", "BeforeAgent"),
        ("codex", "session-start", "SessionStart"),
        ("codex", "prompt", "UserPromptSubmit"),
    ],
)
def test_emit_context_client_event_names(monkeypatch, capsys, client: str, event: str, expected_event_name: str):
    hook = _load_hook()
    hook._finished = False
    hook.emit_context(event, "<memd-recall>ok</memd-recall>", client=client)
    out = json.loads(capsys.readouterr().out)
    assert out == {
        "hookSpecificOutput": {
            "hookEventName": expected_event_name,
            "additionalContext": "<memd-recall>ok</memd-recall>",
        }
    }


@pytest.mark.parametrize("client", ["gemini", "codex"])
@pytest.mark.parametrize("event", ["pre-compact", "session-end"])
def test_non_claude_clients_skip_inbox_add(monkeypatch, capsys, client: str, event: str):
    hook = _load_hook()
    calls = []
    monkeypatch.setattr(hook, "rpc", lambda *args, **kwargs: calls.append(args))
    payload = {
        "session_id": "sid-123",
        "transcript_path": "/tmp/transcript.jsonl",
        "cwd": "/tmp/demo",
    }
    hook.main(event, payload, time.monotonic() + 5, client=client)
    assert calls == []
    captured = capsys.readouterr()
    assert captured.out == ""
    assert f"memd hook ({client}:{event}) skipped" in captured.err


def test_prompt_adapter_calls_hook_prompt(monkeypatch, capsys):
    hook = _load_hook()
    hook._finished = False
    calls = []
    monkeypatch.setattr(hook, "project_identity", lambda cwd, timeout, update_cache=False: ("demo", ["r1"], False))

    def fake_rpc(op, args, deadline, newer=None):
        calls.append((op, args, newer))
        return "<memd-recall>hit</memd-recall>"

    monkeypatch.setattr(hook, "rpc", fake_rpc)
    hook.main(
        "prompt",
        {"session_id": "sid-1", "cwd": "/tmp/demo", "prompt": "How do we deploy migrations?"},
        time.monotonic() + 5,
        client="gemini",
    )
    assert calls == [
        (
            "hook_prompt",
            {"project_key": "demo", "session_id": "sid-1", "prompt": "How do we deploy migrations?"},
            {"repo_ids": ["r1"]},
        )
    ]
    out = json.loads(capsys.readouterr().out)
    assert out["hookSpecificOutput"]["hookEventName"] == "BeforeAgent"


@pytest.mark.parametrize("client", ["gemini", "codex"])
def test_adapter_session_start_fails_open(tmp_path: Path, client: str):
    env = {
        **os.environ,
        "XDG_CACHE_HOME": str(tmp_path),
        "MEMD_RPC_URL": "http://127.0.0.1:1/api/rpc",
        "MEMD_TOKEN_FILE": "/nonexistent/token",
    }
    res = subprocess.run(
        [sys.executable, str(HOOK_PATH), "--client", client, "session-start"],
        input=json.dumps({"session_id": "t", "cwd": str(HOOK_PATH.parent)}),
        text=True,
        capture_output=True,
        env=env,
        timeout=10,
    )
    assert res.returncode == 0
    assert f"memd hook ({client}:session-start) skipped" in res.stderr
    out = json.loads(res.stdout)
    assert out["hookSpecificOutput"]["hookEventName"] == "SessionStart"
    assert "<memd-status>" in out["hookSpecificOutput"]["additionalContext"]


def test_invalid_client_exits_zero_with_usage():
    res = subprocess.run(
        [sys.executable, str(HOOK_PATH), "--client", "bogus", "session-start"],
        input="{}",
        text=True,
        capture_output=True,
        timeout=10,
    )
    assert res.returncode == 0
    assert "usage:" in res.stderr
    assert res.stdout == ""


@pytest.mark.parametrize("prompt", ["", "   short   ", "/help some command"])
def test_prompt_filters_short_and_slash_commands(monkeypatch, prompt: str):
    hook = _load_hook()
    calls = []
    monkeypatch.setattr(hook, "project_identity", lambda *a, **kw: calls.append("git"))
    monkeypatch.setattr(hook, "rpc", lambda *a, **kw: calls.append("rpc"))
    hook.main("prompt", {"session_id": "s1", "cwd": "/tmp/demo", "prompt": prompt}, time.monotonic() + 5, client="gemini")
    assert calls == []


def test_prompt_truncates_and_suppresses_empty_output(monkeypatch, capsys):
    hook = _load_hook()
    hook._finished = False
    seen = []
    monkeypatch.setattr(hook, "project_identity", lambda cwd, timeout, update_cache=False: ("demo", ["r1"], False))

    def fake_rpc(op, args, deadline, newer=None):
        seen.append((op, args))
        return ""

    monkeypatch.setattr(hook, "rpc", fake_rpc)
    long_prompt = "a" * (hook.PROMPT_MAX_CHARS + 500)
    hook.main("prompt", {"session_id": "s1", "cwd": "/tmp/demo", "prompt": long_prompt}, time.monotonic() + 5, client="codex")
    assert seen == [
        ("hook_prompt", {"project_key": "demo", "session_id": "s1", "prompt": "a" * hook.PROMPT_MAX_CHARS})
    ]
    assert capsys.readouterr().out == ""


def test_session_start_forwards_source(monkeypatch, capsys):
    hook = _load_hook()
    hook._finished = False
    calls = []
    monkeypatch.setattr(hook, "project_identity", lambda cwd, timeout, update_cache=False: ("demo", ["r1"], False))

    def fake_rpc(op, args, deadline, newer=None):
        calls.append((op, args, newer))
        return "<memd-context>ok</memd-context>"

    monkeypatch.setattr(hook, "rpc", fake_rpc)
    hook.main(
        "session-start",
        {"session_id": "s1", "cwd": "/tmp/demo", "source": "compact"},
        time.monotonic() + 5,
        client="codex",
    )
    assert calls == [
        (
            "hook_session_start",
            {"project_key": "demo", "session_id": "s1"},
            {"repo_ids": ["r1"], "source": "compact"},
        )
    ]
    out = json.loads(capsys.readouterr().out)
    assert out["hookSpecificOutput"]["hookEventName"] == "SessionStart"


@pytest.mark.parametrize("client", ["gemini", "codex"])
@pytest.mark.parametrize("event", ["pre-compact", "session-end"])
def test_non_claude_queue_events_subprocess_exit_zero(tmp_path: Path, client: str, event: str):
    env = {
        **os.environ,
        "XDG_CACHE_HOME": str(tmp_path),
        "MEMD_RPC_URL": "http://127.0.0.1:1/api/rpc",
        "MEMD_TOKEN_FILE": "/nonexistent/token",
    }
    res = subprocess.run(
        [sys.executable, str(HOOK_PATH), "--client", client, event],
        input=json.dumps({"session_id": "t", "cwd": str(HOOK_PATH.parent), "transcript_path": "/tmp/t.jsonl"}),
        text=True,
        capture_output=True,
        env=env,
        timeout=10,
    )
    assert res.returncode == 0
    assert f"memd hook ({client}:{event}) skipped" in res.stderr
    assert res.stdout == ""


@pytest.mark.parametrize("client,label", [("claude", "prompt"), ("gemini", "gemini:prompt"), ("codex", "codex:prompt")])
def test_prompt_fails_open_without_stdout(tmp_path: Path, client: str, label: str):
    env = {
        **os.environ,
        "XDG_CACHE_HOME": str(tmp_path),
        "MEMD_RPC_URL": "http://127.0.0.1:1/api/rpc",
        "MEMD_TOKEN_FILE": "/nonexistent/token",
    }
    argv = [sys.executable, str(HOOK_PATH)] + ([] if client == "claude" else ["--client", client]) + ["prompt"]
    res = subprocess.run(
        argv,
        input=json.dumps({"session_id": "t", "cwd": str(HOOK_PATH.parent), "prompt": "How do I run memd tests?"}),
        text=True,
        capture_output=True,
        env=env,
        timeout=10,
    )
    assert res.returncode == 0
    assert f"memd hook ({label}) skipped" in res.stderr
    assert res.stdout == ""
