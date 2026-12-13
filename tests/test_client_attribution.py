"""Tests for memd.client dynamic client attribution and sanitization."""

import ast
from pathlib import Path
from types import SimpleNamespace

from memd import client

SERVER_PATH = Path(__file__).resolve().parent.parent / "memd" / "server.py"


def test_sanitize_source_normalizes_bounds_and_blocks_secrets():
    assert client.sanitize_source("Claude Code") == "claude-code"
    assert client.sanitize_source("  Gemini_CLI/2.0  ") == "gemini_cli-2.0"
    assert client.sanitize_source("Antigravity\r\nInjected") == "antigravity-injected"
    assert client.sanitize_source("   ") == "mcp"
    assert client.sanitize_source("!!!") == "mcp"
    assert client.sanitize_source(None) == "mcp"
    assert client.sanitize_source(123, default="manual") == "manual"

    # Length cap + trailing separator strip after truncation
    assert len(client.sanitize_source("a" * 100)) == client.MAX_SOURCE_LEN
    assert client.sanitize_source("a" * 63 + "-b") == "a" * 63

    # Secret-shaped strings must never be persisted as client attribution
    assert client.sanitize_source("ghp_" + "A1b2C3d4" * 5) == "mcp"
    assert client.sanitize_source("sk-ant-api03-" + "aB_1-cD" * 4) == "mcp"
    assert client.sanitize_source("AKIAIOSFODNN7EXAMPLE") == "mcp"


def test_resolve_rpc_source_precedence():
    assert client.resolve_rpc_source("custom-bot", "Gemini CLI") == "custom-bot"
    assert client.resolve_rpc_source(None, "Gemini CLI") == "gemini-cli"
    assert client.resolve_rpc_source("   ", "Gemini CLI") == "gemini-cli"
    assert client.resolve_rpc_source(None, None) == "manual"
    assert client.resolve_rpc_source("!!!", "   ") == "manual"


def test_resolve_mcp_source_precedence():
    # 1. X-Memd-Client header wins over clientInfo.name
    ctx = SimpleNamespace(
        headers={"X-Memd-Client": "Codex CLI"},
        session=SimpleNamespace(client_params=SimpleNamespace(client_info=SimpleNamespace(name="claude-code"))),
    )
    assert client.resolve_mcp_source(ctx) == "codex-cli"

    # 2. Falls back to clientInfo.name when header absent or blank
    ctx_info = SimpleNamespace(
        headers={"X-Memd-Client": "   "},
        session=SimpleNamespace(client_params=SimpleNamespace(client_info=SimpleNamespace(name="Gemini CLI"))),
    )
    assert client.resolve_mcp_source(ctx_info) == "gemini-cli"

    # 3. Also supports empty ctx.headers -> request_context.request.headers and request_context.session
    ctx_req = SimpleNamespace(
        headers={},
        request_context=SimpleNamespace(request=SimpleNamespace(headers={"x-memd-client": "Open-WebUI"})),
    )
    assert client.resolve_mcp_source(ctx_req) == "open-webui"

    ctx_camel = SimpleNamespace(
        headers={},
        request_context=SimpleNamespace(
            session=SimpleNamespace(client_params=SimpleNamespace(clientInfo=SimpleNamespace(name="Antigravity")))
        ),
    )
    assert client.resolve_mcp_source(ctx_camel) == "antigravity"

    # 4. Falls back to "mcp" when neither is available or ctx raises
    class _BrokenCtx:
        @property
        def headers(self):
            raise ValueError("outside request")

        @property
        def session(self):
            raise ValueError("outside request")

    assert client.resolve_mcp_source(None) == "mcp"
    assert client.resolve_mcp_source(_BrokenCtx()) == "mcp"


def test_memd_save_declares_unparameterized_context_import():
    """Guard against moving Context under TYPE_CHECKING or parameterizing Context[...]."""
    tree = ast.parse(SERVER_PATH.read_text(encoding="utf-8"))
    top_imports = {
        alias.name
        for node in tree.body
        if isinstance(node, ast.ImportFrom) and node.module == "mcp.server.mcpserver"
        for alias in node.names
    }
    assert "Context" in top_imports

    save_fn = next(
        (n for n in tree.body if isinstance(n, ast.AsyncFunctionDef) and n.name == "memd_save"),
        None,
    )
    assert save_fn is not None
    ctx_arg = next((a for a in save_fn.args.args if a.arg == "ctx"), None)
    assert ctx_arg is not None and ctx_arg.annotation is not None
    ann_src = ast.unparse(ctx_arg.annotation)
    assert ann_src in ("Context", "Context | None")
