# AGENTS.md — memd

Instructions for coding agents working in this repository.

`memd` is a local-only memory service for Claude Code and other MCP/RPC clients:
an MCP server (`memd/`), a URL fetcher (`memd_fetch/`), an optional read/audit
web UI (`memd_ui/`), a hook script (`hooks/memd_hook.py`), an Open WebUI filter
(`integrations/openwebui/memd_filter.py`), a host CLI
(`cli/memd_cli.py`), and pgvector storage,
run with Docker Compose from `/opt/memd`. See [README.md](README.md) for
architecture and installation, [docs/claude-code.md](docs/claude-code.md) for
the step-by-step Claude Code setup, [docs/clients.md](docs/clients.md) for the
client reference (Claude Code, Gemini, Codex/ChatGPT, Open WebUI, Ollama, RPC scripts), and
[docs/reference.md](docs/reference.md) for API, policy, and schema details.

## Build and verify

```bash
docker build -t memd:dev .
docker build -f Dockerfile.fetch -t memd-fetch:dev .
docker build -f Dockerfile.ui -t memd-ui:dev .   # optional ui profile
cd /opt/memd && MEMD_TAG=dev docker compose up -d && docker compose ps
curl -s http://127.0.0.1:7811/healthz
```

- To test an image without replacing the running stack, build under a scratch
  tag and run `docker run --rm --entrypoint python <image> -c '...'`.
  Embedding smoke test:
  `from memd import embed; print(len(embed.create("fastembed", "BAAI/bge-small-en-v1.5", "/models").query("x")))`
  should print `384`.
- To exercise the API or check stack health/auth quickly, run
  `python3 cli/memd_cli.py doctor` (or `stats`, `list`, `get`, `search`, `history`, `restore`,
  `export`, `import`, `rpc`, `whoami`, `user`, `team`, `token`, `project`). Raw requests can also POST to `/api/rpc` (`{"op": "...", "args": {...}}`)
  or `/mcp` with `Authorization: Bearer $(cat /opt/memd/secrets/api_token)`.
  Read the token into a variable; never echo or log it.
- **Lint & unit tests**: `ruff check .` (configured in `pyproject.toml`) and
  `pytest` (`tests/`, no database or ONNX model required). Both run
  automatically on pull requests and pushes to `main` via
  `.github/workflows/ci.yml` alongside Compose/YAML and markdown link checks.
  `MEMD_EMBEDDER=fake` provides deterministic embeddings for writing additional
  tests.
- **Integration tests**: unit tests use fakes, so SQL changes also need
  `tests/test_postgres_integration.py`. It is skipped unless `MEMD_TEST_DSN`
  points at a pgvector server (each test creates and drops its own database) and
  needs the packages in `memd/requirements.txt`. CI runs it in its own job.
- Python is 3.12 in the images. If `/tmp` is mounted `noexec`, place any local
  venv under `~/.venvs/memd`.

## Runtime state (`/opt/memd`, not in git)

`compose.yaml`, `.env` (optional), `fetch.yaml`, `secrets/{api_token,db_password}`
(mode `0400`), and `pgdata/`. When inspecting secrets, show only key names and
lengths.

The repo is public (`github.com/jamesbspencer/context-vault`). Keep work
identifiers and workstation details out of code, docs, and commits.

## Task-specific rules

<important if="you are committing, opening a PR, or updating documentation">
- Personal project, not tracked in Jira: branches are `feature/<slug>`, commits
  are `<type>(memd): <subject>` with a body explaining why. Get explicit
  approval before committing, pushing, or opening a PR (for each step).
- Commits here are **unsigned** by the user's decision (2026-12-12), an
  exception to any global GPG rule, and use the GitHub no-reply email set in
  the repo's local git config. Keep signing disabled and use the no-reply email.
- The Claude Code registration command and hook JSON appear in both
  `docs/claude-code.md` and `docs/clients.md`; update them together.
- Update `CHANGELOG.md` (under `## Unreleased`) and `TODO.md` (when present)
  with merged PRs, current `main` SHA, branch, test status, and remaining
  items before closing out a slice or opening a PR.
</important>

<important if="you are editing deploy/compose.yaml, /opt/memd/, memd/migrations/, or database schema">
- `deploy/compose.yaml` is the source of `/opt/memd/compose.yaml`. Edit the repo
  copy, then install it with `install -m 640 deploy/compose.yaml /opt/memd/compose.yaml`.
  Never leave changes only in `/opt/memd`; that is how the original was lost.
- Back up with `pg_dump` (see [README.md](README.md)) before changing
  migrations or the database.
- **Migrations** in `memd/migrations/NNN_name.sql` are applied once each, in
  filename order, and recorded in `schema_migrations`. Add a new numbered file
  instead of editing an applied migration.
</important>

<important if="you are changing dependencies or the embedding model">
- **Dependencies**: each service (`memd/` and `memd_fetch/`) has a
  `requirements.txt` listing direct dependencies and a `constraints.txt`
  pinning the full set. Change both together, and rebuild to verify resolution.
- **Embedding model**: baked in at build time; runtime runs with
  `HF_HUB_OFFLINE=1`. Changing `MEMD_MODEL` or `embed.DIM` (`384`) requires a
  rebuild, a migration for the vector columns, and re-embedding existing rows.
</important>

<important if="you are editing memd_fetch/, memd/local_docs.py, memd/wiki_ingest.py, memd/ingest.py, memd/guard.py, or secret-checked write paths in memd/server.py">
- **Untrusted content**: anything from `memd-fetch` or local docs (`memd/local_docs.py`) is untrusted data. Keep both `ingest.wrap_untrusted` and `guard.redact` on every path that returns document text.
- **Local docs mount** (`memd/local_docs.py`): keep paths strictly relative to
  `MEMD_DOCS_DIR` (`/docs:ro`), stored as `local://<rel_posix_path>` (never host
  paths), rejecting `..` traversal, dotfiles/dotdirs, and symlinks (`O_NOFOLLOW`).
- **Secrets**: `memd_save` (including `tags` and `supersedes`), `memd_update` (including `tags` and `supersedes`), and `memd_move` (`reason`, `to_scope`, `new_name`) refuse text matching `guard.py`.
  Keep this enforced; memories point to where a credential lives (e.g., a Vault
  path) rather than storing its value.
- **Fetch policy** (`memd_fetch/policy.py`): loopback, link-local, metadata,
  and the container's own networks stay blocked even when allowlisted. Route
  every new redirect or connection path through `check_url` / `resolve_checked_all`.
</important>

<important if="you are changing MCP tools, annotations, prompts, or tool-name hints in memd/server.py or memd/hooks_inbox.py">
- **Tool names**: prefix every MCP tool with `memd_` (`memd_search`,
  `memd_doc_list`, …), including mentions in hint and hook text. Keep RPC op
  names (`/api/rpc`) and `Memd` service methods unprefixed.
- **Tool annotations**: every `@mcp.tool` in `memd/server.py` must declare
  explicit `annotations=_ann(...)` (`title` and all four MCP hint booleans) so
  clients never fall back to worst-case defaults; enforced by
  `tests/test_mcp_annotations.py`.
- **Skills are MCP prompts** (`@mcp.prompt` in `memd/server.py`), not local
  skill files, so they ship and version with the server. Keep prompt names
  unprefixed (`daydream`), because Claude Code exposes them as
  `/mcp__memd__<name>`. Prompts that modify memories apply only additive edits
  themselves and leave merges, archives, and contradiction fixes for user approval.
</important>

<important if="you are editing hooks/memd_hook.py, memd/hooks_inbox.py, or integrations/openwebui/memd_filter.py">
- **Hook script** (`hooks/memd_hook.py`) runs on Claude Code (default), Gemini
  CLI (`--client gemini`), and Codex CLI (`--client codex`) lifecycle events:
  keep it standard-library only, loopback-only (validating `MEMD_RPC_URL` with
  no embedded credentials or control chars, bypassing `http_proxy`, and disabling
  redirects and non-HTTP(S) handlers), fail-open (always exit `0`), and fast (`3 s`
  budget on `prompt`, `5 s` on `session-start` / `pre-compact` / `session-end`,
  git lookup included; each budget must stay under the matching `timeout` in
  client settings). It calls RPC ops by name (`hook_session_start`,
  `hook_prompt`, and `inbox_add` for Claude Code only); keep those names in sync.
  Pipe-test changes with a JSON payload on stdin before committing.
- **Hook output** is capped at `CONTEXT_LIMIT` (`9,000` chars in
  `memd/hooks_inbox.py`), because Claude Code caps hook `additionalContext` at
  `10,000`.
- **Open WebUI filter** (`integrations/openwebui/memd_filter.py`): keep
  `prompt_scope_unknown = project_key is None` when calling `hook_prompt` so an
  explicit `global` scope never searches `project:*` memories.
</important>

<important if="you are editing cli/memd_cli.py or memd_ui/">
- **Host CLI** (`cli/memd_cli.py`): keep it standard-library only, loopback-only
  (bypassing `http_proxy`, with redirects and non-HTTP handlers disabled), and
  never echo or log the token. It calls `/healthz` and RPC ops (`stats`, `list`,
  `search`, `get`, `history`, `restore`, `whoami`, and `user_*`/`team_*`/`token_*`/`project_assign`). Keep `export` path-traversal/symlink
  guarded (`_safe_segment` + `is_relative_to(out_root)`), atomic, and its YAML
  frontmatter serialization standard-library only.
- **Optional web UI** (`memd_ui/`): keep it standard-library only, offline (no
  external CDNs or inline scripts/styles), strictly read-only (`READ_ONLY_OPS`
  allowlist with `count_access=False` forced on `get`), loopback-only (`Host`
  and `Origin` checks + `Sec-Fetch-Site: cross-site` rejection), Bearer-authenticated
  on `/api/rpc`, and XSS-safe (`textContent` only, never `innerHTML`).
</important>

## Agent skills

- When creating, querying, or updating GitHub issues and specs in
  `jamesbspencer/context-vault` (via `gh`), read `docs/agents/issue-tracker.md`.
- When triaging or labeling issues (canonical set: `needs-triage`,
  `needs-info`, `ready-for-agent`, `ready-for-human`, `wontfix`), read
  `docs/agents/triage-labels.md`.
- When recording domain terms or ADRs (`GLOSSARY.md` and `docs/adr/`, created
  lazily when needed), read `docs/agents/domain.md`.
