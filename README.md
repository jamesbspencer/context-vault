# memd

A local-only memory service for AI coding assistants—built for Claude Code and
usable from any MCP Streamable HTTP or JSON-RPC client (Gemini CLI, Antigravity,
Codex CLI, Ollama frontends, custom scripts, etc.). `memd` is an MCP server,
running in Docker, that stores memories and ingested documents (web and local) in PostgreSQL
with pgvector, so the same memory is available from every project and client.

- **Memories**: short typed facts (`user`, `feedback`, `project`, `reference`),
  scoped `global`, `project:<key>`, `user:<slug>`, or `team:<slug>`, with
  per-principal RBAC enforced by `AccessPolicy` (`memd/policy.py`,
  [ADR-0005](docs/adr/0005-single-instance-rbac-and-access-policy.md)).
  They're versioned, linked with `[[name]]`, deduplicated by similarity, and
  archived (soft-deleted) rather than removed.
- **Documents**: web pages and PDFs fetched by URL (including their sub-pages),
  or local UTF-8 text/markup files from an optional read-only mount (`/docs:ro`),
  then chunked, embedded and searchable. Ingested content is treated as untrusted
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

 Optional (profile: ui):
 Browser ──HTTP (Bearer + Origin)──► memd-ui :7812 (127.0.0.1 only) ──ui-net (internal)──► memd :7811
```

| Service      | Image                    | Role |
|--------------|--------------------------|------|
| `memd`       | `memd` (`Dockerfile`)    | MCP server, RPC API, embeddings (fastembed / ONNX on CPU, model baked in, runs offline) |
| `memd-fetch` | `memd-fetch` (`Dockerfile.fetch`) | Fetches URLs under an address policy and extracts Markdown and links (trafilatura, pypdf) |
| `memd-db`    | `pgvector/pgvector:pg17` | Storage; schema migrations are applied by `memd` at startup |
| `memd-ui`    | `memd-ui` (`Dockerfile.ui`) | Optional read/audit web UI (`profiles: ["ui"]`, stdlib only, read-only RPC proxy) |

All containers run as a non-root uid with `no-new-privileges` and drop all
capabilities (`cap_drop: [ALL]`). `memd` and `memd-fetch` also have read-only
root filesystems. In `deploy/compose.yaml`, `memd` is also attached to `egress`
because Docker requires a non-internal network to publish `127.0.0.1:7811`,
though `memd` runs offline (`HF_HUB_OFFLINE=1`) and routes all URL fetches
through `memd-fetch`. `memd-fetch` refuses loopback, link-local and
cloud-metadata addresses and the host's Docker networks. Private addresses are
refused too, unless allowlisted in `fetch.yaml`.

## Quick Start

### Single-user quick start

Run `memd` on your own workstation with the bootstrap token as the sole
identity (`BOOTSTRAP_ADMIN`).

1. **Set up `/opt/memd` and start the stack** using the prebuilt GHCR images
   (see [Installation](#installation) for full details, pinned tags, and
   building from source):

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
   printf 'MEMD_UID=%s\nMEMD_GID=%s\nMEMD_IMAGE_PREFIX=ghcr.io/jamesbspencer/\n' "$(id -u)" "$(id -g)" > /opt/memd/.env

   docker compose pull && docker compose up -d
   ```

2. **Verify health and auth** from your checkout:

   ```bash
   python3 cli/memd_cli.py doctor
   ```

3. **Connect Claude Code** (keep `~/.claude.json` at mode `0600`):

   ```bash
   claude mcp add --scope user --transport http memd http://127.0.0.1:7811/mcp \
     --header "Authorization: Bearer $(cat /opt/memd/secrets/api_token)"
   ```

   Next, add optional lifecycle hooks and `CLAUDE.md` instructions via
   [docs/claude-code.md](docs/claude-code.md), or connect Gemini CLI, Codex
   CLI, Open WebUI, or Ollama frontends via [docs/clients.md](docs/clients.md).

### Team quick start

Once the stack is running (steps 1–2 above), keep `/opt/memd/secrets/api_token`
as the admin-only bootstrap token and provision named users, a team, shared
project ownership, and per-user API tokens.

1. **Create a team and users** (run on the host as admin):

   ```bash
   python3 cli/memd_cli.py team create core --display-name "Core Team"
   python3 cli/memd_cli.py user create alice --display-name "Alice"
   python3 cli/memd_cli.py user create bob --display-name "Bob"
   ```

2. **Add members with team roles** (`owner`, `editor`, or `viewer`):

   ```bash
   python3 cli/memd_cli.py team add-member core alice --role owner
   python3 cli/memd_cli.py team add-member core bob --role editor
   ```

3. **Assign a shared project scope** to the team (unassigned `project:<key>`
   scopes remain admin-only):

   ```bash
   python3 cli/memd_cli.py project assign my-app --team core
   ```

4. **Issue per-user API tokens** (each raw `memd_...` token is printed once;
   deliver it through your secret manager, never commit it):

   ```bash
   python3 cli/memd_cli.py token issue alice --label laptop
   python3 cli/memd_cli.py token issue bob --label laptop
   python3 cli/memd_cli.py token issue bob --label ci-ro --read-only
   ```

   Use `--expires-at <ISO-8601-with-tz>` to set an expiration,
   `python3 cli/memd_cli.py token list` to inspect active tokens, and
   `python3 cli/memd_cli.py token revoke <token-id>` to revoke one.

5. **Expose over TLS for remote teammates** by placing a reverse proxy in front
   of `127.0.0.1:7811` and setting `MEMD_EXTRA_ALLOWED_HOSTS` in compose (see
   [Reverse-Proxy TLS Setup](docs/clients.md#reverse-proxy-tls-setup-multi-user--remote-access)).
   Each teammate then registers `memd` with their own token:

   ```bash
   claude mcp add --scope user --transport http memd https://memd.example.com/mcp \
     --header "Authorization: Bearer <your-memd-token>"
   ```

6. **Verify caller identity and scope isolation** (run on the host or over an
   SSH tunnel, since `cli/memd_cli.py` is loopback-only by design):

   ```bash
   MEMD_TOKEN_FILE=/path/to/alice-token python3 cli/memd_cli.py whoami
   ```

   Teammates can now share `team:core`, `project:my-app`, and `global` memories
   according to their role while keeping their own `user:<slug>` scopes
   strictly private (even from admins).

## Repository layout

```
memd/                 MCP server package (server.py: tools and HTTP app; service.py: logic)
  migrations/         numbered SQL migrations (001–013), applied in order at startup
  requirements.txt    direct dependencies
  constraints.txt     full pinned dependency set
memd_fetch/           URL fetcher service (policy.py: address policy)
memd_ui/              Optional read/audit web UI (stdlib only, Compose profile: ui)
cli/
  memd_cli.py         host CLI (doctor, stats, search, get, list, history, restore, export, import, rpc,
                      whoami, user, team, token, project; stdlib only)
hooks/
  memd_hook.py        lifecycle hook script for Claude Code, Gemini CLI, and Codex CLI (stdlib only)
integrations/
  openwebui/          Open WebUI read/recall Filter Function (memd_filter.py)
tests/                unit test suite (pytest, no DB or model required) plus opt-in Postgres
                      integration tests (MEMD_TEST_DSN)
docs/
  clients.md          client reference: Claude Code, Gemini, Codex/ChatGPT, Open WebUI, Ollama, and RPC scripts
  claude-code.md      step-by-step Claude Code setup guide
  reference.md        MCP tool signatures, RPC API, fetch policy, and DB schema
  adr/                architecture decision records (0001–0005)
  agents/             issue tracker, triage label, and domain-model workflow guides
Dockerfile            memd image
Dockerfile.fetch      memd-fetch image
Dockerfile.ui         memd-ui image (optional profile: ui)
.dockerignore         Docker build context exclusions
pyproject.toml        ruff lint and pytest configuration
.github/workflows/    GitHub Actions workflows (PR lint/tests and manual GHCR container publish)
deploy/compose.yaml   source of /opt/memd/compose.yaml
fetch.yaml.example    memd-fetch address policy template
AGENTS.md             instructions for coding agents working in this repo
CHANGELOG.md          notable changes and schema migrations
GLOSSARY.md           domain terminology (Memory, Scope, Principal, User, Team, etc.)
LICENSE               MIT license
```

## Installation

Prerequisites: Docker Engine with the Compose v2 plugin, and about 1.8 GB of
RAM for the three core containers' memory limits (+128 MB if enabling the
optional `memd-ui` profile). Runtime state lives in `/opt/memd`
and the stack runs as your own uid/gid, so it can read your transcripts.

### 1. Get the images

Prebuilt `linux/amd64` images are published to GitHub Container Registry:

- `ghcr.io/jamesbspencer/memd`
- `ghcr.io/jamesbspencer/memd-fetch`
- `ghcr.io/jamesbspencer/memd-ui` (optional read/audit web UI)

Set `MEMD_IMAGE_PREFIX=ghcr.io/jamesbspencer/` (and optionally `MEMD_TAG=<tag>`,
default `latest`) in `/opt/memd/.env` (step 2), then pull them in step 3 with
`docker compose pull` (add `--profile ui` to pull `memd-ui`).

<details>
<summary>Optional: build from source instead</summary>

From the repository root:

```bash
TAG=$(date +%Y%m%d%H%M%S)
docker build -t memd:$TAG -t memd:latest .
docker build -f Dockerfile.fetch -t memd-fetch:$TAG -t memd-fetch:latest .
```

The memd build downloads the embedding model (`BAAI/bge-small-en-v1.5`, about
65 MB) into the image. Nothing is downloaded at runtime. Leave
`MEMD_IMAGE_PREFIX` unset in `/opt/memd/.env` to use local builds.

Maintainers can publish updated images with the manual **Publish Containers to
GHCR** workflow (`.github/workflows/publish.yml`), optionally passing
`create_release=true` on `main` with a `tag`.

</details>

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

Record your uid/gid and the GHCR image prefix in `/opt/memd/.env`:

```bash
printf 'MEMD_UID=%s\nMEMD_GID=%s\nMEMD_IMAGE_PREFIX=ghcr.io/jamesbspencer/\n' "$(id -u)" "$(id -g)" > /opt/memd/.env
```

Optional `.env` settings: `MEMD_TAG` (image tag, default `latest`),
`MEMD_HOST_TRANSCRIPTS_DIR` (default `$HOME/.claude/projects`), and
`MEMD_HOST_DOCS_DIR` (optional, default `./docs` when enabling the `/docs:ro`
mount). Leave `MEMD_IMAGE_PREFIX` empty only if using local builds.

### 3. Start the stack

```bash
cd /opt/memd
docker compose pull
docker compose up -d
docker compose ps                        # all three should become (healthy)
curl -s http://127.0.0.1:7811/healthz    # {"status":"ok","version":"0.1.3"}
```

On first start, the memd logs show migrations `001_init.sql` through
`013_link_relations.sql` being applied, then `memd 0.1.3 ready`.

### 4. Connect your AI client

See [docs/clients.md](docs/clients.md) for client setup instructions, including:

- **Claude Code** (MCP registration and optional `hooks/memd_hook.py`
  lifecycle hooks; step-by-step guide in
  [docs/claude-code.md](docs/claude-code.md))
- **Gemini CLI & Antigravity** (plus optional `--client gemini` hooks)
- **OpenAI Codex CLI & ChatGPT** (plus optional `--client codex` hooks)
- **Open WebUI** (native MCP Streamable HTTP tools + read/recall Filter Function with per-model/chat-tag scope overrides)
- **Ollama & local model frontends** (Cline, Continue, Goose, OpenCode, Cursor)
- **Custom `/api/rpc` scripts**

### 5. Allow internal hosts (optional)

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
| `memd_search`, `memd_get`, `memd_neighbors`, `memd_list`, `memd_dream_report` | Find, read, traverse typed `[[relation:name]]` links (1–2 hops), and audit memories (`memd_dream_report` scans for near-duplicates, candidate `suggested_links` for similarity `0.75–0.90`, broken `[[links]]`, expired/expiring items, oversized memories, high-`access_count` stale memories, and stale facts; search also covers document chunks and supports `since`/`until`/`include_expired`/`explain`/`as_of`) |
| `memd_save`, `memd_update`, `memd_move`, `memd_forget` | Create, edit (with history; `status=active` revives an archived one), move/rename in place (preserving id, history, and in-scope backlink edges), and archive memories (optional `expires_at` and `supersedes` lineage) |
| `memd_review_inbox`, `memd_inbox_done` | Review queued session transcripts. Transcripts memd can't read are parked with the error, not dropped; `memd_review_inbox(retry_unreadable=true)` requeues them after a fix and `dismiss_unreadable=true` drops them |
| `memd_ingest_url`, `memd_ingest_local`, `memd_ingest_repo`, `memd_ingest_wiki` | Ingest a web page/PDF and its sub-pages, local UTF-8 text/markup files, a repository directory + optional git history, or a local Markdown/HTML wiki export from the optional read-only `/docs:ro` mount (the last three need an admin token) |
| `memd_doc_search`, `memd_doc_get`, `memd_doc_list`, `memd_doc_forget` | Work with ingested documents |

### Prompts

memd also serves MCP prompts, which Claude Code offers as slash commands:

| Command | Arguments | What it does |
|---------|-----------|--------------|
| `/mcp__memd__daydream` | `scope` (optional: `global` or `project:<key>`), `focus` (optional theme) | **Phase 1:** works through the transcript inbox, turns durable facts from past sessions into memories (searching first, so existing ones get updated instead of duplicated) and marks the sessions done. **Phase 2:** reflects across memories to find duplicates, contradictions, expired/expiring items, stale facts, oversized memories and missing `[[links]]`. Links and sharper descriptions are applied directly; merges, archives, splits and contradiction fixes are listed as proposals and wait for your approval. |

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

### Optional read/audit web UI (`profiles: [ui]`)

`memd-ui` is an opt-in, stdlib-only, strictly read-only web UI for browsing
memories, version history, hybrid search, `dream_report` audits, and ingested
documents. It is disabled by default; when enabled it binds only to
`127.0.0.1:7812` and reaches `memd` over an isolated internal network (`ui-net`).

```bash
cd /opt/memd
docker compose --profile ui pull memd-ui
docker compose --profile ui up -d memd-ui
```

If building from source (no `MEMD_IMAGE_PREFIX`), run
`docker build -f Dockerfile.ui -t memd-ui:latest .` from the repo root first.

Open `http://127.0.0.1:7812` and paste the Bearer token configured for
`memd-ui` (`MEMD_API_TOKEN` / `MEMD_API_TOKEN_FILE`, defaulting to
`/opt/memd/secrets/api_token` in `deploy/compose.yaml`; `memd-ui` rejects any
other token). To restrict what the UI can view, point `memd-ui` at a
user-scoped `--read-only` token created with
`python3 cli/memd_cli.py token issue <slug> --label ui --read-only`. The token
is kept in `sessionStorage` only (never in cookies, URLs, or server logs). All
`/api/rpc` calls enforce loopback `Host` and `Origin` checks, Bearer auth, the
configured token's `AccessPolicy` scope, and a read-only op allowlist
(`count_access=false` is forced on `get`).

### Multi-user & RBAC

`memd` enforces per-principal RBAC via `AccessPolicy` (`memd/policy.py`):
`user:<slug>` scopes are strictly private (even from admins), team roles
(`owner`, `editor`, `viewer`) govern `team:<slug>` and assigned `project:<key>`
scopes, and transcript inbox items and session-injection tracking are isolated
per user. The optional `/docs:ro` mount has no per-user
permissions, so `memd_ingest_local`, `memd_ingest_repo`, and `memd_ingest_wiki`
require an admin token; an admin can ingest into a team or project scope to share
the result. For setup
steps, see [Team quick start](#team-quick-start),
[GLOSSARY.md](GLOSSARY.md), and
[ADR-0005](docs/adr/0005-single-instance-rbac-and-access-policy.md).

### Host CLI

`cli/memd_cli.py` (standard library only, bypasses `http_proxy`, never echoes
the token) wraps `/healthz` and `/api/rpc` for local diagnostics and
administration:

```bash
python3 cli/memd_cli.py doctor                      # check token perms, /healthz, auth & inbox
python3 cli/memd_cli.py stats                       # memory, doc, and inbox counts
python3 cli/memd_cli.py search "pgvector" -k 5      # hybrid search
python3 cli/memd_cli.py list --scope global         # list memories
python3 cli/memd_cli.py get <name>                  # print full memory & links
python3 cli/memd_cli.py history <name>              # view version history
python3 cli/memd_cli.py restore <name> <version>    # restore a prior version
python3 cli/memd_cli.py export ~/backups/memd-md    # export Markdown + YAML frontmatter vault
python3 cli/memd_cli.py import ~/backups/memd-md    # import Markdown vault (dry-run; --apply writes)
python3 cli/memd_cli.py rpc doc_list '{}'           # call any RPC op
python3 cli/memd_cli.py whoami                      # show caller Principal summary
python3 cli/memd_cli.py user list                   # manage users (admin: create/list/deactivate)
python3 cli/memd_cli.py team list                   # manage teams & members (admin/team owner)
python3 cli/memd_cli.py token list                  # manage API tokens (issue prints raw token once)
python3 cli/memd_cli.py project assign <k> --team t # assign/clear project ownership (admin)
```

Every subcommand except `doctor` and `rpc` accepts `--json` for scripting; pass
`--timeout <seconds>` before the subcommand to override the 10 s default, and
run `python3 cli/memd_cli.py <cmd> --help` for filter flags (`--scope`,
`--type`, `--status`, `--exact-scope`, `--tag`, `--tag-mode`, `--since`, `--until`, `--include-expired`). `cli/memd_cli.py` is executable and can
be symlinked onto `PATH` (e.g., `~/.local/bin/memd`). Override the endpoint or
token path with `MEMD_RPC_URL` and `MEMD_TOKEN_FILE`.

### RPC API

`POST /api/rpc` with `{"op": "<op>", "args": {...}}` and the same Bearer token
exposes the service directly, for hooks and scripts. Ops: `save`, `get`, `neighbors`,
`update`, `move`, `forget`, `list`, `history`, `restore`, `search`, `ingest_url`, `ingest_local`, `ingest_repo`, `ingest_wiki`,
`doc_search`, `doc_get`, `doc_list`, `doc_forget`, `inbox_add`,
`inbox_review`, `inbox_done`, `hook_session_start`, `hook_prompt`, `dream_report`, `backfill_memory_chunks`, `stats`, `whoami`, `user_create`, `user_list`, `user_deactivate`, `team_create`, `team_list`, `team_add_member`, `team_remove_member`, `token_issue`, `token_list`, `token_revoke`, `project_assign`.

```bash
curl -s -X POST http://127.0.0.1:7811/api/rpc \
  -H @<(printf 'Authorization: Bearer %s\n' "$(cat /opt/memd/secrets/api_token)") \
  -H 'Content-Type: application/json' -d '{"op":"stats"}'
```

`-H @file` (curl 7.55 or later) reads the header from a file, here a bash or zsh
process substitution. Because `printf` is a shell builtin, the token doesn't
appear in any process's arguments.

`hook_session_start` and `hook_prompt` return the `<memd-context>` and
`<memd-recall>` blocks used by `hooks/memd_hook.py` (Claude Code default,
`--client gemini`, and `--client codex`). `inbox_add` queues a Claude Code
session's transcript for review (on `pre-compact` and `session-end`; skipped
for Gemini/Codex). See [docs/clients.md](docs/clients.md).

### Configuration

memd reads its settings from the environment (`memd/config.py`):

| Variable | Default | Meaning |
|----------|---------|---------|
| `MEMD_LISTEN_HOST` / `_PORT` | `127.0.0.1` / `7811` (`0.0.0.0` in compose) | HTTP bind host and port |
| `MEMD_DB_HOST` / `_PORT` / `_NAME` / `_USER` | `127.0.0.1` / `5432` / `memd` / `memd` (`memd-db` in compose) | Database |
| `MEMD_DB_PASSWORD[_FILE]`, `MEMD_API_TOKEN[_FILE]` | none | Secrets (the `_FILE` form is used in compose) |
| `MEMD_FETCH_URL` | `http://memd-fetch-internal:8080` | memd-fetch endpoint |
| `MEMD_MODEL` | `BAAI/bge-small-en-v1.5` | Embedding model (must match the one baked into the image) |
| `MEMD_MODEL_DIR` | none (`/models` in image) | Local cache directory for the baked-in model |
| `MEMD_EMBEDDER` | `fastembed` | `fake` gives deterministic vectors for tests |
| `MEMD_RERANKER` | empty (disabled) | Optional offline second-stage cross-encoder reranker: `fastembed` or `fake` (tests) |
| `MEMD_RERANKER_MODEL` | `Xenova/ms-marco-MiniLM-L-6-v2` | Cross-encoder model (with `HF_HUB_OFFLINE=1`, pre-bake via `--build-arg MEMD_RERANKER_MODEL=...` in `Dockerfile` or cache in `MEMD_MODEL_DIR`) |
| `MEMD_RERANKER_TOP_K` | `30` | Candidate pool size reranked per search (`1..100`; values above pgvector's default `hnsw.ef_search` of `40` only improve vector recall if `ef_search` is tuned) |
| `MEMD_TRANSCRIPTS_DIR` | `/transcripts` | Container path where Claude Code transcripts are mounted |
| `MEMD_HOST_TRANSCRIPTS_DIR` | none (`$HOME/.claude/projects` in compose) | Host path prefix rewritten to `MEMD_TRANSCRIPTS_DIR` when reading queued transcripts (multi-user tokens must stay under `<MEMD_HOST_TRANSCRIPTS_DIR>/<user_slug>/`) |
| `MEMD_DOCS_DIR`, `MEMD_LOCAL_MAX_FILES` | `/docs`, `100` | Read-only local documents mount path for `memd_ingest_local` / `memd_ingest_repo` / `memd_ingest_wiki` and default directory scan limit (max `500`) |
| `MEMD_HOOK_MIN_SIM_MEMORY` / `_DOC` | `0.65` / `0.70` (`0.68` / `0.78` in compose) | Similarity thresholds for prompt-hook recall |
| `MEMD_DEDUP_THRESHOLD` | `0.95` | Similarity above which `memd_save` refuses a near-duplicate |
| `MEMD_MAX_CHUNKS`, `MEMD_MAX_TEXT_BYTES` | `400`, `1000000` | Per-document limits |
| `MEMD_CRAWL_DEPTH`, `MEMD_CRAWL_MAX_PAGES` | `1`, `25` | Sub-page crawl defaults |
| `MEMD_EXTRA_ALLOWED_HOSTS` | empty | Optional comma-separated extra `Host` patterns for `/mcp` (e.g. `memd-internal:*` for trusted internal Docker clients such as Open WebUI, or a TLS reverse-proxy hostname; see [docs/clients.md](docs/clients.md#reverse-proxy-tls-setup-multi-user--remote-access)) |

memd-fetch reads `MEMD_FETCH_POLICY` (default `/etc/memd-fetch/fetch.yaml`) and `MEMD_FETCH_PORT` (default `8080`).

memd-ui (`profiles: ["ui"]`) reads `MEMD_UI_LISTEN_HOST` (default `127.0.0.1`; `0.0.0.0` in compose), `MEMD_UI_LISTEN_PORT` (default `8080`), `MEMD_RPC_URL` (default `http://127.0.0.1:7811/api/rpc`; `http://memd-internal:7811/api/rpc` in compose), `MEMD_API_TOKEN[_FILE]`, and `MEMD_UI_TIMEOUT` (default `15.0` seconds).

## Operations

**Upgrade:** copy `deploy/compose.yaml` if changed
(`install -m 640 deploy/compose.yaml /opt/memd/compose.yaml`), then run
`docker compose pull && docker compose up -d` in `/opt/memd` (or rebuild first
if using local images). Migrations run automatically, under an advisory lock.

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

- `401 unauthorized`: the token doesn't match `secrets/api_token`, or the user
  API token is revoked, expired, or belongs to a deactivated user.
- `503 service unavailable` on authenticated requests: `memd` couldn't reach
  Postgres to validate a user API token; check `docker compose logs memd-db`.
- `421` / `Invalid Host header`: the MCP endpoint accepts only `127.0.0.1`,
  `localhost` and `[::1]` by default (DNS-rebinding protection). For trusted
  internal Docker clients (e.g. Open WebUI), set opt-in
  `MEMD_EXTRA_ALLOWED_HOSTS` (e.g. `memd-internal:*`).
- An ingest returns `blocked_address` / `blocked_host`: the target resolves to
  a private or internal address. Add it to `allow_hosts` in `fetch.yaml`.
- memd stays `starting`: the first start loads the model and runs migrations,
  and its health check allows 60 s. Check `docker compose logs memd`.
