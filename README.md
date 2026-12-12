# memd

A local-only memory service for AI coding assistants—built for Claude Code and
usable from any MCP Streamable HTTP or JSON-RPC client (Gemini CLI, Antigravity,
Codex CLI, Ollama frontends, custom scripts, etc.). `memd` is an MCP server,
running in Docker, that stores memories and ingested web documents in PostgreSQL
with pgvector, so the same memory is available from every project and client.

- **Memories**: short typed facts (`user`, `feedback`, `project`, `reference`),
  scoped `global` or `project:<key>`. They're versioned, linked with `[[name]]`,
  deduplicated by similarity, and archived (soft-deleted) rather than removed.
- **Documents**: web pages and PDFs fetched by URL, including their sub-pages,
  then chunked, embedded and searchable. Fetched content is treated as untrusted
  and wrapped as such when it's returned to the model.
- **Search**: hybrid keyword (Postgres full-text) and semantic (bge-small
  embeddings) search, merged with reciprocal-rank fusion.
- **Secret guard**: memories that contain credential-shaped strings are refused,
  and secrets in ingested documents are redacted (`memd/guard.py`).
- **Transcript inbox**: past Claude Code sessions can be queued for review and
  turned into memories. memd reads `~/.claude/projects` through a read-only mount.

## Architecture

```
 MCP / RPC clients ──HTTP (Bearer)──► memd :7811 (127.0.0.1 only)
                                  │  /mcp       MCP streamable HTTP
                                  │  /api/rpc   JSON RPC for hooks / CLI
                                  │  /healthz   unauthenticated
                                  │
                 db-net (internal)│             fetch-net (internal)
                                  ▼                     ▼
                         memd-db (pgvector)     memd-fetch :8080 ──egress──► internet
```

| Service      | Image                    | Role |
|--------------|--------------------------|------|
| `memd`       | `memd` (`Dockerfile`)    | MCP server, RPC API, embeddings (fastembed / ONNX on CPU, model baked in, runs offline) |
| `memd-fetch` | `memd-fetch` (`Dockerfile.fetch`) | Fetches URLs under an address policy and extracts Markdown and links (trafilatura, pypdf) |
| `memd-db`    | `pgvector/pgvector:pg17` | Storage; schema migrations are applied by `memd` at startup |

All containers run as a non-root uid with `no-new-privileges` and drop all
capabilities (`cap_drop: [ALL]`). `memd` and `memd-fetch` also have read-only
root filesystems. In `deploy/compose.yaml`, `memd` is also attached to `egress`
because Docker requires a non-internal network to publish `127.0.0.1:7811`,
though `memd` runs offline (`HF_HUB_OFFLINE=1`) and routes all URL fetches
through `memd-fetch`. `memd-fetch` refuses loopback, link-local and
cloud-metadata addresses and the host's Docker networks. Private addresses are
refused too, unless allowlisted in `fetch.yaml`.

## Repository layout

```
memd/                 MCP server package (server.py: tools and HTTP app; service.py: logic)
  migrations/         numbered SQL migrations (001–006), applied in order at startup
  requirements.txt    direct dependencies
  constraints.txt     full pinned dependency set
memd_fetch/           URL fetcher service (policy.py: address policy)
hooks/
  memd_hook.py        Claude Code lifecycle hook script (stdlib only)
tests/                unit test suite (pytest, no DB or model required)
docs/
  clients.md          setup guides for Claude Code, Gemini, Codex/ChatGPT, Ollama, and RPC scripts
  reference.md        MCP tool signatures, RPC API, fetch policy, and DB schema
Dockerfile            memd image
Dockerfile.fetch      memd-fetch image
.dockerignore         Docker build context exclusions
deploy/compose.yaml   source of /opt/memd/compose.yaml
fetch.yaml.example    memd-fetch address policy template
AGENTS.md             instructions for coding agents working in this repo
CHANGELOG.md          notable changes and schema migrations
```

## Installation

Prerequisites: Docker Engine with the Compose v2 plugin, and about 1.8 GB of
RAM for the three containers' memory limits. Runtime state lives in `/opt/memd`
and the stack runs as your own uid/gid, so it can read your transcripts.

### 1. Build the images

From the repository root:

```bash
TAG=$(date +%Y%m%d%H%M%S)
docker build -t memd:$TAG -t memd:latest .
docker build -f Dockerfile.fetch -t memd-fetch:$TAG -t memd-fetch:latest .
```

The memd build downloads the embedding model (`BAAI/bge-small-en-v1.5`, about
65 MB) into the image. Nothing is downloaded at runtime.

### 2. Prepare `/opt/memd`

```bash
sudo install -d -o "$(id -u)" -g "$(id -g)" -m 750 /opt/memd
cd /opt/memd
install -d -m 700 secrets pgdata
( umask 077
  python3 -c 'import secrets; print(secrets.token_urlsafe(32), end="")' > secrets/api_token
  python3 -c 'import secrets; print(secrets.token_urlsafe(32), end="")' > secrets/db_password )
chmod 400 secrets/*
install -m 644 /path/to/checkout/fetch.yaml.example fetch.yaml
install -m 640 /path/to/checkout/deploy/compose.yaml compose.yaml
```

If your uid/gid isn't 1002, record it for compose:

```bash
printf 'MEMD_UID=%s\nMEMD_GID=%s\n' "$(id -u)" "$(id -g)" > /opt/memd/.env
```

Optional `.env` settings: `MEMD_TAG` (image tag, default `latest`) and
`MEMD_HOST_TRANSCRIPTS_DIR` (default `$HOME/.claude/projects`).

### 3. Start the stack

```bash
cd /opt/memd
docker compose up -d
docker compose ps                        # all three should become (healthy)
curl -s http://127.0.0.1:7811/healthz    # {"status":"ok","version":"0.1.0"}
```

On first start, the memd logs show migrations `001_init.sql` through
`006_inbox_scope_unknown.sql` being applied, then `memd 0.1.0 ready`.

### 4. Register with your client (Claude Code, Gemini, Codex, Ollama, etc.)

For **Claude Code**:

```bash
claude mcp add --scope user --transport http memd http://127.0.0.1:7811/mcp \
  --header "Authorization: Bearer $(cat /opt/memd/secrets/api_token)"
```

This stores the token in your Claude Code config (`~/.claude.json`). Rotating
`secrets/api_token` means re-running this command.

For **Gemini CLI, Antigravity, OpenAI Codex CLI / ChatGPT, Ollama frontends
(Open WebUI, Cline, Continue, Goose, OpenCode, Cursor), and custom `/api/rpc`
scripts**, see [docs/clients.md](docs/clients.md).

### 5. Install the Claude Code hooks

`hooks/memd_hook.py` (standard library only) connects memd to every session:

| Event | Command | Effect |
|-------|---------|--------|
| SessionStart | `memd_hook.py session-start` | Injects `<memd-context>`: the project scope, the global user and feedback memories, the project's memories, and the number of documents and pending inbox sessions |
| UserPromptSubmit | `memd_hook.py prompt` | Injects `<memd-recall>`: up to 3 memories and 1 document chunk relevant to the prompt (prompts under 15 characters and slash commands are skipped) |
| SessionEnd | `memd_hook.py session-end` | Queues the transcript for `/mcp__memd__daydream` |

The project key is the git repository's directory name (a linked worktree uses its
main checkout's name), or the working directory's name outside a repository; the home
directory maps to global scope. `git config memd.key <name>` in a repository sets the
key explicitly. Otherwise the hook also sends hashes of the origin URL and of the
checkout's path, so memd can tell apart repositories with the same name: the first one
registered keeps the plain key, and later ones get `<name>-<8 hex chars>`, with a note at
session start explaining how to link them back (table `project_keys`). A repository whose
remote changes, or whose checkout moves, keeps its key through whichever hash is unchanged. If git doesn't answer in time, the hook reuses the last key it resolved for that directory
(`~/.cache/memd/identity.json`); without one, it tells memd the scope is unknown, so recall stays
in global scope and a queued session is marked for daydream to ask about. The hook reads the token from `/opt/memd/secrets/api_token`
(override with `MEMD_TOKEN_FILE`, and the endpoint with `MEMD_RPC_URL`) and never uses
an `http_proxy`. If memd is unreachable, it fails open: it exits 0 with a one-line note
on stderr, and at session start it also tells the session in a `<memd-status>` block.

Add to `~/.claude/settings.json`, merging with any existing `hooks`. Replace
`/path/to/checkout` with the absolute path of your clone of this repository:

```json
"hooks": {
  "SessionStart":     [{"hooks": [{"type": "command", "timeout": 10,
                         "command": "python3 /path/to/checkout/hooks/memd_hook.py session-start"}]}],
  "UserPromptSubmit": [{"hooks": [{"type": "command", "timeout": 5,
                         "command": "python3 /path/to/checkout/hooks/memd_hook.py prompt"}]}],
  "SessionEnd":       [{"hooks": [{"type": "command", "timeout": 10,
                         "command": "python3 /path/to/checkout/hooks/memd_hook.py session-end"}]}]
}
```

Pipe-test one before relying on it:
`echo '{"session_id":"t","cwd":"'"$PWD"'"}' | python3 hooks/memd_hook.py session-start`

### 6. Allow internal hosts (optional)

By default, memd-fetch reaches only public addresses on ports 80 and 443. To
ingest internal sites, add them to `/opt/memd/fetch.yaml`:

```yaml
allow_hosts:
  - wiki.example.com
  - git.example.com:8443
allow_cidrs: []
```

Then run `docker compose restart memd-fetch`.

## Usage

The MCP tools are listed below; the server also sends usage instructions to the
client when it connects. See [docs/reference.md](docs/reference.md) for full
parameters, RPC ops, `memd-fetch` policy options, and database schema.

| Tool | Purpose |
|------|---------|
| `memd_search`, `memd_get`, `memd_list` | Find and read memories (search also covers document chunks) |
| `memd_save`, `memd_update`, `memd_forget` | Create, edit (with history; `status=active` revives an archived one) and archive memories |
| `memd_review_inbox`, `memd_inbox_done` | Review queued session transcripts. Transcripts memd can't read are parked with the error, not dropped; `memd_review_inbox(retry_unreadable=true)` requeues them after a fix and `dismiss_unreadable=true` drops them |
| `memd_ingest_url` | Ingest a page or PDF and its sub-pages |
| `memd_doc_search`, `memd_doc_get`, `memd_doc_list`, `memd_doc_forget` | Work with ingested documents |

### Prompts

memd also serves MCP prompts, which Claude Code offers as slash commands:

| Command | Arguments | What it does |
|---------|-----------|--------------|
| `/mcp__memd__daydream` | `scope` (optional: `global` or `project:<key>`), `focus` (optional theme) | **Phase 1:** works through the transcript inbox, turns durable facts from past sessions into memories (searching first, so existing ones get updated instead of duplicated) and marks the sessions done. **Phase 2:** reflects across memories to find duplicates, contradictions, stale facts and missing `[[links]]`. Links and sharper descriptions are applied directly; merges, archives and contradiction fixes are listed as proposals and wait for your approval. |

The session-start hook text suggests `/mcp__memd__daydream` whenever sessions are
waiting in the inbox.

### Ingesting multi-page sites

`memd_ingest_url` follows links on the same host whose path is under the start
page. If the start page links to nothing below its own path (a common pattern
for section landing pages), it looks one level up. The defaults are depth 1 and
at most 25 sub-pages. The `depth` (max 3) and `max_pages` (max 500) arguments
override them, as do `MEMD_CRAWL_DEPTH` and `MEMD_CRAWL_MAX_PAGES`. The result
reports `subpages.count`, the sub-pages that failed, and
`not_followed_over_limit` (matching links skipped because of the limit). Pages
already ingested are skipped unless `refresh=true`.

### RPC API

`POST /api/rpc` with `{"op": "<op>", "args": {...}}` and the same Bearer token
exposes the service directly, for hooks and scripts. Ops: `save`, `get`,
`update`, `forget`, `list`, `history`, `restore`, `search`, `ingest_url`,
`doc_search`, `doc_get`, `doc_list`, `doc_forget`, `inbox_add`,
`inbox_review`, `inbox_done`, `hook_session_start`, `hook_prompt`, `stats`.

```bash
curl -s -X POST http://127.0.0.1:7811/api/rpc \
  -H "Authorization: Bearer $(cat /opt/memd/secrets/api_token)" \
  -H 'Content-Type: application/json' -d '{"op":"stats"}'
```

`hook_session_start` and `hook_prompt` return the `<memd-context>` and
`<memd-recall>` blocks meant for Claude Code's SessionStart and UserPromptSubmit
hooks. `inbox_add` queues a finished session's transcript for review.
`hooks/memd_hook.py` calls all three (see installation step 5).

### Configuration

memd reads its settings from the environment (`memd/config.py`):

| Variable | Default | Meaning |
|----------|---------|---------|
| `MEMD_LISTEN_HOST` / `_PORT` | `0.0.0.0` / `7811` | HTTP bind host and port |
| `MEMD_DB_HOST` / `_PORT` / `_NAME` / `_USER` | `127.0.0.1` / `5432` / `memd` / `memd` | Database |
| `MEMD_DB_PASSWORD[_FILE]`, `MEMD_API_TOKEN[_FILE]` | none | Secrets (the `_FILE` form is used in compose) |
| `MEMD_FETCH_URL` | `http://memd-fetch-internal:8080` | memd-fetch endpoint |
| `MEMD_MODEL` | `BAAI/bge-small-en-v1.5` | Embedding model (must match the one baked into the image) |
| `MEMD_MODEL_DIR` | none (`/models` in image) | Local cache directory for the baked-in model |
| `MEMD_EMBEDDER` | `fastembed` | `fake` gives deterministic vectors for tests |
| `MEMD_TRANSCRIPTS_DIR` | `/transcripts` | Container path where Claude Code transcripts are mounted |
| `MEMD_HOST_TRANSCRIPTS_DIR` | none (`$HOME/.claude/projects` in compose) | Host path prefix rewritten to `MEMD_TRANSCRIPTS_DIR` when reading queued transcripts |
| `MEMD_HOOK_MIN_SIM_MEMORY` / `_DOC` | `0.65` / `0.70` (`0.68` / `0.78` in compose) | Similarity thresholds for prompt-hook recall |
| `MEMD_DEDUP_THRESHOLD` | `0.95` | Similarity above which `memd_save` refuses a near-duplicate |
| `MEMD_MAX_CHUNKS`, `MEMD_MAX_TEXT_BYTES` | `400`, `1000000` | Per-document limits |
| `MEMD_CRAWL_DEPTH`, `MEMD_CRAWL_MAX_PAGES` | `1`, `25` | Sub-page crawl defaults |

memd-fetch reads `MEMD_FETCH_POLICY` (default `/etc/memd-fetch/fetch.yaml`) and `MEMD_FETCH_PORT` (default `8080`).

## Operations

**Upgrade:** build new images (step 1), then run `docker compose up -d` in
`/opt/memd`. Migrations run automatically, under an advisory lock.

**Back up:** `/opt/memd` isn't backed up by anything else; that's how the
database was lost on 2026-11-05. Dump it regularly to a location outside
`/opt/memd`:

```bash
docker exec memd-memd-db-1 pg_dump -U memd -Fc memd > ~/backups/memd-$(date +%F).dump
```

Restore into an empty database (stop `memd` first so startup migrations don't
initialize the schema before the restore):

```bash
docker compose stop memd
docker exec -i memd-memd-db-1 pg_restore -U memd -d memd < file.dump
docker compose start memd
```

**Logs:** `docker compose logs -f memd`. Each container keeps up to 3 × 10 MB of
JSON logs.

**Troubleshooting**

- `401 unauthorized`: the token in the client doesn't match `secrets/api_token`.
- `421` / `Invalid Host header`: the MCP endpoint accepts only `127.0.0.1`,
  `localhost` and `[::1]` (DNS-rebinding protection).
- An ingest returns `blocked_address` / `blocked_host`: the target resolves to
  a private or internal address. Add it to `allow_hosts` in `fetch.yaml`.
- memd stays `starting`: the first start loads the model and runs migrations,
  and its health check allows 60 s. Check `docker compose logs memd`.

## History

The repository was restored on 2026-11-05 from the last local images
(`*:20261104172441`) after `/opt/memd` and the working copy were wiped. The
Dockerfiles and compose file are reconstructions, verified to produce images
with identical `/app` contents, package sets and model files. The original test suite and `fetch.yaml` allowlist weren't recovered; a new unit
test suite now lives in `tests/`. The hook script was rewritten the same day
against the server's RPC API.
