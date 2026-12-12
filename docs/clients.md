# Connecting Clients to `memd`

`memd` was built with Claude Code as its primary client, but its core APIs are
client-agnostic:

- **MCP Streamable HTTP (`http://127.0.0.1:7811/mcp`)** — Works with any client
  that supports Streamable HTTP MCP servers and custom `Authorization` headers.
  Exposes all 13 `memd_*` tools and the `daydream` MCP prompt.
- **JSON RPC (`http://127.0.0.1:7811/api/rpc`)** — Works with any model, SDK, or
  script (Ollama, Gemini API, OpenAI API, shell scripts) over plain HTTP JSON.

**Claude Code–specific features:** `hooks/memd_hook.py` (automatic
`SessionStart` / `UserPromptSubmit` / `SessionEnd` hooks) and reading
`~/.claude/projects` transcripts for the inbox are specific to Claude Code's
hook and transcript formats. Other clients can still replicate session/prompt
recall by calling `hook_session_start` and `hook_prompt` on `/api/rpc`. Note
also that memories saved through MCP `memd_save` currently record
`source="claude"`, whereas `/api/rpc` `save` defaults to `source="manual"` and
accepts a custom `source` string.

> **Security note:** `memd` binds only to `127.0.0.1:7811`, requires
> `Authorization: Bearer <token>` on `/mcp` and `/api/rpc`, and enforces
> loopback-only `Host` / `Origin` headers (`127.0.0.1`, `localhost`, `[::1]`)
> on `/mcp` for DNS-rebinding protection. Keep it local-only.

---

## Claude Code

```bash
claude mcp add --scope user --transport http memd http://127.0.0.1:7811/mcp \
  --header "Authorization: Bearer $(cat /opt/memd/secrets/api_token)"
```

This stores the token in `~/.claude.json` (keep mode `0600`, and re-run after
rotating `/opt/memd/secrets/api_token`). See
[README.md](../README.md#5-install-the-claude-code-hooks) for optional
lifecycle hooks (`hooks/memd_hook.py`) and [Prompts](../README.md#prompts) for
`/mcp__memd__daydream`.

---

## Gemini CLI & Antigravity

**Gemini CLI** (`~/.gemini/settings.json`) uses `"httpUrl"` for Streamable HTTP:

```json
{
  "mcpServers": {
    "memd": {
      "httpUrl": "http://127.0.0.1:7811/mcp",
      "headers": {
        "Authorization": "Bearer ${MEMD_API_TOKEN}"
      }
    }
  }
}
```

**Antigravity** (`mcp_config.json`) uses `"serverUrl"` instead of `"httpUrl"`:

```json
{
  "mcpServers": {
    "memd": {
      "serverUrl": "http://127.0.0.1:7811/mcp",
      "headers": {
        "Authorization": "Bearer ${MEMD_API_TOKEN}"
      }
    }
  }
}
```

Scope the token per invocation rather than exporting it globally in shell
profiles (e.g., `MEMD_API_TOKEN="$(cat /opt/memd/secrets/api_token)" gemini`),
or keep the config file mode `0600` if your client does not expand env vars in
JSON.

---

## ChatGPT & OpenAI Codex CLI

### Codex CLI

Codex CLI supports Streamable HTTP MCP servers in `~/.codex/config.toml`:

```toml
[mcp_servers.memd]
url = "http://127.0.0.1:7811/mcp"
bearer_token_env_var = "MEMD_API_TOKEN"
```

Launch with the token scoped to the process:
`MEMD_API_TOKEN="$(cat /opt/memd/secrets/api_token)" codex`.

### ChatGPT (Web / Desktop)

ChatGPT's cloud MCP connectors require a publicly reachable HTTPS endpoint.
Because `memd` is intentionally local-only (bound to `127.0.0.1` with loopback
`Host`/`Origin` enforcement on `/mcp`), **direct connection from ChatGPT's
cloud service is not supported**—do not expose `:7811` over a public reverse
proxy or tunnel, as it uses plaintext HTTP with a static bearer token. To use
`memd` with OpenAI models locally, use Codex CLI, a local MCP-capable client
(Cursor, Cline, Continue, Goose), or call `/api/rpc` from your own OpenAI API
wrapper.

---

## Ollama & Local Models

Ollama is an inference server rather than an MCP client, so connect `memd` in
one of two ways:

### 1. Via an MCP-capable frontend backed by Ollama

Any MCP host that supports Ollama models and Streamable HTTP MCP servers can
connect directly to `http://127.0.0.1:7811/mcp` with
`Authorization: Bearer <token>`, including **OpenCode / Crush**, **Cline**,
**Continue**, **Goose**, **Cursor**, **Windsurf**, and **Open WebUI**.

Generic MCP server parameters:

| Setting | Value |
|---------|-------|
| Transport | Streamable HTTP (`http`) |
| URL | `http://127.0.0.1:7811/mcp` |
| Header | `Authorization: Bearer <token from /opt/memd/secrets/api_token>` |

**Dockerized frontends (e.g., Open WebUI):** A bridge-networked container
cannot reach the host's `127.0.0.1:7811`, and connecting via
`host.docker.internal` or a Docker service name will fail `memd`'s loopback
`Host`-header check (`421 Invalid Host header`). On Linux, run the frontend
with `network_mode: host` (or natively on the host) so
`http://127.0.0.1:7811/mcp` works without widening `memd`'s bind address. For
Open WebUI (`v0.6.31+`), add it under **Admin Panel → Settings → External
Tools** as type **MCP (Streamable HTTP)**.

**Stdio-only MCP clients:** Use a local `mcp-remote` bridge with `--allow-http`
for plaintext loopback (e.g., `mcp-remote@<pinned-version> http://127.0.0.1:7811/mcp --allow-http --header "Authorization: Bearer ..."`).
Pin a specific `mcp-remote` version rather than running unpinned `npx`, and
avoid passing raw tokens in long-lived CLI arguments on multi-user hosts.

### 2. Directly via `/api/rpc` in custom scripts (Ollama, Gemini API, OpenAI API)

For custom agents or scripts talking to Ollama (`http://127.0.0.1:11434`), the
Gemini API, or the OpenAI API, call `POST http://127.0.0.1:7811/api/rpc`
directly (bypassing `http_proxy` so the Bearer token never leaves loopback):

```python
import json, urllib.error, urllib.request
from pathlib import Path

TOKEN = Path("/opt/memd/secrets/api_token").read_text().strip()
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))

def memd_rpc(op: str, args: dict | None = None):
    req = urllib.request.Request(
        "http://127.0.0.1:7811/api/rpc",
        data=json.dumps({"op": op, "args": args or {}}).encode(),
        headers={
            "Authorization": f"Bearer {TOKEN}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    try:
        with OPENER.open(req, timeout=5) as resp:
            return json.load(resp)["result"]
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"memd RPC HTTP {exc.code}: {exc.read().decode(errors='replace')}") from None

# Recall a formatted <memd-recall> block (returns "" for prompts < 15 chars,
# '/'-prefixed commands, below-threshold matches, or items already injected for
# this session_id within 7 days; pass session_id=None to disable deduplication).
recall = memd_rpc("hook_prompt", {
    "project_key": "my-project",
    "session_id": None,
    "prompt": "How do we deploy the database migrations?",
})

# Or run a direct hybrid search, which returns a list[dict] (memories with
# `excerpt`, documents with untrusted-wrapped `content`) to format into your prompt.
hits = memd_rpc("search", {"query": "database migrations", "scope": "project:my-project", "k": 5})
```

Guard `if recall:` before injecting the `<memd-recall>` string, and format or
serialize `hits` before adding them to your Ollama, Gemini, or OpenAI prompt.
See [reference.md](reference.md) for all 19 RPC ops and MCP tool parameters (and
`memd/service.py` for RPC-only op signatures).
