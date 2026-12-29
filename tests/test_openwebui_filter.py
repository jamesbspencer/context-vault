"""Unit tests for Open WebUI filter function and MEMD_EXTRA_ALLOWED_HOSTS."""

from __future__ import annotations

import asyncio
import importlib.util
import io
import json
import logging
import sys
import types
import urllib.error
from pathlib import Path
from unittest.mock import patch

import pytest

ROOT = Path(__file__).resolve().parent.parent
FILTER_PATH = ROOT / "integrations" / "openwebui" / "memd_filter.py"
CONFIG_PATH = ROOT / "memd" / "config.py"
SERVER_PATH = ROOT / "memd" / "server.py"


def _load_config_module():
    """Load memd/config.py without requiring psycopg in bare test envs."""
    saved = {k: sys.modules.get(k) for k in ("psycopg", "psycopg.conninfo")}
    if "psycopg.conninfo" not in sys.modules:
        try:
            import psycopg.conninfo  # noqa: F401
        except ImportError:
            psycopg_mod = types.ModuleType("psycopg")
            conninfo_mod = types.ModuleType("psycopg.conninfo")
            conninfo_mod.make_conninfo = lambda **kw: " ".join(f"{k}={v}" for k, v in kw.items())
            psycopg_mod.conninfo = conninfo_mod
            sys.modules["psycopg"] = psycopg_mod
            sys.modules["psycopg.conninfo"] = conninfo_mod
    try:
        spec = importlib.util.spec_from_file_location("memd_config_under_test", CONFIG_PATH)
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        sys.modules["memd_config_under_test"] = mod
        spec.loader.exec_module(mod)
        return mod
    finally:
        sys.modules.pop("memd_config_under_test", None)
        for key, prev in saved.items():
            if prev is None:
                sys.modules.pop(key, None)
            else:
                sys.modules[key] = prev


def _load_build_allowed_hosts():
    """Execute DEFAULT_ALLOWED_HOSTS + build_allowed_hosts from memd/server.py without web deps."""
    import ast

    tree = ast.parse(SERVER_PATH.read_text(encoding="utf-8"), filename=str(SERVER_PATH))
    selected: list[ast.stmt] = []
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == "DEFAULT_ALLOWED_HOSTS" for t in node.targets
        ):
            selected.append(node)
        elif isinstance(node, ast.FunctionDef) and node.name == "build_allowed_hosts":
            selected.append(node)
    mod_ast = ast.Module(body=selected, type_ignores=[])
    ns: dict = {}
    exec(compile(mod_ast, str(SERVER_PATH), "exec"), ns)
    return ns["build_allowed_hosts"]


config = _load_config_module()
build_allowed_hosts = _load_build_allowed_hosts()


def _load_filter_module():
    # Supply a minimal pydantic shim only if pydantic is absent in a bare test env.
    injected = False
    if "pydantic" not in sys.modules:
        try:
            import pydantic  # noqa: F401
        except ImportError:
            mod = types.ModuleType("pydantic")

            class _Field:
                def __init__(self, default=None, **_kwargs):
                    self.default = default

            class _BaseModel:
                def __init__(self, **kwargs):
                    for cls in reversed(type(self).__mro__):
                        for key, val in cls.__dict__.items():
                            if key.startswith("_"):
                                continue
                            if isinstance(val, _Field):
                                setattr(self, key, kwargs.get(key, val.default))
                    for key, val in kwargs.items():
                        setattr(self, key, val)

            mod.BaseModel = _BaseModel
            mod.Field = lambda default=None, **kw: _Field(default=default, **kw)
            sys.modules["pydantic"] = mod
            injected = True
    try:
        spec = importlib.util.spec_from_file_location("memd_openwebui_filter", FILTER_PATH)
        assert spec and spec.loader
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    finally:
        if injected:
            sys.modules.pop("pydantic", None)


owui = _load_filter_module()


class _FakeResp:
    def __init__(self, payload: dict):
        self._buf = io.BytesIO(json.dumps(payload).encode("utf-8"))

    def read(self, *args, **kwargs):
        return self._buf.read(*args, **kwargs)

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False


# ── MEMD_EXTRA_ALLOWED_HOSTS (server config) ───────────────────────────────


def test_parse_extra_allowed_hosts_valid_and_dedup():
    assert config.parse_extra_allowed_hosts("") == ()
    assert config.parse_extra_allowed_hosts("memd-internal:*, MEMD-INTERNAL:*, memd-internal:07811, [::1]:8080") == (
        "memd-internal:*",
        "memd-internal:7811",
        "[::1]:8080",
    )


@pytest.mark.parametrize(
    "bad",
    [
        "*",
        "*:7811",
        "http://memd-internal:7811",
        "memd-internal/mcp",
        "user@memd-internal:7811",
        "memd-internal:99999",
        "memd-internal:0",
        "memd-internal\n",
        "a..b",
        "[:::]",
        "[99999]",
    ],
)
def test_parse_extra_allowed_hosts_rejects_bad(bad):
    with pytest.raises(ValueError):
        config.parse_extra_allowed_hosts(bad)


def test_build_allowed_hosts_keeps_loopback_defaults():
    hosts = build_allowed_hosts(("memd-internal:*", "localhost:*"))
    assert hosts == ["127.0.0.1:*", "localhost:*", "[::1]:*", "memd-internal:*"]
    src = SERVER_PATH.read_text(encoding="utf-8")
    assert "allowed_hosts = build_allowed_hosts(settings.extra_allowed_hosts)" in src
    assert "allowed_hosts=allowed_hosts" in src


# ── Open WebUI Filter URL validation & transport ───────────────────────────


def test_validate_rpc_url_loopback_and_allowlist():
    assert owui.validate_rpc_url("http://127.0.0.1:7811/api/rpc") == "http://127.0.0.1:7811/api/rpc"
    assert owui.validate_rpc_url("http://localhost:7811/api/rpc") == "http://localhost:7811/api/rpc"
    assert owui.validate_rpc_url("http://[::1]:7811/api/rpc") == "http://[::1]:7811/api/rpc"
    assert (
        owui.validate_rpc_url("http://memd-internal:7811/api/rpc", frozenset({"memd-internal"}))
        == "http://memd-internal:7811/api/rpc"
    )
    with pytest.raises(ValueError):
        owui.validate_rpc_url("http://memd-internal:7811/api/rpc", frozenset())
    with pytest.raises(ValueError):
        owui.validate_rpc_url("http://evil.example.com/api/rpc", frozenset({"memd-internal"}))


@pytest.mark.parametrize(
    "bad_url",
    [
        "file:///etc/passwd",
        "http://user:pass@127.0.0.1:7811/api/rpc",
        "http://127.0.0.1:7811/api/rpc\r\nX-Test: 1",
        "http://127.0.0.1:99999/api/rpc",
    ],
)
def test_validate_rpc_url_rejects_unsafe(bad_url):
    with pytest.raises(ValueError):
        owui.validate_rpc_url(bad_url, frozenset({"memd-internal"}))


def test_no_redirect_handler_blocks_redirects():
    handler = owui._NoRedirectHandler()
    with pytest.raises(urllib.error.URLError):
        handler.redirect_request(None, None, 302, "Found", {}, "http://evil.example.com/")


# ── Scope resolution & message parsing ─────────────────────────────────────


def test_resolve_scope_precedence():
    body = {"model": "qwen3-coder"}
    # Default fallback
    assert owui.resolve_scope(body, None, default_scope="global", model_scopes_raw="") == "global"

    # Model metadata tag
    meta_model_tag = {"model": {"info": {"meta": {"tags": [{"name": "memd:scope:project:from-meta"}]}}}}
    assert owui.resolve_scope(body, meta_model_tag, default_scope="global") == "project:from-meta"

    # model_scopes Valve (beats model meta tag)
    assert (
        owui.resolve_scope(
            body,
            meta_model_tag,
            default_scope="global",
            model_scopes_raw="qwen3-coder=project:context-vault",
        )
        == "project:context-vault"
    )

    # JSON model_scopes Valve (case-insensitive model id)
    assert (
        owui.resolve_scope(
            {"model": "QWEN3-CODER"},
            meta_model_tag,
            default_scope="global",
            model_scopes_raw='{"qwen3-coder": "project:json-proj"}',
        )
        == "project:json-proj"
    )

    # Chat tag (highest priority, beats model_scopes Valve)
    chat_tag_meta = {"tags": ["memd:chat-proj"], **meta_model_tag}
    assert (
        owui.resolve_scope(
            body,
            chat_tag_meta,
            default_scope="global",
            model_scopes_raw="qwen3-coder=project:context-vault",
        )
        == "project:chat-proj"
    )

    # Invalid tag is ignored and falls through cleanly
    bad_meta = {"tags": ["memd:bad/scope", "unrelated"]}
    assert owui.resolve_scope(body, bad_meta, default_scope="project:fallback") == "project:fallback"


def test_parse_allowed_hosts_rejects_invalid_tokens():
    assert owui.parse_allowed_hosts("memd-internal, [::1]") == frozenset({"memd-internal", "::1"})
    for bad in ("*", "memd internal", "memd?x", "a..b", "[:::]", "memd:7811"):
        with pytest.raises(ValueError):
            owui.parse_allowed_hosts(bad)


def test_resolve_scope_tag_variants_and_invalid_default(caplog):
    assert owui.resolve_scope({}, {"tags": ["memd:global"]}) == "global"
    assert owui.resolve_scope({}, {"tags": ["memd:scope:global"]}) == "global"
    assert owui.resolve_scope({}, {"tags": ["memd:project:my-app"]}) == "project:my-app"
    assert owui.resolve_scope({}, {"tags": ["memd:scope:project:my-app"]}) == "project:my-app"
    assert owui.resolve_scope({}, {"tags": ["memd:my-app"]}) == "project:my-app"
    with caplog.at_level(logging.WARNING, logger="memd.openwebui"):
        assert owui.resolve_scope({}, None, default_scope="proj:bad") == "global"
    assert "invalid default_scope" in caplog.text


def test_inject_system_block_preserves_leading_system_prompt():
    msgs = [
        {"role": "system", "content": "Primary system prompt."},
        {"role": "user", "content": "Hello"},
    ]
    owui._inject_system_block(msgs, "<memd-context>\nfact\n</memd-context>")
    assert msgs[0]["content"] == "Primary system prompt."
    assert msgs[1]["role"] == "system"
    assert "<memd-context>" in msgs[1]["content"]
    # Duplicate marker is skipped even if text differs slightly.
    owui._inject_system_block(msgs, "<memd-context>\nupdated fact\n</memd-context>")
    assert len(msgs) == 3


def test_read_token_file_rejects_symlink_and_oversized(tmp_path):
    good = tmp_path / "tok"
    good.write_text("valid-token-123\n", encoding="utf-8")
    assert owui._read_token_file(str(good)) == "valid-token-123"

    link = tmp_path / "tok_link"
    link.symlink_to(good)
    with pytest.raises(OSError):
        owui._read_token_file(str(link))

    big = tmp_path / "big"
    big.write_text("x" * (owui.MAX_TOKEN_BYTES + 10), encoding="utf-8")
    assert owui._read_token_file(str(big)) == ""

    bad_ws = tmp_path / "ws"
    bad_ws.write_text("tok with space", encoding="utf-8")
    assert owui._read_token_file(str(bad_ws)) == ""


def test_inlet_global_scope_sets_scope_unknown_and_preserves_system_prompt():
    filt = owui.Filter()
    filt.valves.api_token = "tok"
    calls: list[tuple[str, dict]] = []

    def fake_open(req, timeout=3.0):
        payload = json.loads(req.data.decode("utf-8"))
        calls.append((payload["op"], payload["args"]))
        if payload["op"] == "hook_session_start":
            return _FakeResp({"result": "<memd-context>\nglobal ctx\n</memd-context>"})
        return _FakeResp({"result": "<memd-recall>\nglobal fact\n</memd-recall>"})

    body = {
        "model": "m",
        "messages": [
            {"role": "system", "content": "Be helpful."},
            {"role": "user", "content": "Tell me about my global working preferences."},
        ],
    }
    with patch.object(owui._OPENER, "open", side_effect=fake_open):
        out = asyncio.run(filt.inlet(body, __metadata__={"chat_id": "g1"}))

    by_op = dict(calls)
    assert by_op["hook_session_start"]["project_key"] is None
    assert by_op["hook_prompt"]["project_key"] is None
    assert by_op["hook_prompt"]["scope_unknown"] is True
    assert out["messages"][0]["content"] == "Be helpful."
    assert out["messages"][1]["role"] == "system"
    assert "<memd-context>" in out["messages"][1]["content"]
    assert "<memd-recall>" in out["messages"][1]["content"]


def test_rpc_rejects_oversized_response():
    filt = owui.Filter()
    huge = b'{"result": "' + b"a" * (owui.MAX_RESPONSE_BYTES + 10) + b'"}'

    class _HugeResp:
        def read(self, n=-1):
            return huge[:n] if n >= 0 else huge

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

    with patch.object(owui._OPENER, "open", return_value=_HugeResp()):
        with pytest.raises(ValueError, match="size limit"):
            filt._rpc("hook_prompt", {}, url="http://127.0.0.1:7811/api/rpc", token="tok")


def test_extract_text_plain_and_multimodal():
    assert owui.extract_text("hello world") == "hello world"
    assert (
        owui.extract_text(
            [
                {"type": "text", "text": "first line"},
                {"type": "image_url", "image_url": {"url": "data:image/png;base64,..."}},
                {"type": "text", "text": "second line"},
            ]
        )
        == "first line\nsecond line"
    )


# ── Inlet / outlet end-to-end (mocked HTTP) ────────────────────────────────


def test_inlet_first_turn_and_follow_up():
    filt = owui.Filter()
    filt.valves.api_token = "super-secret-token"
    filt.valves.model_scopes = "dev-model=project:context-vault"

    calls: list[tuple[str, dict, dict]] = []

    def fake_open(req, timeout=3.0):
        payload = json.loads(req.data.decode("utf-8"))
        headers = {k.lower(): v for k, v in req.header_items()}
        calls.append((payload["op"], payload["args"], headers))
        if payload["op"] == "hook_session_start":
            return _FakeResp({"result": "<memd-context>\nmemd scope for this project: project:context-vault\n</memd-context>"})
        return _FakeResp({"result": "<memd-recall>\nrelevant fact\n</memd-recall>"})

    body1 = {
        "model": "dev-model",
        "messages": [{"role": "user", "content": "How do we run database migrations in memd?"}],
    }
    with patch.object(owui._OPENER, "open", side_effect=fake_open):
        out1 = asyncio.run(filt.inlet(body1, __metadata__={"chat_id": "chat-1"}))

    # hook_session_start and hook_prompt run concurrently via asyncio.to_thread;
    # assert by op name rather than thread scheduling arrival order.
    by_op = {op: (args, headers) for op, args, headers in calls}
    assert set(by_op) == {"hook_session_start", "hook_prompt"}
    assert by_op["hook_session_start"][0] == {"project_key": "context-vault", "session_id": None}
    assert by_op["hook_session_start"][1]["x-memd-client"] == "open-webui"
    assert by_op["hook_prompt"][0]["project_key"] == "context-vault"
    assert by_op["hook_prompt"][0]["session_id"] is None
    assert out1["messages"][0]["role"] == "system"
    assert "<memd-context>" in out1["messages"][0]["content"]
    assert "<memd-recall>" in out1["messages"][0]["content"]
    assert out1["messages"][1]["role"] == "user"

    # Second turn (default valves): both hook_session_start and hook_prompt run with
    # session_id=None because Open WebUI filter injections are ephemeral.
    calls.clear()
    body2 = {
        "model": "dev-model",
        "messages": [
            {"role": "user", "content": "How do we run database migrations in memd?"},
            {"role": "assistant", "content": "They run automatically at startup."},
            {"role": "user", "content": "What about restoring a pg_dump backup?"},
        ],
    }
    with patch.object(owui._OPENER, "open", side_effect=fake_open):
        out2 = asyncio.run(filt.inlet(body2, __metadata__={"chat_id": "chat-1"}))

    by_op2 = {op: args for op, args, _ in calls}
    assert set(by_op2) == {"hook_session_start", "hook_prompt"}
    assert by_op2["hook_session_start"]["session_id"] is None
    assert by_op2["hook_prompt"]["session_id"] is None
    assert out2["messages"][0]["role"] == "system"
    assert "<memd-context>" in out2["messages"][0]["content"]
    assert "<memd-recall>" in out2["messages"][0]["content"]


def test_inlet_dedup_and_first_turn_only_valves():
    filt = owui.Filter()
    filt.valves.api_token = "tok"
    filt.valves.dedup_per_session = True
    filt.valves.session_start_every_turn = False
    calls: list[tuple[str, dict]] = []

    def fake_open(req, timeout=3.0):
        payload = json.loads(req.data.decode("utf-8"))
        calls.append((payload["op"], payload["args"]))
        if payload["op"] == "hook_session_start":
            return _FakeResp({"result": "<memd-context>\nctx\n</memd-context>"})
        return _FakeResp({"result": "<memd-recall>\nfact\n</memd-recall>"})

    body1 = {
        "model": "m",
        "messages": [{"role": "user", "content": "How do we run database migrations in memd?"}],
    }
    with patch.object(owui._OPENER, "open", side_effect=fake_open):
        asyncio.run(filt.inlet(body1, __metadata__={"chat_id": "chat-42"}))

    by_op1 = dict(calls)
    assert by_op1["hook_session_start"]["session_id"] == "chat-42"
    assert by_op1["hook_prompt"]["session_id"] == "chat-42"

    calls.clear()
    body2 = {
        "model": "m",
        "messages": [
            {"role": "user", "content": "How do we run database migrations in memd?"},
            {"role": "assistant", "content": "They run automatically at startup."},
            {"role": "user", "content": "What about restoring a pg_dump backup?"},
        ],
    }
    with patch.object(owui._OPENER, "open", side_effect=fake_open):
        out2 = asyncio.run(filt.inlet(body2, __metadata__={"chat_id": "chat-42"}))

    assert [c[0] for c in calls] == ["hook_prompt"]
    assert calls[0][1]["session_id"] == "chat-42"
    assert "<memd-recall>" in out2["messages"][0]["content"]
    assert "<memd-context>" not in out2["messages"][0]["content"]


def test_inlet_skips_short_and_slash_prompts_on_followup():
    filt = owui.Filter()
    filt.valves.api_token = "tok"
    filt.valves.session_start_every_turn = False
    body = {
        "model": "m",
        "messages": [
            {"role": "user", "content": "first long enough message"},
            {"role": "assistant", "content": "ok"},
            {"role": "user", "content": "/help"},
        ],
    }
    with patch.object(owui._OPENER, "open") as mock_open:
        out = asyncio.run(filt.inlet(body, __metadata__={"chat_id": "c"}))
    mock_open.assert_not_called()
    assert out["messages"] == body["messages"]


def test_inlet_default_valves_short_and_slash_followup():
    filt = owui.Filter()
    filt.valves.api_token = "tok"
    calls: list[str] = []

    def fake_open(req, timeout=3.0):
        payload = json.loads(req.data.decode("utf-8"))
        calls.append(payload["op"])
        return _FakeResp({"result": "<memd-context>\nctx\n</memd-context>"})

    slash_body = {
        "model": "m",
        "messages": [
            {"role": "user", "content": "first long enough message"},
            {"role": "assistant", "content": "ok"},
            {"role": "user", "content": "/help"},
        ],
    }
    with patch.object(owui._OPENER, "open", side_effect=fake_open):
        out = asyncio.run(filt.inlet(slash_body, __metadata__={"chat_id": "c"}))
    assert calls == []
    assert out["messages"] == slash_body["messages"]

    short_body = {
        "model": "m",
        "messages": [
            {"role": "user", "content": "first long enough message"},
            {"role": "assistant", "content": "ok"},
            {"role": "user", "content": "thanks"},
        ],
    }
    with patch.object(owui._OPENER, "open", side_effect=fake_open):
        out = asyncio.run(filt.inlet(short_body, __metadata__={"chat_id": "c"}))
    assert calls == ["hook_session_start"]
    assert "<memd-context>" in out["messages"][0]["content"]


def test_inlet_inject_session_start_false_and_blank_chat_id():
    filt = owui.Filter()
    filt.valves.api_token = "tok"
    filt.valves.inject_session_start = False
    filt.valves.dedup_per_session = True
    calls: list[tuple[str, dict]] = []

    def fake_open(req, timeout=3.0):
        payload = json.loads(req.data.decode("utf-8"))
        calls.append((payload["op"], payload["args"]))
        return _FakeResp({"result": "<memd-recall>\nfact\n</memd-recall>"})

    body = {
        "model": "m",
        "messages": [{"role": "user", "content": "Tell me about database migrations in memd."}],
    }
    with patch.object(owui._OPENER, "open", side_effect=fake_open):
        asyncio.run(filt.inlet(body, __metadata__={"chat_id": "   "}))

    assert [op for op, _ in calls] == ["hook_prompt"]
    assert calls[0][1]["session_id"] is None


def test_filter_new_blocks_preserves_recall_when_context_exists():
    msgs = [
        {"role": "system", "content": "<memd-context>\nold\n</memd-context>"},
        "non-dict-ignored",
        {"role": "user", "content": "hello"},
    ]
    blocks = ["<memd-context>\nnew\n</memd-context>", "<memd-recall>\nfact\n</memd-recall>"]
    assert owui._filter_new_blocks(msgs, blocks) == ["<memd-recall>\nfact\n</memd-recall>"]
    owui._inject_system_block(msgs, "<memd-recall>\nfact\n</memd-recall>")
    assert msgs[1]["role"] == "system"
    assert "<memd-recall>" in msgs[1]["content"]


def test_inlet_partial_failure_keeps_surviving_block(caplog):
    filt = owui.Filter()
    filt.valves.api_token = "tok"

    def fake_open(req, timeout=3.0):
        payload = json.loads(req.data.decode("utf-8"))
        if payload["op"] == "hook_session_start":
            raise RuntimeError("boom")
        return _FakeResp({"result": "<memd-recall>\nstill works\n</memd-recall>"})

    body = {
        "model": "m",
        "messages": [{"role": "user", "content": "How do we restore a pg_dump backup safely?"}],
    }
    with caplog.at_level(logging.WARNING, logger="memd.openwebui"):
        with patch.object(owui._OPENER, "open", side_effect=fake_open):
            out = asyncio.run(filt.inlet(body, __metadata__={"chat_id": "c"}))

    assert out["messages"][0]["role"] == "system"
    assert "<memd-recall>" in out["messages"][0]["content"]
    assert "<memd-context>" not in out["messages"][0]["content"]
    assert "hook_session_start failed (RuntimeError)" in caplog.text


def test_inlet_fails_open_without_leaking_token(caplog):
    filt = owui.Filter()
    filt.valves.api_token = "top-secret-value-never-log"
    body = {
        "model": "m",
        "messages": [{"role": "user", "content": "How do we deploy memd safely with Docker?"}],
    }
    http_err = urllib.error.HTTPError(
        url="http://memd-internal:7811/api/rpc",
        code=401,
        msg="Unauthorized",
        hdrs={},
        fp=io.BytesIO(b'{"error":"unauthorized"}'),
    )
    with caplog.at_level(logging.WARNING, logger="memd.openwebui"):
        with patch.object(owui._OPENER, "open", side_effect=http_err):
            out = asyncio.run(filt.inlet(body, __metadata__={"chat_id": "c"}))

    assert out["messages"] == body["messages"]
    assert "top-secret-value-never-log" not in caplog.text


def test_outlet_is_passthrough():
    filt = owui.Filter()
    body = {"messages": [{"role": "assistant", "content": "unchanged"}]}
    assert asyncio.run(filt.outlet(body)) is body
