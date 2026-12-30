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
The Claude Code registration command and hook JSON appear in both
`claude-code.md` and `clients.md`; change them together.

## Project conventions

- Personal project, not tracked in Jira: branches are `feature/<slug>`, commits
  are `<type>(memd): <subject>` with a body explaining why. No commit, push, or
  PR without explicit approval for that step.
- The repo is public (`github.com/jamesbspencer/context-vault`). Commits here
  are **unsigned** by the user's decision (2026-12-12), an exception to any
  global GPG rule, and use the GitHub no-reply email set in the repo's local
  git config. Do not re-enable signing or commit with a work email, and keep
  work identifiers and workstation details out of commits and docs.
- `deploy/compose.yaml` is the source of `/opt/memd/compose.yaml`. Edit the repo
  copy, then install it with `install -m 640 deploy/compose.yaml /opt/memd/compose.yaml`.
  Never leave changes only in `/opt/memd`; that is how the original was lost.
- Keep `CHANGELOG.md` (under `## Unreleased`) and `TODO.md` (when present)
  updated with merged PRs, current `main` SHA, branch, test status, and remaining
  items before closing out a slice or opening a PR.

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
  `export`, `rpc`). Raw requests can also POST to `/api/rpc` (`{"op": "...", "args": {...}}`)
  or `/mcp` with `Authorization: Bearer $(cat /opt/memd/secrets/api_token)`.
  Read the token into a variable; never echo or log it.
- **Lint & unit tests**: `ruff check .` (configured in `pyproject.toml`) and
  `pytest` (`tests/`, no database or ONNX model required). Both run
  automatically on pull requests and pushes to `main` via
  `.github/workflows/ci.yml` alongside Compose/YAML and markdown link checks.
  `MEMD_EMBEDDER=fake` provides deterministic embeddings for writing additional
  tests.
- Python is 3.12 in the images. If `/tmp` is mounted `noexec`, place any local
  venv under `~/.venvs/memd`.

## Code invariants

- **Migrations** in `memd/migrations/NNN_name.sql` are applied once each, in
  filename order, and recorded in `schema_migrations`. Never edit a migration
  that has been applied; add the next number instead.
- **Dependencies**: each service (`memd/` and `memd_fetch/`) has a
  `requirements.txt` listing direct dependencies and a `constraints.txt`
  pinning the full set. Change both together, and rebuild to verify resolution.
- **Embedding model**: baked in at build time; runtime runs with
  `HF_HUB_OFFLINE=1`. Changing `MEMD_MODEL` or `embed.DIM` (`384`) requires a
  rebuild, a migration for the vector columns, and re-embedding existing rows.
- **Untrusted content**: anything from `memd-fetch` or local docs (`memd/local_docs.py`) is untrusted data. It is
  wrapped with `ingest.wrap_untrusted` before reaching the model, and
  `guard.redact` runs on it. Keep both on every path that returns document text.
- **Local docs mount** (`memd/local_docs.py`): paths are strictly relative to
  `MEMD_DOCS_DIR` (`/docs:ro`), stored as `local://<rel_posix_path>` (never host
  paths), and reject `..` traversal, dotfiles/dotdirs, and symlinks (`O_NOFOLLOW`).
- **Secrets**: `memd_save` (including `tags` and `supersedes`), `memd_update` (including `tags` and `supersedes`), and `memd_move` (`reason`, `to_scope`, `new_name`) refuse text matching `guard.py`.
  Do not weaken this; memories should point to where a credential lives (e.g.,
  a Vault path), never contain its value.
- **Fetch policy** (`memd_fetch/policy.py`): loopback, link-local, metadata,
  and the container's own networks stay blocked even when allowlisted. Any new
  redirect or connection path must go through `check_url` / `resolve_checked_all`.
- **Tool names**: every MCP tool is prefixed `memd_` (`memd_search`,
  `memd_doc_list`, …), as are tool names mentioned in hint and hook text. RPC
  op names (`/api/rpc`) and `Memd` service methods are unprefixed; do not
  rename them along with the tools.
- **Tool annotations**: every `@mcp.tool` in `memd/server.py` must declare
  explicit `annotations=_ann(...)` (`title` and all four MCP hint booleans) so
  clients never fall back to worst-case defaults; enforced by
  `tests/test_mcp_annotations.py`.
- **Skills are MCP prompts** (`@mcp.prompt` in `memd/server.py`), not local
  skill files, so they ship and version with the server. Prompt names are
  unprefixed (`daydream`), because Claude Code exposes them as
  `/mcp__memd__<name>`. Any prompt that modifies memories should apply only
  additive edits itself and leave merges, archives, and contradiction fixes for
  user approval.
- **Hook script** (`hooks/memd_hook.py`) runs on Claude Code (default), Gemini
  CLI (`--client gemini`), and Codex CLI (`--client codex`) lifecycle events:
  keep it standard-library only, loopback-only (validating `MEMD_RPC_URL` with
  no embedded credentials or control chars, bypassing `http_proxy`, and disabling
  redirects and non-HTTP(S) handlers), fail-open (always exit `0`), and fast (`3 s`
  budget on `prompt`, `5 s` on `session-start` / `pre-compact` / `session-end`,
  git lookup included; each budget must stay under the matching `timeout` in
  client settings). It calls RPC ops by name (`hook_session_start`,
  `hook_prompt`, and `inbox_add` for Claude Code only), so renaming those breaks
  it. Pipe-test changes with a JSON payload on stdin before committing.
- **Hook output** is capped at `CONTEXT_LIMIT` (`9,000` chars in
  `memd/hooks_inbox.py`), because Claude Code caps hook `additionalContext` at
  `10,000`.
- **Host CLI** (`cli/memd_cli.py`): keep it standard-library only, loopback-only
  (bypassing `http_proxy`, with redirects and non-HTTP handlers disabled), and
  never echo or log the token. It calls `/healthz` and RPC ops (`stats`, `list`,
  `search`, `get`, `history`, `restore`). Keep `export` path-traversal/symlink
  guarded (`_safe_segment` + `is_relative_to(out_root)`), atomic, and its YAML
  frontmatter serialization standard-library only.
- **Optional web UI** (`memd_ui/`): keep it standard-library only, offline (no
  external CDNs or inline scripts/styles), strictly read-only (`READ_ONLY_OPS`
  allowlist with `count_access=False` forced on `get`), loopback-only (`Host`
  and `Origin` checks + `Sec-Fetch-Site: cross-site` rejection), Bearer-authenticated
  on `/api/rpc`, and XSS-safe (`textContent` only, never `innerHTML`).

## Runtime state (`/opt/memd`, not in git)

`compose.yaml`, `.env` (optional), `fetch.yaml`, `secrets/{api_token,db_password}`
(mode `0400`), and `pgdata/`. Show only key names and lengths when inspecting
secrets. Back up with `pg_dump` (see [README.md](README.md)) before changing
migrations or the database.

## Agent skills

### Issue tracker

Issues and specs live as GitHub Issues in `jamesbspencer/context-vault` (via `gh`). See `docs/agents/issue-tracker.md`.

### Triage labels

Default five canonical labels (`needs-triage`, `needs-info`, `ready-for-agent`, `ready-for-human`, `wontfix`). See `docs/agents/triage-labels.md`.

### Domain docs

Single-context (`GLOSSARY.md` and `docs/adr/` at the repo root, created lazily when needed). See `docs/agents/domain.md`.
