# memd Reference

Technical reference for `memd` MCP tools, HTTP/RPC endpoints, `memd-fetch`
policy, secret guard rules, and PostgreSQL schema. See [README.md](../README.md)
for architecture and installation, [claude-code.md](claude-code.md) for the
step-by-step Claude Code setup, and [clients.md](clients.md) for the client
reference.

## MCP Tools

All MCP tools are served over Streamable HTTP at `POST /mcp` (authenticated with
`Authorization: Bearer <token>` and restricted to loopback `Host`/`Origin`
headers, plus any opt-in `MEMD_EXTRA_ALLOWED_HOSTS` `Host` entries). Every tool declares all five MCP `ToolAnnotations` fields explicitly
(`title`, `readOnlyHint`, `destructiveHint`, `idempotentHint`, `openWorldHint`,
with unset flags explicitly `false`): read-only lookup tools (`memd_search`, `memd_get`, `memd_neighbors`, `memd_list`,
`memd_dream_report`, `memd_doc_search`, `memd_doc_get`, `memd_doc_list`) set
`readOnlyHint=true` and `idempotentHint=true`; `memd_inbox_done` sets
`idempotentHint=true`; `memd_forget`, `memd_doc_forget`, and `memd_review_inbox`
(which can irreversibly drop parked sessions via `dismiss_unreadable=true`) set
`destructiveHint=true`; `memd_update` and `memd_move` keep `destructiveHint=false` because
prior versions are preserved in `memory_history` (versions from a scope the caller cannot read, such as a private `user:<slug>` scope the memory has since left, are hidden from `history` and `restore`, as are reasons for moves into such a scope) (content changes are reversible via `restore`, and moves/renames are reversible via `memd_move`); and `memd_ingest_url` sets `openWorldHint=true` (`memd_ingest_local`, `memd_ingest_repo`, and `memd_ingest_wiki` are local-only,
so all four hint booleans remain `false`).

`MemoryType` is one of `user`, `feedback`, `project`, or `reference`.
`scope` is `global`, `project:<key>` (matching `^project:[A-Za-z0-9._-]{1,200}$`),
`user:<slug>`, or `team:<slug>` (with `<slug>` matching `^[a-z0-9][a-z0-9-]{0,63}$`).
Multi-user/team RBAC is enforced via `memd/auth.py` (`Authenticator`) and
`memd/policy.py` (`AccessPolicy`) across all MCP tools, RPC ops, hooks,
**Transcript Inbox**, **Session Injections**, documents, stats, backfill, and
`memd_dream_report` (see [ADR-0005](adr/0005-single-instance-rbac-and-access-policy.md)).
`user:<slug>` scopes are strictly private to their owner—even `admin` principals
(including `BOOTSTRAP_ADMIN`) are denied access to another user's scope.

### Memories

| Tool | Parameters | Description |
|------|------------|-------------|
| `memd_search` | `query: str`, `scope?: str`, `type?: MemoryType`, `k: int = 5` (clamped `1..25`), `tags?: list[str]`, `tag_mode: "any" \| "all" = "any"`, `since?: str`, `until?: str`, `include_expired: bool = False`, `explain: bool = False`, `as_of?: str` | Hybrid full-text + semantic search (RRF) over memories and ingested document chunks (`type`, `tags`, `since`, `until`, or `as_of` restricts search to memories only; `tag_mode="any"` is OR, `"all"` is AND). `tags` filters and stored memory/document tags are normalized to lowercase kebab-case. `scope`: `project:<key>` searches global + that project; `global` searches global only; omitted searches all authorized scopes (excluding other users' `user:<slug>` scopes). `since`/`until` accept ISO-8601 timestamps with timezone and filter `updated_at` on memories. `as_of` accepts an ISO-8601 timestamp with timezone and reconstructs which memories were active and valid at that point in time using `memory_history`, `expires_at`, and `supersedes` (returns `as_of`, `from_history`, and `superseded_by_as_of` when present; rejects `kinds=["doc"]`; does not increment `access_count`). Active memories past `expires_at` are hidden unless `include_expired=true`; memory results include `expires_at` when set (omitted when unset). When `explain=true`, each hit includes an `explain` object (`source`, `vec_rank`, `fts_rank`, `rrf`, `similarity`, `sim_term`, `boost_factor`, `boosts.{project,type,recency,access,doc_multiplier}`, `fused_score`, plus `pre_rerank_rank` and `rerank_score` when reranking is active). When `MEMD_RERANKER` is enabled, `score` reflects the reranker score (comparable within a single query response) rather than the fused RRF+boost score; prompt hooks skip reranking to stay within their 3 s budget. |
| `memd_get` | `name: str`, `scope?: str`, `as_of?: str` | Return full memory body, metadata (including `expires_at` when set), `[[name]]` / `[[relation:name]]` links (`links_to`, `linked_from`, and typed `link_edges`; relation prefixes are case-insensitive), and lineage (`supersedes` / `superseded_by` when present). When `as_of` is given (ISO-8601 with timezone), reconstructs the memory's state at that timestamp from `memory_history` without incrementing `access_count` (includes `as_of`, `from_history`, `version_id`/`version_changed_at` when reconstructed, and `expired_as_of` when expired at `as_of`). Historical `links_to`/`linked_from`/`link_edges` are returned empty (`[]`), and cross-scope moves fail closed on current-scope visibility. Pass `scope` if the name exists in multiple scopes. |
| `memd_neighbors` | `name: str`, `scope?: str`, `depth: 1 \| 2 = 1`, `relations?: list[str]`, `direction: "out" \| "in" \| "both" = "both"`, `limit: int = 50` (clamped `1..200`) | Read-only 1–2 hop neighborhood traversal over typed `[[link]]` edges (`related`, `causes`, `fixes`, `contradicts`, `depends_on`, `supersedes`) using bounded set-based 1–2 hop Postgres queries (`links_dst_id`, `links_src_relation`, `links_dst_relation` indexes) filtered by caller scope visibility. |
| `memd_save` | `name: str`, `type: MemoryType`, `description: str`, `body: str`, `scope: str`, `tags?: list[str]`, `expires_at?: str`, `supersedes?: str`, `force: bool = False` | Create a memory (`name` is slugified to kebab-case `^[a-z0-9][a-z0-9-]{0,99}$`; `tags` are normalized to unique lowercase kebab-case slugs, max 32). Optional `expires_at` (ISO-8601 with timezone; past timestamps are allowed with a non-blocking `warning`) hides the memory from default search/recall after expiry; optional `supersedes` accepts a memory name (same scope or `global`) or `scope/name`. Records advisory `source` from `X-Memd-Client` header → MCP `clientInfo.name` → `"mcp"` (normalized to a lowercase slug, max 64 chars). Refuses text matching `memd/guard.py` and near-duplicates above `MEMD_DEDUP_THRESHOLD` unless `force=true`. Memories over `480` estimated tokens are split into child chunks in `memory_chunks` for full search recall and return `chunks` plus a non-blocking `warning`. |
| `memd_update` | `name: str`, `reason: str`, `scope?: str`, `description?: str`, `body?: str`, `type?: MemoryType`, `status?: "active"`, `tags?: list[str]`, `expires_at?: str`, `supersedes?: str` | Update given fields and snapshot the previous version in `memory_history`. `tags` replaces the list when provided (pass `[]` to clear); omit to keep existing tags. `expires_at` and `supersedes` accept `""` to clear (omit to keep existing); past `expires_at` emits a non-blocking `warning`, and self-supersede is refused. `status="active"` revives an archived memory; use `memd_forget` to archive. Memories over `480` estimated tokens are re-chunked in `memory_chunks` and return `chunks` plus a non-blocking `warning`. |
| `memd_move` | `name: str`, `reason: str`, `from_scope?: str`, `to_scope?: str`, `new_name?: str` | Atomically re-scope (`global`, `project:<key>`, `user:<slug>`, or `team:<slug>`) and/or rename a memory's slug in place, preserving its `id`, `memory_history`, and in-scope `links`-table backlink edges while re-resolving outgoing links in the target scope and re-linking cross-scope referrers that lose visibility. Enforces `AccessPolicy.require_move` on both source and target scopes. Literal `[[old-name]]` text in other memories is not rewritten (`affected_backlinks` lists referrers to update). Snapshots prior `(scope, name)` in `memory_history` (revert a move/rename with `memd_move`; `restore` only restores content fields). Requires `to_scope`, `new_name`, or both. |
| `memd_forget` | `name: str`, `reason: str`, `scope?: str` | Soft-delete (archive) a memory. Snapshot is kept in `memory_history`. |
| `memd_list` | `scope?: str`, `type?: MemoryType`, `tags?: list[str]`, `tag_mode: "any" \| "all" = "any"`, `since?: str`, `until?: str`, `include_expired: bool = False` | Compact index of active memories (`name`, `type`, `description`, `tags`, optional `expires_at`). Filter by `tags` (`"any"` OR / `"all"` AND), `since`/`until` (`updated_at`), and `include_expired`. |
| `memd_dream_report` | `scope?: str`, `similarity_threshold: float = 0.82` (`0.5..1.0`, validated), `max_pairs: int = 20` (clamped `1..100`), `stale_days: int = 90` (clamped `1..3650`), `expiring_soon_days: int = 14` (clamped `1..365`) | Read-only consolidation pre-scan: `pgvector` HNSW near-duplicate pairs (`LATERAL ... LIMIT 25`), candidate `[[links]]` for unlinked pairs with similarity `0.75–0.90` (`suggested_links`, `suggested_link_count`), broken `[[wikilinks]]`, expired/expiring memories (`expired_memories`, `expired_memory_count`, `expiring_memories`, `expiring_memory_count`), oversized memories (> `480` estimated tokens; returns `oversized_token_limit`, `oversized_memories`, `oversized_memory_count`), high-`access_count` stale memories (`stale_high_access_memories`, `stale_high_access_count`), and stale memories (`max_pairs` caps each returned list; `scope` matches `memd_search` semantics). Used at the start of `daydream` Phase 2. |

### Transcript Inbox

| Tool | Parameters | Description |
|------|------------|-------------|
| `memd_review_inbox` | `limit: int = 2` (clamped `1..5`), `retry_unreadable: bool = False`, `dismiss_unreadable: bool = False` | Return transcript excerpts of pending sessions for review. Transcripts are opened with `O_NOFOLLOW \| O_NONBLOCK`, restricted to regular files up to `50 MiB` (`MAX_TRANSCRIPT_BYTES`). Unreadable transcripts are parked with their error; `retry_unreadable=true` requeues them and `dismiss_unreadable=true` drops them. |
| `memd_inbox_done` | `session_ids: list[str]` | Mark reviewed sessions as done so they leave the inbox. |

### Documents

All returned document text is redacted via `memd/guard.py` and wrapped in
`<memd-document trust="untrusted">` (`memd/ingest.py`).

| Tool | Parameters | Description |
|------|------------|-------------|
| `memd_ingest_url` | `url: str`, `scope: str = "global"`, `tags?: list[str]`, `note?: str`, `refresh: bool = False`, `follow: bool = True`, `max_pages?: int`, `depth?: int` | Fetch a web page or PDF via `memd-fetch`, chunk and embed it. With `follow=true`, crawls same-host sub-pages (default `depth=1`, `max_pages=25`; max `depth=3`, `max_pages=500`). |
| `memd_ingest_local` | `path: str = ""`, `scope: str = "global"`, `tags?: list[str]`, `note?: str`, `refresh: bool = False`, `recursive: bool = True`, `max_files?: int` | Ingest UTF-8 text/markup files (`.md`, `.markdown`, `.txt`, `.rst`, `.adoc`) from `MEMD_DOCS_DIR` (default `/docs`, read-only mount), stored under `local://<rel_posix_path>`. Refuses traversal, hidden dotfiles/dotdirs, and symlinks; `max_files` defaults to `MEMD_LOCAL_MAX_FILES` (`100`, clamped `1..500`). Requires an admin token. |
| `memd_ingest_repo` | `path: str = ""`, `scope: str = "global"`, `tags?: list[str]`, `note?: str`, `refresh: bool = False`, `include_code: bool = False`, `include_history: bool = True`, `history_commits: int = 50` (clamped `1..500`), `max_files?: int` | Ingest a repository directory and optional git history from `MEMD_DOCS_DIR` (`/docs:ro`), stored as `repo://<repo_rel>/<file_rel>` and `repo://<repo_rel>/git-history` (never exposes host paths or author emails). Prioritizes high-signal docs (`README`, `AGENTS`, `GLOSSARY`, ADRs, `docs/*`), skips dotfiles/dotdirs, symlinks (`O_NOFOLLOW`), binaries, lockfiles, secret-like filenames, and `.gitignore` entries (`git ls-files` with root `.gitignore` fallback). `include_code=true` adds common source/config extensions; `include_history=true` degrades gracefully via `history_warning` if `git` is unavailable or the directory is not a git repo. Requires an admin token. |
| `memd_ingest_wiki` | `path: str = ""`, `scope: str = "global"`, `tags?: list[str]`, `note?: str`, `refresh: bool = False`, `max_files?: int` | Ingest a local wiki export directory (Markdown or HTML: Outline, GitHub Wiki, Obsidian, Notion, Confluence, MediaWiki) from `MEMD_DOCS_DIR` (`/docs:ro`), stored as `wiki://<space>/<page>` (never exposes host paths). Preserves space/hierarchy/frontmatter metadata (`title`, `tags`, `parent`, `updated_at`), skips dotfiles/dotdirs, symlinks (`O_NOFOLLOW`), and asset directories, and runs through `guard.redact` + `ingest.wrap_untrusted`. `refresh=true` without `tags` keeps stored tags (including frontmatter tags a page no longer has) and adds new frontmatter tags; passing `tags` replaces the stored tags (`[]` drops them), and frontmatter tags are still added. A page keeps at most 32 tags, yours and stored ones first. The result counts `ingested`, `refreshed`, `restored`, `unchanged`, `skipped_existing`, and `failed` pages. Requires an admin token. |
| `memd_doc_search` | `query: str`, `scope?: str`, `k: int = 5` (clamped `1..25`) | Search ingested document chunks only. |
| `memd_doc_get` | `document_id: str`, `chunks?: list[int]` | Return document metadata and requested chunk indices (pass `chunks=[]` for metadata only, or omit for all chunks). |
| `memd_doc_list` | `scope?: str`, `tag?: str` | List active ingested documents (`tag` is normalized to lowercase kebab-case when non-empty). |
| `memd_doc_forget` | `document_id: str`, `include_subpages: bool = True` | Archive a document (and, by default, sub-pages ingested from it). |

### MCP Prompts

| Prompt | Claude Code command | Parameters | Purpose |
|--------|---------------------|------------|---------|
| `daydream` | `/mcp__memd__daydream` | `scope?: str`, `focus?: str` | Phase 1: drain the transcript inbox into durable memories. Phase 2: reflect across memories to add `[[links]]`/sharper descriptions directly and propose merges, archives (including expired/expiring items), and contradiction fixes for approval. |

## HTTP & RPC API (`memd`, `:7811`)

Every endpoint except `GET /healthz` requires `Authorization: Bearer <token>`.

- `GET /healthz` — Returns `200 {"status": "ok", "version": "0.2.0"}` once startup finishes (returns `503 {"status": "starting"}` if `state.memd` is not yet initialized; note that under uvicorn, HTTP connections are accepted once ASGI lifespan startup completes). Includes `X-Content-Type-Options: nosniff` and `Referrer-Policy: no-referrer`.
- `POST /mcp` — MCP Streamable HTTP endpoint (DNS-rebinding protection restricts `Host` to `127.0.0.1`, `localhost`, and `[::1]` plus any opt-in entries from `MEMD_EXTRA_ALLOWED_HOSTS` such as `memd-internal:*`, and restricts `Origin` to loopback).
- `POST /api/rpc` — JSON RPC endpoint for hooks, scripts, and integrations (enforces Bearer auth, not MCP's loopback `Host`-header check). Request body: `{"op": "<op>", "args": {...}}` (capped at `2 MiB` / `MAX_RPC_BODY_BYTES`, with duplicate/invalid `Content-Length` rejected). Responses include `X-Content-Type-Options: nosniff`, `Referrer-Policy: no-referrer`, and `Cache-Control: no-store`. Returns `200 {"result": ...}`, `400 {"error": ...}` (malformed body/`op`/`args`, unknown args, `MemdError`, or database validation/integrity error with class + SQLSTATE only), `404` for unknown ops, `413` for bodies exceeding `2 MiB`, `504` when a query hits the `30s` connection `statement_timeout`, or `500` on unexpected DB errors. For `op: "save"`, `args.source` (sanitized to a lowercase slug, max 64 chars) falls back to the `X-Memd-Client` header, then `"manual"`, when omitted or blank.

### Supported RPC Ops

`save`, `get`, `neighbors`, `update`, `move`, `forget`, `list`, `history`, `restore`, `search`,
`hook_session_start`, `hook_prompt`, `inbox_add`, `inbox_review`, `inbox_done`,
`ingest_url`, `ingest_local`, `ingest_repo`, `ingest_wiki`, `doc_search`, `doc_get`, `doc_list`, `doc_forget`, `dream_report`,
`backfill_memory_chunks`, `stats`, `whoami`, `user_create`, `user_list`,
`user_deactivate`, `team_create`, `team_list`, `team_add_member`,
`team_remove_member`, `token_issue`, `token_list`, `token_revoke`,
`project_assign`.

Note that `history`, `restore`, `hook_session_start`, `hook_prompt`, `inbox_add`
(for multi-user tokens, `transcript_path` must remain under
`<MEMD_HOST_TRANSCRIPTS_DIR>/<user_slug>/`, verified both at queue time and after
symlink resolution at review time),
`backfill_memory_chunks` (optional `scope` arg; chunks pre-existing oversized
active memories that have no `memory_chunks` rows yet), `stats`, `whoami`
(returns the authenticated caller's non-secret `Principal` summary), and the
admin/team/token/project management ops (`user_*`, `team_*`, `token_*`,
`project_assign`; `token_issue` returns the raw token once, non-admin callers
may list/revoke only their own tokens, and team `owner`s may manage their own
team's membership) are exposed
on `/api/rpc` (for hooks and administration; see [Host CLI](../README.md#host-cli)
for `cli/memd_cli.py`) rather than as MCP tools.

Extra RPC-only arguments on shared ops: `search` accepts `kinds: list["memory" | "doc"]`
and `count_access: bool = True`
(when `since`/`until` are passed with explicit `kinds=["doc"]`, they filter
`d.fetched_at`; `explain` is supported on both MCP `memd_search` and RPC `search`),
`list` accepts `status` and `exact_scope`, `get` accepts
`count_access`, and `save` accepts `created_at`, `source`, and `status` (default `active`; other statuses skip the near-duplicate check). `memory_history`
snapshots record `tags`, `expires_at`, and `supersedes`; `restore` preserves
existing values when restoring pre-migration snapshots that omit those keys, and
clears `supersedes` if the referenced target was hard-deleted.

Host CLI (`cli/memd_cli.py`): `list` and `search` accept `--since`, `--until`,
and `--include-expired`; `import <dir>` is the dry-run-by-default companion to `export` (`--scope`, `--default-type`, `--reason`, `--apply`, `--force`, `--json`), enforcing symlink/traversal/size/UTF-8 checks and server-side `guard.py` / `slugify` / RBAC, restoring each memory's `status` (`active`, `archived`, or `pending_review`; any other value is reported as an error), and reporting near-duplicates the server refused as errors (`--force` saves them); `get` displays `Expires at:`, `Supersedes:`, and
`Superseded by:` when present; `export` passes `include_expired=true` for
active memories (with an `"unknown arguments"` fallback for older servers) and
writes `expires_at`, `supersedes`, and `superseded_by` to YAML frontmatter when
present.

## Optional Web UI (`memd-ui`, `profiles: ["ui"]`, `:7812`)

`memd-ui` (`memd_ui/app.py`, `Dockerfile.ui`) is a standalone, stdlib-only HTTP
server and read-only RPC proxy enabled only via `docker compose --profile ui up -d memd-ui`.

- **Binding**: `127.0.0.1:7812:8080` in `deploy/compose.yaml` (`MEMD_UI_LISTEN_HOST` defaults to `127.0.0.1` in `memd_ui/config.py`, set explicitly to `0.0.0.0` in compose; `MEMD_UI_LISTEN_PORT` defaults to `8080`; `MEMD_UI_TIMEOUT` defaults to `15.0` s).
- **Network**: isolated `ui-net` (`internal: true`) reaching `http://memd-internal:7811/api/rpc` only (no direct DB or `memd-fetch` access), plus `egress` solely for Docker port publishing.
- **Read-only scoping**: `memd-ui` validates and forwards only its single configured `MEMD_API_TOKEN` / `MEMD_API_TOKEN_FILE` upstream (`401` for any other token). To limit what the UI can browse, configure `memd-ui` at deploy time with a user-scoped or `read_only` API token (issued via `cli/memd_cli.py token issue <slug> --label ui --read-only`) instead of the bootstrap admin token; `user:<other>` remains hidden even for admins.
- **Endpoints**: `GET`/`HEAD /healthz` (unauthenticated), `GET`/`HEAD /`, `/index.html`, and explicit static allowlist (`/static/styles.css`, `/static/app.js`), and `POST /api/rpc`.
- **Security checks**:
  - Loopback `Host` header validation (`421` otherwise); duplicate security headers and `Transfer-Encoding` rejected (`400`).
  - Same-host/port loopback `Origin` (`http://` only) and `Sec-Fetch-Site: cross-site` rejection on `POST` (`403`).
  - Constant-time `Authorization: Bearer <token>` check on `/api/rpc` (`401`).
  - Read-only RPC op allowlist: `stats`, `list`, `get`, `history`, `search`, `dream_report`, `doc_list`, `doc_get`, `doc_search` (`403` for all write/destructive ops). Forces `count_access=False` on `get`.
  - Strict CSP (`default-src 'self'`, `img-src 'none'`, no inline scripts/styles), `X-Content-Type-Options: nosniff`, `Referrer-Policy: no-referrer`, and `Cache-Control: no-store` on all JSON responses (including `/api/rpc`, `/healthz`, and errors).
  - Frontend uses `sessionStorage` only for the Bearer token and renders all memory/document content with `textContent` (never `innerHTML`).

## `memd-fetch` API & Policy (`:8080`, internal only)

- `GET /healthz` — Returns `200 {"status": "ok", "version": "0.2.0"}`.
- `POST /fetch` — Request body: `{"url": "...", "etag"?: "...", "last_modified"?: "..."}` (capped at `16 KiB` / `MAX_REQUEST_BYTES`; URLs capped at `2048` chars; userinfo, query strings, fragments, and control characters are stripped from logged URLs).
  - `200`: `{"status": "ok", "final_url", "title", "content_type", "etag", "last_modified", "text", "links"}` or `{"status": "not_modified"}`.
  - `400`: Invalid JSON, duplicate/invalid `Content-Length`, missing/non-string/oversized `url`, or non-string `etag`/`last_modified` (`code`: `bad_request`).
  - `403`: Policy violation (`code`: `bad_scheme`, `bad_url`, `blocked_port`, `blocked_host`, `blocked_address`, `dns_error`).
  - `413`: Request body exceeds `16 KiB` (`code`: `too_large`).
  - `422`: Fetch/extraction error (e.g. `too_large` including PDFs exceeding `200` pages / `max_text_bytes`, `bad_pdf`, `network_error`).

### `fetch.yaml` Schema

See [fetch.yaml.example](../fetch.yaml.example) for a starter file.

```yaml
allow_hosts: []      # e.g. "wiki.example.com", "git.example.com:8443", "[2001:db8::1]:8080"
allow_cidrs: []      # private CIDR ranges permitted for any host resolving into them
limits:
  max_bytes: 10485760      # raw response size limit (10 MiB; must be positive int)
  max_text_bytes: 1000000  # extracted text size limit (1 MB; must be positive int)
  connect_timeout: 10      # seconds (must be finite positive number)
  total_timeout: 30        # seconds (must be finite positive number)
  max_redirects: 5         # must be int >= 0
```

Invalid `allow_hosts` entries (empty values, unclosed/malformed IPv6 literals,
invalid or out-of-range ports outside `1..65535`) and invalid or
non-finite/non-positive `limits` values (including booleans) fail at startup
with `PolicyError` (`code`: `bad_policy`). Hostnames are stripped of trailing
dots and IPv6 literals (bracketed or bare) are canonicalized on load and in
`check_url()`.

**Always-blocked destinations** (enforced even if allowlisted):
- Schemes other than `http`/`https`, or URLs with embedded credentials.
- Ports other than `80`/`443` unless explicitly paired with the host in `allow_hosts`.
- Loopback (`127.0.0.0/8`, `::1/128`), unspecified (`0.0.0.0/8`, `::/128`), link-local and cloud metadata (`169.254.0.0/16`, `fe80::/10`, `fd00:ec2::254/128`), multicast/reserved ranges (`224.0.0.0/4`, `240.0.0.0/4`, `255.255.255.255/32`, `ff00::/8`), and the container's own IPv4/IPv6 Docker networks and default gateways (read from `/proc/net/route` and `/proc/net/ipv6_route`).
- Non-allowlisted internal hostnames (`localhost`, single-label hosts, and `.local`, `.internal`, `.localhost`, `.localdomain`, `.home.arpa`).

### Custom / Self-Signed CA Certificates

`memd-fetch` calls `ssl.create_default_context()` using the container's default
CA bundle. If an allowlisted internal HTTPS host uses a private CA or
self-signed certificate (for example, behind a local reverse proxy), fetches
fail with `CERTIFICATE_VERIFY_FAILED`.

Build a combined PEM bundle that keeps the system CAs alongside your local
CA/certificate (setting `SSL_CERT_FILE` to *only* the local certificate would
break verification for public HTTPS sites):

```bash
# Example from your Compose directory (copy system CAs from the image, then append your CA)
mkdir -p certs
docker run --rm --entrypoint cat ghcr.io/jamesbspencer/memd-fetch:latest \
  /etc/ssl/certs/ca-certificates.crt > ./certs/combined-ca.pem
cat /path/to/local-ca.crt >> ./certs/combined-ca.pem
chmod 644 ./certs/combined-ca.pem
```

Mount the bundle read-only into `memd-fetch` and set `SSL_CERT_FILE` in your
Compose file:

```yaml
services:
  memd-fetch:
    environment:
      SSL_CERT_FILE: /certs/combined-ca.pem
    volumes:
      - ./certs/combined-ca.pem:/certs/combined-ca.pem:ro
```

Recreate `memd-fetch` (`docker compose up -d memd-fetch`) after updating the
bundle. Keep the CA certificate file world-readable (`0644`) so the non-root
container user can read it; never put private keys in the bundle.

## Secret Guard (`memd/guard.py`)

Memories (`memd_save`, `memd_update` including `tags` and `supersedes`, and `reason`/`to_scope`/`new_name` in `memd_move`) are rejected if they match any pattern below; ingested documents have matches replaced with `[REDACTED:<kind>]`:

- `private-key` (PEM private key blocks)
- `aws-access-key-id`, `aws-secret-access-key`
- `github-token` (`gh[pousr]_*`, `github_pat_*`)
- `slack-token`, `slack-webhook`
- `vault-token` (`hv[sbr].*`)
- `jwt`, `bearer-token`
- `anthropic-key` (`sk-ant-*`), `openai-key` (`sk-*`, `sk-proj-*`, `sk-svcacct-*`)
- `password-assignment` (`password|passwd|pwd|secret|api_key|api_token|access_token|auth_token|client_secret`, with optional `_`/`-` prefixes, followed by `:` or `=`)

## Database Schema & Migrations

Migrations in `memd/migrations/` run automatically at startup under a PostgreSQL
advisory lock and are recorded in `schema_migrations`.

| Migration | Summary |
|-----------|---------|
| `001_init.sql` | Core tables (`memories` including `supersedes` self-FK, `memory_history`, `links`, `inbox`, `documents`, `document_versions` (no longer written; old rows are kept), `chunks`, `session_injections`), `vector(384)` HNSW cosine indexes, and generated `tsvector` GIN indexes. |
| `002_subpages.sql` | Adds `links` and `parent_id` columns to `documents` for sub-page crawling. |
| `003_project_keys.sql` | Adds `project_keys` table to disambiguate repositories with colliding directory names using opaque hashes. |
| `004_project_key_aliases.sql` | Allows multiple `repo_id` hashes per project key (origin-URL hash and path hash) so moving a checkout or changing a remote preserves the key. |
| `005_inbox_unreadable.sql` | Adds `unreadable_at` and `last_error` to `inbox` so unreadable transcripts are parked instead of dropped. |
| `006_inbox_scope_unknown.sql` | Adds `scope_unknown` boolean to `inbox` so sessions whose git identity could not be resolved prompt for scope during `daydream`. |
| `007_memory_tags.sql` | Adds `tags text[] NOT NULL DEFAULT '{}'` and GIN index `memories_tags_gin` to `memories` for `AND`/`OR` tag filtering. |
| `008_memory_chunks.sql` | Adds `memory_chunks` (`vector(384)`, HNSW cosine index, generated `tsvector` + GIN index, `ON DELETE CASCADE`) for parent/child chunking of oversized memories. |
| `009_memory_expires_at.sql` | Adds nullable `expires_at timestamptz` and partial index `memories_expires_at` (`WHERE expires_at IS NOT NULL`) for expiration sweeps/reports, plus partial index `memories_supersedes` (`WHERE supersedes IS NOT NULL`) for `superseded_by` lookups. |
| `010_multi_user.sql` | Adds `users`, `teams`, `team_members`, `api_tokens` (SHA-256 `token_hash` hex CHECK + `token_prefix`), and normalized `project_owners` (keyed by canonical project `key`); expands `scope` CHECK constraints on `memories` and `documents` for `user:<slug>` and `team:<slug>`; adds nullable `created_by`/`updated_by` and `inbox`/`session_injections` `user_id` columns. |
| `011_session_injections_user_pk.sql` | Replaces `session_injections_pkey` with unique expression index `session_injections_user_session_item` on `(session_id, item_id, COALESCE(user_id, '00000000-0000-0000-0000-000000000000'::uuid))` so concurrent users sharing a `session_id` (including bootstrap admin `NULL` rows) stay isolated. |
| `012_inbox_user_pk.sql` | Replaces `inbox_pkey` with unique expression index `inbox_user_session` on `(session_id, COALESCE(user_id, '00000000-0000-0000-0000-000000000000'::uuid))` so concurrent users sharing a `session_id` cannot collide or leak ownership. |
| `013_link_relations.sql` | Adds optional typed `relation` column (`related` default, plus `causes`, `fixes`, `contradicts`, `depends_on`, `supersedes`) to `links` along with `links_dst_id`, `links_src_relation`, `links_dst_relation`, and `memory_history_memory_changed_at` indexes for 1–2 hop traversal and `as_of` lookups. |
