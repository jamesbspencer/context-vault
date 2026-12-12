# Changelog

Notable changes to `memd` (`context-vault`).

## Unreleased

- Replaced `CLAUDE.md` with `AGENTS.md` for agent-agnostic repository instructions.
- Added [docs/reference.md](docs/reference.md) covering MCP tools, RPC ops, `memd-fetch` policy, secret guard patterns, and database migrations.
- Updated [README.md](README.md) repository layout, configuration defaults, migration notes, and checkout path placeholders.

## 2026-12-12

- **Unknown project scope & hardening** (migration `006_inbox_scope_unknown.sql`):
  - `hooks/memd_hook.py` now sends `scope_unknown` when git does not respond in time and no cached identity exists; prompt recall stays in global scope and `daydream` asks before saving project facts.
  - Parked missing/unreadable transcripts in the inbox instead of dropping them.
  - Verified pgvector version before relying on `hnsw.iterative_scan`.
  - Restricted RPC database error responses to error class and SQLSTATE to avoid echoing rejected values.
  - Hardened multi-page ingest deduplication on redirects and `.cgi` path handling.
  - Restricted `memd_update` `status` parameter to `"active"` (archiving goes through `memd_forget`) and added a 60 s TTL on the in-memory project-key memo.
- **Public repository conventions**: documented unsigned commits, GitHub no-reply commit email, and removed workstation-specific paths from `README.md`.

## 2026-12-01

- Raised prompt-recall similarity thresholds in `deploy/compose.yaml` (`MEMD_HOOK_MIN_SIM_MEMORY=0.68`, `MEMD_HOOK_MIN_SIM_DOC=0.78`) to reduce marginal recalls in session context.

## 2026-11-05

- **Review & reliability fixes** (migrations `003_project_keys.sql`, `004_project_key_aliases.sql`, `005_inbox_unreadable.sql`):
  - Added project-key disambiguation and aliasing across origin-URL and path hashes, plus local identity caching in `~/.cache/memd/identity.json`.
  - Parked unreadable transcripts in the inbox with `retry_unreadable` / `dismiss_unreadable` options on `memd_review_inbox`.
  - Hardened hook timeouts, proxy bypass, concurrent edits, and fetcher edge cases.
- **Security & documentation**:
  - Dropped all Linux capabilities (`cap_drop: [ALL]`) on `memd-db`.
  - Added `hooks/memd_hook.py` (SessionStart, UserPromptSubmit, SessionEnd) and the `/mcp__memd__daydream` MCP prompt.
  - Added `README.md` and initial project instructions.
- **Repository restoration**:
  - Restored `memd/`, `memd_fetch/`, `Dockerfile`, `Dockerfile.fetch`, `deploy/compose.yaml`, and `fetch.yaml.example` from local images after the 2026-11-05 `/opt/memd` wipe.
