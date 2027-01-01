# Connecting Clients to `memd`

`memd` was built with Claude Code as its primary client, but its core APIs are
client-agnostic:

- **MCP Streamable HTTP (`http://127.0.0.1:7811/mcp`)** — Works with any client
  that supports Streamable HTTP MCP servers and custom `Authorization` headers.
  Exposes all 17 `memd_*` tools and the `daydream` MCP prompt.
- **JSON RPC (`http://127.0.0.1:7811/api/rpc`)** — Works with any model, SDK, or
  script (Ollama, Gemini API, OpenAI API, shell scripts) over plain HTTP JSON.
  For interactive shell diagnostics, search, history, Markdown export, and
  `--json` scripting without writing a wrapper, use the bundled
  [Host CLI](../README.md#host-cli) (`cli/memd_cli.py`).

**Hook & transcript support:** `hooks/memd_hook.py` supports automatic
`session-start` and `prompt` recall hooks for **Claude Code** (default),
**Gemini CLI** (`--client gemini`, emitting `BeforeAgent` on `prompt`), and
**Codex CLI** (`--client codex`). Reading `~/.claude/projects` transcripts for
the inbox (`pre-compact` / `session-end`) is specific to Claude Code's
transcript format; `--client gemini` and `--client codex` skip `inbox_add`.
Other clients can also call `hook_session_start` and `hook_prompt` on `/api/rpc`
directly.

**Client attribution:** Memories saved through MCP `memd_save` attribute
`source` automatically from an optional `X-Memd-Client` HTTP header, falling
back to the MCP session's `clientInfo.name` and then `"mcp"` (normalized to a
lowercase slug, max 64 chars). Direct `/api/rpc` `save` calls also honor
`X-Memd-Client` when `source` is omitted or blank, defaulting to `"manual"`.
`source` is advisory, self-asserted provenance metadata.

> **Security note:** `memd` binds only to `127.0.0.1:7811`, requires
> `Authorization: Bearer <token>` on `/mcp` and `/api/rpc`, and enforces
> loopback-only `Origin` headers plus loopback `Host` headers (`127.0.0.1`,
> `localhost`, `[::1]`)—plus any opt-in `MEMD_EXTRA_ALLOWED_HOSTS` entries—on
> `/mcp` for DNS-rebinding protection. Keep it local-only.

---

## Claude Code

For a step-by-step walkthrough, including a `CLAUDE.md` section that makes
Claude use `memd` in place of its built-in memory files, see
[claude-code.md](claude-code.md). This section is the reference.

### Register the MCP server

```bash
claude mcp add --scope user --transport http memd http://127.0.0.1:7811/mcp \
  --header "Authorization: Bearer $(cat /opt/memd/secrets/api_token)"
```

The token is part of the command's arguments while it runs, so other local
users could see it in `ps` for that moment; run it on a single-user host.
It then stays in `~/.claude.json` (keep mode `0600`, and re-run after
rotating `/opt/memd/secrets/api_token`). See [Prompts](../README.md#prompts) for
`/mcp__memd__daydream`.

### Claude Code hooks

`hooks/memd_hook.py` (standard library only) connects `memd` to every session:

| Event | Command | Effect |
|-------|---------|--------|
| SessionStart | `memd_hook.py session-start` | Injects `<memd-context>`: the project scope, the number of documents and pending inbox sessions, the project's memories, and the global user and feedback memories (long descriptions are shortened; if the lists don't fit, the longer ones are cut, with up to a third of the room reserved for global memories) |
| UserPromptSubmit | `memd_hook.py prompt` | Injects `<memd-recall>`: up to 3 memories and 1 document chunk relevant to the prompt (prompts under 15 characters and slash commands are skipped) |
| PreCompact | `memd_hook.py pre-compact` | Queues the transcript for `/mcp__memd__daydream` before compaction (idempotent per `session_id`) |
| SessionEnd | `memd_hook.py session-end` | Queues the transcript for `/mcp__memd__daydream` |

The project key is the git repository's directory name (a linked worktree uses its
main checkout's name), or the working directory's name outside a repository; the home
directory maps to global scope. `git config memd.key <name>` in a repository sets the
key explicitly. Otherwise the hook also sends hashes of the origin URL and of the
checkout's path, so `memd` can tell apart repositories with the same name: the first one
registered keeps the plain key, and later ones get `<name>-<8 hex chars>`, with a note at
session start explaining how to link them back (table `project_keys`). A repository whose
remote changes, or whose checkout moves, keeps its key through whichever hash is unchanged.
If git doesn't answer in time, the hook reuses the last key it resolved for that directory
(`~/.cache/memd/identity.json`); without one, it tells `memd` the scope is unknown, so recall stays
in global scope and a queued session is marked for daydream to ask about. The hook reads the token from `/opt/memd/secrets/api_token`
(override with `MEMD_TOKEN_FILE`, and the endpoint with `MEMD_RPC_URL`). It requires
`MEMD_RPC_URL` to be an `http://` or `https://` loopback URL (`127.0.0.1`, `localhost`,
or `::1`) with no embedded credentials or control characters, never uses an `http_proxy`,
and disables HTTP redirects and non-HTTP(S) handlers. If `memd` is unreachable, it fails open: it exits 0 with a one-line note
on stderr, and at session start it also tells the session in a `<memd-status>` block.

Add to `~/.claude/settings.json`, merging with any existing `hooks`. Replace
`/path/to/checkout` with the absolute path of your clone of this repository:

```json
"hooks": {
  "SessionStart":     [{"hooks": [{"type": "command", "timeout": 10,
                         "command": "python3 /path/to/checkout/hooks/memd_hook.py session-start"}]}],
  "UserPromptSubmit": [{"hooks": [{"type": "command", "timeout": 5,
                         "command": "python3 /path/to/checkout/hooks/memd_hook.py prompt"}]}],
  "PreCompact":       [{"hooks": [{"type": "command", "timeout": 10,
                         "command": "python3 /path/to/checkout/hooks/memd_hook.py pre-compact"}]}],
  "SessionEnd":       [{"hooks": [{"type": "command", "timeout": 10,
                         "command": "python3 /path/to/checkout/hooks/memd_hook.py session-end"}]}]
}
```

Pipe-test one before relying on it:
`echo '{"session_id":"t","cwd":"'"$PWD"'"}' | python3 hooks/memd_hook.py session-start`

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

### Gemini CLI hooks

Add to `~/.gemini/settings.json` (merging with any existing `hooks`) to inject
`<memd-context>` at session start and `<memd-recall>` before each agent turn
(timeouts are in milliseconds, exceeding the script's 5 s / 3 s budgets):

```json
"hooks": {
  "SessionStart": [{"matcher": "*", "hooks": [{"name": "memd-session-start", "type": "command", "timeout": 10000,
                     "command": "python3 /path/to/checkout/hooks/memd_hook.py --client gemini session-start"}]}],
  "BeforeAgent":  [{"matcher": "*", "hooks": [{"name": "memd-prompt", "type": "command", "timeout": 5000,
                     "command": "python3 /path/to/checkout/hooks/memd_hook.py --client gemini prompt"}]}]
}
```

Pipe-test:
`echo '{"session_id":"t","cwd":"'"$PWD"'","prompt":"how do I rebuild the memd images?"}' | python3 hooks/memd_hook.py --client gemini prompt`

Transcript inbox events (`pre-compact`, `session-end`) are intentionally skipped
for `--client gemini` because `memd` currently parses only Claude Code JSONL
transcripts under `MEMD_HOST_TRANSCRIPTS_DIR`.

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

### Codex CLI hooks

Add to `~/.codex/hooks.json` (replacing `/path/to/checkout` with your clone path):

```json
{
  "hooks": {
    "SessionStart":     [{"hooks": [{"type": "command", "timeout": 10,
                           "command": "python3 /path/to/checkout/hooks/memd_hook.py --client codex session-start"}]}],
    "UserPromptSubmit": [{"hooks": [{"type": "command", "timeout": 5,
                           "command": "python3 /path/to/checkout/hooks/memd_hook.py --client codex prompt"}]}]
  }
}
```

Pipe-test:
`echo '{"session_id":"t","cwd":"'"$PWD"'"}' | python3 hooks/memd_hook.py --client codex session-start`

Transcript inbox events (`pre-compact`, `session-end`) are intentionally skipped
for `--client codex` because `memd` currently parses only Claude Code JSONL
transcripts under `MEMD_HOST_TRANSCRIPTS_DIR`.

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

## Open WebUI

Open WebUI (`v0.6.31+`) integrates with `memd` in two complementary ways:

1. **MCP Streamable HTTP (`/mcp`)** — gives models explicit access to all
   17 `memd_*` tools (`memd_search`, `memd_save`, `memd_update`, `memd_doc_*`, etc.).
2. **Read/Recall Filter Function (`integrations/openwebui/memd_filter.py`)** —
   automatically injects `<memd-context>` and `<memd-recall>` via `/api/rpc`
   on every qualifying user turn (both configurable via Valves) with per-model
   and chat-tag scope overrides.

### Networking options

Both options keep `memd` bound strictly to `127.0.0.1:7811` on the host and
keep Bearer auth required on `/mcp` and `/api/rpc`:

- **Option 1 — Shared internal Docker network (preferred):** Create a
  dedicated internal network (`docker network create --internal memd-clients`),
  uncomment the `memd-clients` network block in `deploy/compose.yaml` (keeping
  `ui-net` strictly for `memd` ↔ `memd-ui`), and attach Open WebUI to
  `memd-clients`. `memd` is reachable on it as `memd-internal:7811`.
  - `/api/rpc` does **not** enforce MCP's loopback `Host`-header check (only
    Bearer auth), so `http://memd-internal:7811/api/rpc` works out of the box
    for the Filter Function.
  - For `/mcp`, opt in explicitly by setting
    `MEMD_EXTRA_ALLOWED_HOSTS: "memd-internal:*"` in `deploy/compose.yaml`
    (then install it to `/opt/memd/compose.yaml` and restart `memd`). DNS-rebinding
    protection and loopback `allowed_origins` remain enabled; note that `memd`
    binds `0.0.0.0:7811` inside its container networks (so `MEMD_EXTRA_ALLOWED_HOSTS`
    applies across all container interfaces, gated by the Bearer token). Only
    attach trusted containers to `memd-clients`, and remember that the single
    Bearer token grants full read/write/ingest access on `/mcp` and `/api/rpc`.
  - Plaintext `http://` should only be used on isolated internal Docker networks
    or loopback; use `https://` over any routed network.
- **Option 2 — Host networking / native install (Linux):** Run Open WebUI with
  `network_mode: host` (or natively on the host) and leave
  `MEMD_EXTRA_ALLOWED_HOSTS` unset. Both `/mcp` and `/api/rpc` stay on
  `http://127.0.0.1:7811`. (Note: `network_mode: host` gives Open WebUI access
  to other host loopback services.)

### 1. Connect MCP tools (`MCP Streamable HTTP`)

In Open WebUI (**Admin Settings → Integrations / External Tools → + Add Connection**):

| Setting | Option 1 (internal Docker network) | Option 2 (`network_mode: host`) |
|---------|------------------------------------|---------------------------------|
| Type | `MCP (Streamable HTTP)` | `MCP (Streamable HTTP)` |
| URL | `http://memd-internal:7811/mcp` | `http://127.0.0.1:7811/mcp` |
| Auth | Bearer (`secrets/api_token`) | Bearer (`secrets/api_token`) |
| Optional header | `X-Memd-Client: open-webui` | `X-Memd-Client: open-webui` |

Click **Verify Connection**, then **Save**. Enable the connection per chat
(**`+` → Tools**) or by default per model (**Workspace → Models → Tools**).
Set a stable `WEBUI_SECRET_KEY` in Open WebUI's environment so stored tool
credentials survive container restarts.

### 2. Install the read/recall Filter Function

Copy [`integrations/openwebui/memd_filter.py`](../integrations/openwebui/memd_filter.py)
into Open WebUI (**Workspace → Functions → + New Function**, type **Filter**),
save it, and enable it globally or on specific models. The filter is strictly
read/recall (`outlet` is a pass-through), uses HTTP(S) without proxies or
redirects, never logs the token, and fails open if `memd` is unreachable.

Key Valves:

| Valve | Default | Meaning |
|-------|---------|---------|
| `rpc_url` | `http://memd-internal:7811/api/rpc` | `memd` RPC URL (`http://127.0.0.1:7811/api/rpc` for Option 2) |
| `allowed_rpc_hosts` | `memd-internal` | Non-loopback hostnames permitted for `rpc_url` (loopback is always allowed) |
| `api_token` / `token_file` | `""` | Bearer token; when empty, falls back to `MEMD_API_TOKEN`, `MEMD_API_TOKEN_FILE`, `MEMD_TOKEN_FILE`, `/run/secrets/api_token`, or `/opt/memd/secrets/api_token` (token files must be regular, non-symlink files <= 4 KiB) |
| `default_scope` | `global` | Fallback scope (`global` or `project:<key>`) |
| `model_scopes` | `""` | Per-model overrides as JSON or `model=scope` pairs (e.g. `qwen3-coder=project:context-vault, llama3.2=global`) |
| `inject_session_start` | `true` | Inject `<memd-context>` (global/project memory index) into requests |
| `session_start_every_turn` | `true` | Re-inject `<memd-context>` on every user turn (recommended because Open WebUI filter injections are ephemeral); when `false`, inject only on turn 1 |
| `inject_prompt_recall` | `true` | Inject `<memd-recall>` on user turns (>= 15 chars, excluding `/`-prefixed commands) |
| `dedup_per_session` | `false` | Pass `chat_id` as `session_id` to suppress repeat recalls within a chat; keep `false` for Open WebUI because injected system blocks are not saved in chat history |
| `timeout_seconds` | `3.0` | Per-request timeout (max `15.0` s) |
| `client_name` | `open-webui` | Value sent in `X-Memd-Client` |

**Scope override precedence** (highest to lowest):

1. **Chat tags**: `memd:scope:<scope>` (e.g., `memd:scope:project:my-app`,
   `memd:scope:global`), `memd:project:<key>`, `memd:global`, or
   `memd:<project-key>` (e.g., `memd:my-app`). Note: on a multi-user Open WebUI
   instance sharing a single `MEMD_API_TOKEN`, chat tags let any user query
   scopes authorized by that token—issue a scoped or `read_only` API token
   (`cli/memd_cli.py token issue`) per client/user to enforce strict isolation.
2. **`model_scopes` Valve**: exact match, then case-insensitive match on
   `body["model"]`.
3. **Model metadata tags** (**Workspace → Models → Tags**): same `memd:` tag
   syntax as chat tags.
4. **`default_scope` Valve**: fallback (`global` by default; `global` keeps
   both `hook_session_start` and `hook_prompt` strictly scoped to `global`).

Invalid scope overrides are ignored with a warning and fall through to the next
level.

### Troubleshooting

- `421 Invalid Host header` on `/mcp`: for Option 1, set
  `MEMD_EXTRA_ALLOWED_HOSTS: "memd-internal:*"` on `memd` and restart it. For
  Option 2, use `http://127.0.0.1:7811/mcp` from `network_mode: host`.
- `401 unauthorized`: verify the Bearer token matches `/opt/memd/secrets/api_token`, or that the user API token is not revoked, expired, or tied to a deactivated user.
- No recall injected: check Open WebUI logs for `memd filter:` warnings (token
  missing, host not in `allowed_rpc_hosts`, or timeout).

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
| Optional header | `X-Memd-Client: <client-slug>` (overrides MCP `clientInfo.name` for memory `source` attribution) |

**Dockerized frontends (e.g., Open WebUI):** See the dedicated
[Open WebUI](#open-webui) section above for both shared internal Docker
networking (preferred) and `network_mode: host` options.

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
See [reference.md](reference.md) for all 35 RPC ops and MCP tool parameters (and
`memd/service.py` for RPC-only op signatures).

---

## Reverse-Proxy TLS Setup (Multi-User / Remote Access)

`memd` binds only to `127.0.0.1:7811` over plaintext HTTP. Never expose `:7811`
directly to a LAN or the internet. When sharing a single `memd` instance across
multiple users or remote clients:

1. **Terminate TLS at a reverse proxy** (Caddy, nginx, or Traefik) in front of
   `http://127.0.0.1:7811`, forwarding the original `Host` header (for nginx,
   set `proxy_set_header Host $host;`), `Authorization`, and `X-Memd-Client`
   headers unchanged, and keeping client-to-proxy traffic on HTTPS only.
2. **Allow the proxy hostname on `/mcp`**: set `MEMD_EXTRA_ALLOWED_HOSTS` (for
   example, `MEMD_EXTRA_ALLOWED_HOSTS="memd.example.com"` or
   `"memd.example.com:443"`) in `deploy/compose.yaml` / `/opt/memd/.env` and
   restart `memd`. DNS-rebinding protection and loopback `Origin` checks remain
   enabled (CLI/MCP clients that omit `Origin` work through the proxy, whereas
   browser-based clients sending a non-loopback `Origin` header to `/mcp`
   receive `403`).
3. **Issue per-user API tokens**: keep the bootstrap `MEMD_API_TOKEN` for
   local host administration only (`cli/memd_cli.py`), and create individual
   users, teams, and scoped tokens:

```bash
python3 cli/memd_cli.py user create alice --display-name "Alice"
python3 cli/memd_cli.py team create core --display-name "Core"
python3 cli/memd_cli.py team add-member core alice --role editor
python3 cli/memd_cli.py token issue alice --label laptop             # raw token printed once
python3 cli/memd_cli.py token issue alice --label ui --read-only
```

4. **Verify caller scope**: confirm the resolved `Principal` before
   distributing a token—either over loopback with `cli/memd_cli.py`
   (which refuses non-loopback `MEMD_RPC_URL` values):

```bash
MEMD_TOKEN_FILE=/path/to/alice.token python3 cli/memd_cli.py whoami
```

or through the HTTPS reverse proxy with `curl` (reading the token from a file
via `-H @<(printf ...)` so it stays out of process arguments):

```bash
curl -sS -X POST https://memd.example.com/api/rpc \
  -H @<(printf 'Authorization: Bearer %s\n' "$(cat /path/to/alice.token)") \
  -H 'Content-Type: application/json' \
  -d '{"op":"whoami"}'
```

Each user's `user:<slug>` scope stays strictly private—even `admin` principals
and `BOOTSTRAP_ADMIN` cannot read or write another user's scope.
