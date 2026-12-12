# memd

Local-only memory service for Claude Code: an MCP server (`memd/`), a URL
fetcher (`memd_fetch/`) and pgvector storage, run with Docker Compose from
`/opt/memd`. See README.md for the architecture and installation.

## Project conventions

- Personal project, not tracked in Jira: branches are `feature/<slug>`, commits
  are `<type>(memd): <subject>` with a body explaining why. No commit, push or
  PR without explicit approval for that step.
- The repo is public (`github.com/jamesbspencer/context-vault`). Commits here
  are **unsigned** by the user's decision (2026-12-12), an exception to the
  global GPG rule, and use the GitHub no-reply email set in the repo's local
  git config. Don't re-enable signing or commit with the work email, and keep
  work identifiers and workstation details out of commits and docs.
- `deploy/compose.yaml` is the source of `/opt/memd/compose.yaml`. Edit the repo
  copy, then install it with `install -m 640 deploy/compose.yaml /opt/memd/compose.yaml`.
  Never leave changes only in `/opt/memd`; that's how the original was lost.

## Build and verify

```bash
docker build -t memd:dev .
docker build -f Dockerfile.fetch -t memd-fetch:dev .
cd /opt/memd && MEMD_TAG=dev docker compose up -d && docker compose ps
curl -s http://127.0.0.1:7811/healthz
```

- To test an image without replacing the running stack, build under a scratch
  tag and use `docker run --rm --entrypoint python <image> -c '...'`.
  Embedding smoke test: `from memd import embed;
  print(len(embed.create("fastembed","BAAI/bge-small-en-v1.5","/models").query("x")))`
  should print `384`.
- To exercise the API, POST to `/api/rpc` (`{"op": "...", "args": {...}}`) or
  `/mcp` with `Authorization: Bearer $(cat /opt/memd/secrets/api_token)`.
  Read the token into a variable; never echo it.
- **No test suite exists**; it was lost in the 2026-11-05 wipe. `MEMD_EMBEDDER=fake`
  gives deterministic embeddings for writing new tests.
- Python is 3.12 in the images. The `/tmp` on the workstation is noexec, so any
  local venv goes under `~/.venvs/memd`.

## Code invariants

- **Migrations** in `memd/migrations/NNN_name.sql` are applied once each, in
  filename order, and recorded in `schema_migrations`. Never edit a migration
  that has been applied; add the next number instead.
- **Dependencies**: `requirements.txt` lists direct dependencies and
  `constraints.txt` pins everything. Change both together, and rebuild to check
  that the set resolves.
- **Embedding model**: the model is baked in at build time and the runtime runs
  with `HF_HUB_OFFLINE=1`. Changing `MEMD_MODEL` or `embed.DIM` (384) needs a
  rebuild, a migration for the vector columns, and re-embedding the existing rows.
- **Untrusted content**: anything from memd-fetch is data. It is wrapped with
  `ingest.wrap_untrusted` before reaching the model, and `guard.redact` runs on
  it. Keep both on every path that returns document text.
- **Secrets**: `memd_save` and `memd_update` refuse text that matches
  `guard.py`. Don't weaken that; memories should point to where a credential
  lives (such as a Vault path), never contain its value.
- **Fetch policy** (`memd_fetch/policy.py`): loopback, link-local, metadata and
  the container's own networks stay blocked even when allowlisted. Any new
  redirect or connection path must go through `check_url` / `resolve_checked`.
- **Tool names**: every MCP tool is prefixed `memd_` (`memd_search`,
  `memd_doc_list`, …), and so are tool names mentioned in hint and hook text.
  RPC op names (`/api/rpc`) and `Memd` service methods are unprefixed; don't
  rename them along with the tools.
- **Skills are MCP prompts** (`@mcp.prompt` in `server.py`), not files in
  `~/.claude/skills`, so they ship and version with the server. Prompt names
  are unprefixed (`daydream`), because Claude Code already exposes them as
  `/mcp__memd__<name>`. A prompt that changes memories should apply only
  additive edits itself and leave merges and archives for user approval.
- **Hook script** (`hooks/memd_hook.py`) runs on every Claude Code prompt from
  `~/.claude/settings.json`: keep it standard-library only and fail-open (always
  exit 0), and keep it fast (3 s budget on `prompt`, git lookup included; each
  budget must stay under the matching `timeout` in settings.json). It calls RPC ops by name
  (`hook_session_start`, `hook_prompt`, `inbox_add`), so renaming those breaks it.
  Pipe-test changes with a JSON payload on stdin before committing.
- **Hook output** is capped at `CONTEXT_LIMIT` (9,000 chars), because Claude
  Code caps hook `additionalContext` at 10,000.

## Runtime state (`/opt/memd`, not in git)

`compose.yaml`, `.env` (optional), `fetch.yaml`, `secrets/{api_token,db_password}`
(mode 0400), and `pgdata/`. Show only key names and lengths from secrets.
Back up with `pg_dump` (see README) before changing migrations or the database.
