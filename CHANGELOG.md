# Changelog

Notable changes to `memd` (`context-vault`).

## Unreleased

## 0.2.1 — 2027-01-02

- **Web UI login fix (`memd_ui/`)** (`feature/ui-login-hidden`): the login screen now disappears after a successful login. `.auth-screen` sets `display: flex`, which overrode the `hidden` attribute and left the login form above the dashboard. Added a regression test in `tests/test_ui.py`.

## 0.2.0 — 2027-01-01

- **Whole-repo audit fixes (`memd/`, `cli/`, CI, docs)** (`feature/audit-fixes`):
  - **Security & RBAC**: `history` and `restore` no longer reveal versions from scopes the caller cannot read (a memory moved out of `user:<slug>` exposed its private drafts), nor the reason for a move into one. `ingest_local`, `ingest_repo`, and `ingest_wiki` now require an admin token, because the docs mount has no per-user permissions. **Behavior change** for member tokens; documents members ingested earlier stay where they are. Unexpected ingest errors report only the error type.
  - **Correctness**: fixed a connection-pool deadlock when several prompts arrived at once with the bootstrap token; fixed `search` with `as_of` crashing against Postgres; `[[links]]` to a memory that is created, renamed, or moved later now connect without re-saving the source, and transactions that write links run one at a time so concurrent saves, renames, and updates neither deadlock nor lose links; parallel searches no longer deadlock while counting accesses; wiki refreshes keep stored tags, count `refreshed`/`restored`/`failed` pages, and continue after an unexpected page error; malformed transcript lines are skipped, and a transcript that still fails is parked instead of blocking the inbox; `import` restores `status` (rejecting unknown values), through a new RPC `save` argument, and reports near-duplicates the server refused instead of counting them as created.
  - **Performance**: prompt embeddings go before the next ingest batch, and saves take turns with a long ingest; `as_of` search gets the similarity of unedited memories from Postgres and does the remaining scoring off the event loop (memories edited since are still embedded again on each search); `as_of` get reads only the memory and its lineage.
  - **Hooks**: session-start context lists notices and project memories before global memories, shortens long descriptions, and reserves up to a third of the room for global memories.
  - **Lean**: one shared ingest loop for local, repo, and wiki files; removed `search.boost()` and the identity mapping in `RPC_OPS`; stopped writing old document text to `document_versions`, which nothing read (existing rows are kept).
  - **Tests**: added `tests/test_repo_audit_fixes.py` (unit) and `tests/test_postgres_integration.py`, which runs in a new CI job against the shipped pgvector image.

- **Phase C — CLI Markdown import, enhanced `dream_report`, and local wiki ingestion (`cli/memd_cli.py`, `memd/dream.py`, `memd/wiki_ingest.py`, `memd/store.py`, `memd/service.py`, `memd/server.py`, docs)** (`feature/workflow-and-ingestion`):
  - Added stdlib-only `cli/memd_cli.py import` companion to `export`: dry-run by default (`--apply` to write), parses YAML frontmatter matching `render_markdown`, rejects symlink files/dirs and traversal (`O_NOFOLLOW | O_NONBLOCK`), and upserts by `(name, scope)` through server-side `save`/`update` (enforcing `guard.py`, `slugify`, RBAC, and `memory_history`).
  - Enhanced `memd_dream_report`: raised `fetch_dream_snapshot` HNSW `LATERAL` neighbor window from `LIMIT 10` to `LIMIT 25` (reducing dense-cluster blindspots), added `dream.find_suggested_links` (`suggested_links` / `suggested_link_count` for unlinked pairs with similarity `0.75–0.90`), and added `dream.find_stale_high_access` (`stale_high_access_memories` / `stale_high_access_count` for frequently accessed stale memories).
  - Added `memd/wiki_ingest.py`, `Memd.ingest_wiki`, RPC op `ingest_wiki`, and MCP tool `memd_ingest_wiki` for local Markdown/HTML wiki exports (Outline, GitHub Wiki, Obsidian, Notion, Confluence, MediaWiki) strictly inside `MEMD_DOCS_DIR`, preserving space/hierarchy/frontmatter metadata under `wiki://<space>/<page>` with `O_NOFOLLOW | O_NONBLOCK`, `guard.redact`, content-hash incremental refresh, and `ingest.wrap_untrusted`.
  - Added unit tests in `tests/test_phase_c.py` and updated `tests/test_documents.py` and `tests/test_mcp_annotations.py` (19 MCP tools).

- **Typed `[[link]]` relationships, 1–2 hop traversal, and bi-temporal `as_of` queries (`memd/migrations/013_link_relations.sql`, `memd/temporal.py`, `memd/dream.py`, `memd/store.py`, `memd/service.py`, `memd/server.py`, docs)** (`feature/graph-and-temporal`):
  - Added migration `013_link_relations.sql` adding `links.relation` (default `related`; allowed: `related`, `causes`, `fixes`, `contradicts`, `depends_on`, `supersedes`) plus `links_dst_id`, `links_src_relation`, `links_dst_relation`, and `memory_history_memory_changed_at` indexes.
  - Added `dream.parse_links(body)` supporting `[[relation:target]]` alongside untyped `[[target]]` (specific relation wins over `related`, deterministic tie-breaking).
  - Updated `get_memory` to return `link_edges` alongside unchanged `links_to`/`linked_from`, and added read-only `memd_neighbors` MCP tool + `neighbors` RPC op (bounded set-based 1–2 hop Postgres queries, depth `1..2`, direction `out|in|both`, optional `relations` filter, orphan-free edge assembly on `limit` truncation, strict scope RBAC).
  - Added `memd/temporal.py` and bi-temporal `as_of` support on `memd_get` / `get` and `memd_search` / `search`, reconstructing point-in-time memory states from `memory_history`, `expires_at`, and `supersedes` without mutating `access_count` or adding new schema migrations (handles updates, archives, renames/moves, expiry, and `explain=true`).
  - Added unit tests in `tests/test_graph_and_temporal.py` and updated `tests/test_documents.py` and `tests/test_mcp_annotations.py` (18 MCP tools).

- **Repository & git-history ingestion (`memd/repo_ingest.py`, `memd/service.py`, `memd/server.py`, docs)** (`feature/repo-ingestion`):
  - Added `memd_ingest_repo` MCP tool and `ingest_repo` RPC op operating strictly inside `MEMD_DOCS_DIR` (`/docs:ro`) with `local_docs` containment and `O_NOFOLLOW | O_NONBLOCK` reads.
  - Prioritizes high-signal docs (`README`, `AGENTS`, `GLOSSARY`, ADRs, `docs/*`), excludes dotfiles/dotdirs, symlinks, binaries, lockfiles, secret-like filenames, and `.gitignore` entries (`git ls-files` with root `.gitignore` fallback), and optionally includes common source/config extensions (`include_code=true`).
  - Extracts privacy-safe git history summaries (`repo://<repo>/git-history`, no author emails, safe argv with `core.fsmonitor=false` / `core.hooksPath=/dev/null` / `--no-textconv` / `--no-ext-diff`) and degrades gracefully via `history_warning` when `git` is unavailable or the directory is not a git repo.
  - Content flows through `Memd._index_document` (`guard.redact`, content-hash incremental refresh, `ingest.wrap_untrusted`).
  - Added unit tests in `tests/test_repo_ingest.py` and updated `tests/test_documents.py` and `tests/test_mcp_annotations.py` (17 MCP tools).

- **Retrieval quality: `explain=true` score breakdown and optional offline ONNX reranker (`memd/`, `Dockerfile`, docs)** (`feature/retrieval-quality`):
  - Added `explain: bool = False` to `memd_search`, `Memd.search`, and RPC `search`, backed by shared `search.boost_detail(...)` and `search.build_explain(...)` (`source`, `vec_rank`, `fts_rank`, `rrf`, `similarity`, `sim_term`, `boost_factor`, `boosts`, `fused_score`, plus `pre_rerank_rank`/`rerank_score` when reranked).
  - Added optional `memd/rerank.py` (`MEMD_RERANKER` default off, `MEMD_RERANKER_MODEL`, `MEMD_RERANKER_TOP_K` validated `1..100`) with `OnnxReranker` (batched, lock-bounded, telemetry disabled, clear offline error), `FakeReranker`, query/passage truncation, non-finite score rejection, and optional `Dockerfile` `ARG MEMD_RERANKER_MODEL`.
  - Deferred `record_access` until after reranking + top-`k` slicing, disabled reranking during `hook_prompt` to preserve the 3 s budget and avoid holding DB connections during inference, and extracted `PostgresStore._score_hit(...)`.
  - Added unit tests in `tests/test_retrieval_quality.py` and updated `README.md` and `docs/reference.md`.

- **Multi-skill audit fixes (`memd/`, `memd_fetch/`, `cli/`, docs)** (`feature/audit-fixes`):
  - **Security & RBAC**: filtered `move_memory` `affected_backlinks` through `scope_allow_sql` (preventing `user:<other>` name leaks) and resolved each referrer's `link_scopes` (preserving `team:<slug>` links); narrowed `get_restore_snapshot` `supersedes_ref` lookup to the memory's `link_scopes`; enforced per-user transcript subdirectory containment in `inbox_add` when `user_id` and `MEMD_HOST_TRANSCRIPTS_DIR` are set; added `allow_register=not read_only` to `resolve_key` so read-only tokens cannot mutate `project_keys`; added RFC 6052/8215 NAT64 prefixes (`64:ff9b::/96`, `64:ff9b:1::/48`) to `memd_fetch/policy.py` `_ALWAYS_BLOCKED`.
  - **Correctness & Scale**: added migration `012_inbox_user_pk.sql` keying `inbox` uniqueness on `(session_id, COALESCE(user_id, nil UUID))`; resolved `team_projects` for `BOOTSTRAP_ADMIN` in `Memd._effective_link_scopes` and `dream_report`; passed `link_scopes_fn` to `dream.find_broken_links`; intersected `scope_filter` and `scope_allow_sql` in `PostgresStore` read queries; converted `lookup_token` to read-first with conditional `last_used_at` updates (60s throttle); batched `_relink` lookups/inserts; cached `_OP_PARAMS` in `memd/server.py`; reused one `httpx.AsyncClient` across `ingest_url` crawls; bounded `inbox.excerpt` memory usage with a tail `deque`; avoided double HTML decode in `memd_fetch/app.py`; extracted shared `Memd._index_document` post-read ingest pipeline.
  - **CLI & Docs**: added `user:<slug>` (`users/<slug>/`) and `team:<slug>` (`teams/<slug>/`) export support in `cli/memd_cli.py`; synchronized `INSTRUCTIONS`, docstrings, `--scope` help text, `docs/reference.md`, `README.md` (including `/docs:ro` shared-mount note), `AGENTS.md`, and `Dockerfile` label.
  - **Tests**: added `tests/test_db.py` and targeted regression tests for all fixes.

- **Docs, glossary, ADR, and reverse-proxy setup guide (`GLOSSARY.md`, `docs/adr/0005-single-instance-rbac-and-access-policy.md`, `docs/reference.md`, `docs/clients.md`, `README.md`)** (#56, part of #49):
  - Added **User** and **Team** definitions to `GLOSSARY.md` alongside **Scope**, **Scope Visibility**, and **Principal**.
  - Added `docs/adr/0005-single-instance-rbac-and-access-policy.md` documenting single-instance RBAC, strict `user:<slug>` privacy, normalized `project_owners`, and pure zero-I/O `AccessPolicy`.
  - Synchronized `docs/reference.md`, `docs/clients.md`, and `README.md` with migrations `010_multi_user.sql`–`011_session_injections_user_pk.sql`, RBAC enforcement across all 35 RPC ops, `0.1.3` `/healthz` examples, `memd-ui` single-token deploy-time scoping, and the reverse-proxy TLS + `MEMD_EXTRA_ALLOWED_HOSTS` setup guide.

- **Authorized scope enforcement for documents, inbox, hooks, stats, backfill, and dream report (`memd/service.py`, `memd/store.py`, `memd/documents.py`, `memd/hooks_inbox.py`, `tests/fake_store.py`)** (#54, part of #49):
  - Enforced `self.policy` across `ingest_url`, `ingest_local`, `doc_search`, `doc_get` (hides unauthorized UUIDs without leaking scope names), `doc_list`, `doc_forget` (adds `AND scope = %s` on parent/subpage archive + `updated_by`), `stats`, `backfill_memory_chunks` (counts writable rows only), and `dream_report` (strict `user:<other>` exclusion even for admins; `read_only` checks on all mutating ops including `inbox_review`).
  - Added migration `011_session_injections_user_pk.sql` adding `user_id` (coalesced `NULL` → nil UUID) to `session_injections` uniqueness so concurrent users sharing a `session_id` stay isolated.
  - Threaded `updated_by` into `documents.store_document` (sets `created_by`/`updated_by` on insert and `updated_by` on refresh), `documents.mark_unchanged`, and `forget_document`.
  - Isolated **Transcript Inbox** (`inbox_add` guards `ON CONFLICT (session_id)` against cross-user takeover, `inbox_review`, `inbox_done`, `inbox_counts`) and **Session Injections** (TTL delete, compact/clear delete, select, and insert) by `user_id` (`NULL` owned by bootstrap `admin`).
  - Scoped `hook_session_start` (gates `key_note` and save-scope hint behind `scope_allowed`), `hook_prompt`, and `dream_report` strictly to caller's authorized scopes; skipped `session_injections` mutations when `read_only=True`.
  - Added tests in `tests/test_docs_inbox_hooks_rbac.py`.

- **Admin RPC ops and CLI management commands (`memd/service.py`, `memd/server.py`, `cli/memd_cli.py`)** (#55, part of #49):
  - Wired 11 RBAC-checked RPC ops into `Memd` and `RPC_OPS`: `user_create`, `user_list`, `user_deactivate`, `team_create`, `team_list`, `team_add_member`, `team_remove_member`, `token_issue`, `token_list`, `token_revoke`, and `project_assign`.
  - Non-admin users can list and revoke their own tokens; team `owner`s can manage their own team's membership; `read_only` tokens cannot mutate any resource; `memd_ui` `READ_ONLY_OPS` remains unchanged.
  - Added stdlib-only, loopback-only CLI subcommands in `cli/memd_cli.py`: `whoami`, `user`, `team`, `token`, and `project` (raw tokens shown only once on `token issue`).
  - Added unit tests in `tests/test_server.py` and `tests/test_cli.py`.

- **Authorized scope enforcement for memories and attribution (`memd/service.py`, `memd/store.py`, `memd/search.py`, `memd/validation.py`, `tests/fake_store.py`)** (#53, part of #49):
  - Added `search.scope_allow_sql` enforcing finite `allowed_scopes` for `member` principals and strict `user:<other>` exclusion for `admin` / `BOOTSTRAP_ADMIN`.
  - Enforced `self.policy` across `save`, `get`, `update`, `forget`, `move`, `list`, `history`, `restore`, and `search` (omitted-`scope` reads intersect with `visible_scopes(None)`; explicit unauthorized scopes fail closed; `move` enforces `require_move`).
  - Resolved `[[name]]` **Memory Links**, **Supersession**, and `save` dedup strictly within `policy.link_scopes(source_scope)`, and filtered `get` backlinks/supersession (`links_to`, `linked_from`, `supersedes`, `superseded_by`) and `restore` supersession refs against caller visibility.
  - Added `created_by` / `updated_by` columns to `MEMORY_COLS` / `MEMORY_COLS_M`, recorded `changed_by` inside `memory_history.snapshot`, and surfaced non-null `created_by` / `updated_by` in `memory_out` while preserving `source`.
  - Preserved `scope_param="from_scope"` on `Memd.move` ambiguity errors; added end-to-end tests in `tests/test_memory_rbac.py`.

- **`Authenticator`, `Memd.with_principal`, and `whoami` RPC (`memd/auth.py`, `memd/service.py`, `memd/server.py`)** (#52, part of #49):
  - Added `Authenticator` (`memd/auth.py`) invoked at `BearerAuth`: constant-time match against `MEMD_API_TOKEN` → `BOOTSTRAP_ADMIN`, otherwise SHA-256 lookup via `MemdStore.lookup_token` rejecting revoked/expired/inactive-user tokens (returning `503` on transient `psycopg.Error` and `401` on invalid token records with `_AUTH_HEADERS`).
  - Stored the resolved `Principal` on a shallow copy of ASGI `scope["memd_principal"]` (no hidden `ContextVar`) and propagated it fail-closed to `/api/rpc`, every `@mcp.tool` (`_ctx=ctx`), and the `daydream` prompt via `Memd.with_principal(principal)`.
  - Added `Memd.whoami()` and `"whoami"` in `RPC_OPS` returning the caller's non-secret `Principal` summary.
  - Added tests in `tests/test_server.py` and updated `docs/reference.md` and `tests/test_move.py`.

- **Store seam extensions for users, teams, tokens, and project ownership (`memd/store.py`, `memd/policy.py`, `memd/validation.py`, `tests/fake_store.py`)** (#51, part of #49):
  - Extended `MemdStore`, `PostgresStore`, and `FakeMemoryStore` (no separate `AuthStore` seam) with `create_user`, `list_users`, `get_user`, `deactivate_user` (atomically revokes active tokens), `create_team`, `list_teams`, `add_team_member`, `remove_team_member`, `issue_token` (SHA-256 hash + 12-char prefix only, raw token returned once, `FOR SHARE` user check), `lookup_token` (fails fast on non-`memd_` tokens/surrogates, bumps `last_used_at`, loads preloaded grants), `list_tokens`, `revoke_token`, and `assign_project_owner` against `project_owners`.
  - Added shared pure token & validation helpers in `memd/policy.py` (`generate_token`, `hash_token`, `check_entity_slug`, `check_role`, `check_display_text`, `check_expires_at`, `is_uuid`), optional `label` on `validation.check_uuid`, and `::text` UUID casts in new `PostgresStore` queries for `str` parity with `FakeMemoryStore` and `Principal`.
  - Added SQL/parameter and round-trip parity unit tests in `tests/test_store.py`.

- **Multi-user schema, scope validation, and pure `AccessPolicy` (`memd/migrations/010_multi_user.sql`, `memd/validation.py`, `memd/policy.py`)** (#50, part of #49):
  - Added additive migration `010_multi_user.sql` creating `users`, `teams`, `team_members`, `api_tokens` (with `token_hash` hex CHECK and `token_prefix` length cap), and normalized `project_owners` (keyed by canonical project `key` to prevent split-brain ownership across `project_keys` aliases), expanding `scope` CHECK constraints on `memories` and `documents` for `user:<slug>` and `team:<slug>`, and adding nullable `created_by`/`updated_by` and `inbox`/`session_injections` `user_id` columns (`ON DELETE RESTRICT` on `inbox`/`session_injections`).
  - Updated `memd/validation.py` `_SCOPE` to accept `user:<slug>` and `team:<slug>` with `\A...\Z` + `fullmatch` and `isinstance(scope, str)` guards (rejecting trailing newlines and non-strings).
  - Added pure (zero I/O) `Principal`, `BOOTSTRAP_ADMIN`, `parse_scope`, and `AccessPolicy` in `memd/policy.py` enforcing strict `user:<other>` privacy even for admins, fail-closed unassigned `project:<key>`, `read_only` tokens, `viewer` team role, and membership-checked `link_scopes`.
  - Updated `GLOSSARY.md`, `docs/reference.md`, and `README.md`; added unit tests in `tests/test_access_policy.py` and expanded `tests/test_validation.py`. (API/service/store wiring follows in subsequent #49 slices.)

- **Repo audit fixes (`memd/service.py`, `memd/documents.py`, `memd/store.py`, `memd/dream.py`, `memd_fetch/fetcher.py`, `memd_ui/app.py`, `docs/reference.md`)**:
  - Normalized `tag` filters in `Memd.doc_list` to match stored lowercase kebab-case document tags, and updated `docs/reference.md` to drop the stale "stored verbatim" claim.
  - Updated `title=%s` in `documents.mark_unchanged` so unchanged-body refreshes keep DB titles in sync with returned titles.
  - Guarded `Content-Length` integer parsing against Python's 4,300-digit `int()` limit in `memd_ui/app.py` (`400`) and `memd_fetch/fetcher.py` (immediate `too_large` rejection after stripping leading zeros).
  - Added composite `MemdStore(MemoryStore, HooksInboxStore, DocumentStore, Protocol)` typing on `Memd`, reused `validation.slugify` inside `dream.link_slug`, dropped the discarded `_tag_filter` call in `Memd.list`, and pre-filtered/normalized `ingest_url` `level_links` via `_candidate_url` (only when `level < depth`).
  - Added unit tests for `doc_list` tag normalization, oversized `Content-Length` headers in `memd_ui`/`memd_fetch`, and updated `mark_unchanged` assertions.

- **Complexity refactors (`cli/memd_cli.py`, `memd/store.py`, `integrations/openwebui/memd_filter.py`, `memd_fetch/fetcher.py`)**:
  - Split `cmd_export` into `_resolve_export_root`, `_collect_export_items`, `_stage_export_files`, and `_write_staged_export`.
  - Split `PostgresStore.hybrid_search` into `_memory_filter_sql`, `_search_memories`, and `_search_docs`.
  - Split `Filter.inlet` into pure `_plan_inlet_ops` and `_dispatch_rpc_ops` while keeping `validate_rpc_url`/`_resolve_token` ordering explicit and `prompt_scope_unknown = project_key is None` intact.
  - Flattened `fetch` by extracting `_fetch_hop` while keeping per-hop `check_url`, `PolicyError` unwrapping, and conditional-header clearing on redirects intact.
  - Added unit tests for `PostgresStore.hybrid_search`, `memd_fetch.fetcher.fetch` error/redirect-guard branches, and `cli.main(["export", ...])` edge cases.

- **Storage seam slices 4 & 5, HTTP hardening, and unit test expansion (`memd/store.py`, `memd/service.py`, `memd/documents.py`, `memd/server.py`, `memd_ui/app.py`, `memd_fetch/policy.py`, `hooks/memd_hook.py`, `integrations/openwebui/memd_filter.py`)**:
  - Split `HooksInboxStore` and `DocumentStore` protocols alongside `MemoryStore` in `memd/store.py` and routed `hooks_inbox` and `documents` DB access through `PostgresStore` (leaving zero `self.pool.connection()` calls in `memd/service.py`).
  - Unified document-ingestion helpers in `memd/documents.py` (`lookup_by_final_url`, `mark_unchanged` with atomic `FOR UPDATE` pre-update status check, `build_exists_response`, and `handle_unique_violation` without `is_local`), fixing archived-document refresh drift so both web and local unchanged refreshes return `"restored"` and apply provided `tags`/`note`.
  - Rejected duplicate `Authorization` headers in `BearerAuth` (`400`) with hardening headers (`nosniff`, `no-store`, `no-referrer`) on auth errors; dropped redundant `limit` clamping in `memd_review_inbox`.
  - Reused a module-level HTTP(S)-only, no-proxy, no-redirect `_OPENER` in `memd_ui/app.py`.
  - Deleted unused `resolve_checked` wrapper in `memd_fetch/policy.py` and updated stale `Memd.hook_prompt` comments.
  - Added unit tests in `tests/test_server.py`, `tests/test_store.py`, `tests/test_hooks_inbox.py`, `tests/test_fetch_app.py`, and `tests/test_loopback_contract.py`.

- **Hybrid search storage seam — slice 3 (`memd/store.py`, `memd/service.py`, `tests/fake_store.py`, `tests/test_move.py`, `tests/test_temporal.py`)** (#43):
  - Moved `_candidates`, `MEMORY_COLS_M`, and hybrid vector/FTS/RRF/access-count SQL into `PostgresStore.hybrid_search` (preserving optional `conn` reuse for `hooks_inbox.hook_prompt`).
  - Reduced `Memd._search` to validation, embedding, and delegation to `self.store.hybrid_search`; added lightweight `FakeMemoryStore.hybrid_search` with tag normalization and `count_access` support.
  - Pointed `test_not_expired_sql_rejects_unexpected_alias` directly at `memd.validation.not_expired_sql`.

- **Stats, chunk backfill, and `dream_report` storage seam — slice 2 (`memd/store.py`, `memd/service.py`, `tests/fake_store.py`, `tests/test_move.py`, `tests/test_temporal.py`)** (#42):
  - Added `get_stats`, `list_active_for_backfill`, `apply_memory_chunks` (`FOR NO KEY UPDATE` + `updated_at` drift check), and `fetch_dream_snapshot` (`REPEATABLE READ READ ONLY` + `10s` `statement_timeout`) to `MemoryStore`/`PostgresStore`.
  - Delegated `stats`, `backfill_memory_chunks`, and `dream_report` to `self.store`, deleted duplicate `Memd._replace_memory_chunks`, and added `FakeMemoryStore` coverage.

- **Memory storage seam — slice 1 (`memd/store.py`, `memd/service.py`, `tests/fake_store.py`, `tests/test_move.py`)** (#40):
  - Extracted the `MemoryStore` protocol and `PostgresStore` adapter covering memory CRUD, `move`, links, and history (owning transactions, `FOR NO KEY UPDATE`, `UniqueViolation` mapping, snapshots, supersedes resolution, and wikilink resolution via `dream.link_slug`).
  - Added optional `store` injection on `Memd.__init__` (defaulting to `PostgresStore(pool)`) and an in-memory `FakeMemoryStore` test adapter.
  - Migrated `tests/test_move.py` to `FakeMemoryStore` (retaining a focused `PostgresStore` lock/race test) and removed unused imports from `memd/service.py`.

- **Audit must-fix hardening (`memd/guard.py`, `memd/server.py`, `memd/store.py`, `cli/memd_cli.py`, `memd_ui/config.py`, `tests/conftest.py`, `tests/test_guard.py`, `docs/reference.md`)** (#41):
  - Hardened `password-assignment` in `memd/guard.py` to detect underscore/hyphen-prefixed env keys (`DB_PASSWORD=`, `POSTGRES_PASSWORD=`, `MEMD_API_TOKEN=`) and `api_token`/`auth_token` using a non-consuming `\b` boundary that preserves surrounding delimiters during `redact()` and keeps URL/code delimiters matching.
  - Scrubbed `/api/rpc` database rejection logs in `memd/server.py` to emit only exception class and `SQLSTATE` (no raw `DETAIL`).
  - Moved `psycopg` to module-top in `memd/store.py`, caught `UniqueViolation` in `PostgresStore.save_memory` as `MemdError`, and locked `PostgresStore.forget_memory` with `FOR NO KEY UPDATE`.
  - Added ASCII control-char and port-range (`1..65535`) validation to `cli/memd_cli.py` and `memd_ui/config.py`.
  - Added `memd.store` to `_CACHED_MEMD` in `tests/conftest.py` and synced `docs/reference.md`.

## 0.1.3 — 2026-12-29

- **Release `0.1.3`**:
  - Bumped `__version__` in `memd`, `memd_fetch`, and `memd_ui` (and Open WebUI filter header `version`) to `0.1.3`.
  - Includes PR #33 (`#27`), PR #34 (`#28`, `#30`, `#31`), PR #35 (`#29`), and PR #36 (`#32`).

- **Version & path comment alignment (`memd/`, `memd_fetch/`, `memd_ui/`, `integrations/openwebui/memd_filter.py`, `fetch.yaml.example`)**:
  - Bumped `__version__` in `memd`, `memd_fetch`, and `memd_ui` (and filter header `version`) from `0.1.0` to `0.1.2` to match the `v0.1.2` release tag (#32).
  - Clarified `/opt/memd/...` path references in `fetch.yaml.example` and `integrations/openwebui/memd_filter.py` to note they depend on the deployment's Compose directory (#32).

- **`memd-fetch` custom CA bundle documentation (`docs/reference.md`, `fetch.yaml.example`)**:
  - Documented the combined PEM `SSL_CERT_FILE` mount workaround for trusting local/private-CA or self-signed certificates on allowlisted internal HTTPS hosts without disabling public CA verification (#29).

- **`memd-fetch` hardening (`memd_fetch/policy.py`, `memd_fetch/fetcher.py`, `tests/test_policy.py`, `tests/test_fetcher.py`)**:
  - Added `resolve_checked_all()` and multi-IP fallback in `GuardedBackend.connect_tcp()` (including `httpcore.ConnectTimeout`) with a shared per-hop connect deadline split across remaining validated IPs so unreachable dual-stack IPv6 `AAAA` records fall back cleanly to IPv4 without multiplying `connect_timeout` (#28).
  - Hardened `_parse_host_entry()` with strict ASCII port validation (`1..65535`), trailing-dot stripping on hostnames, strict IPv6 canonicalization (`IPv6Address.compressed`, rejecting trailing dots/whitespace/unclosed brackets), matching IPv6 canonicalization and empty-userinfo rejection in `check_url()`, and `dns_error` handling for malformed resolved IPs in `check_ip()` (#30).
  - Stripped URL `#fragment` via `urldefrag()` on initial requests and redirect targets, and cleared `If-None-Match` / `If-Modified-Since` whenever a redirect resolves to a different URL (#31).
  - Added unit tests in `tests/test_fetcher.py` and expanded `tests/test_policy.py`.

- **Open WebUI integration (`integrations/openwebui/memd_filter.py`, `memd/config.py`, `memd/server.py`, `deploy/compose.yaml`, `docs/clients.md`, `tests/test_openwebui_filter.py`)**:
  - Added opt-in `MEMD_EXTRA_ALLOWED_HOSTS` (validated comma-separated `Host` patterns, bare wildcards/schemes/paths/control chars rejected) to `memd/config.py` and `memd/server.py` so trusted internal Docker clients (e.g., `memd-internal:*`) can reach `/mcp` while keeping DNS-rebinding protection and loopback `allowed_origins` enabled.
  - Added strictly read/recall Open WebUI Filter Function (`integrations/openwebui/memd_filter.py`) injecting `<memd-context>` (`session_start_every_turn=True` by default) and `<memd-recall>` (`dedup_per_session=False` by default so ephemeral Open WebUI injections are not dropped on turn 2+) via `/api/rpc` (defaulting to shared internal Docker network `http://memd-internal:7811/api/rpc`, also supporting host-mode `http://127.0.0.1:7811/api/rpc`).
  - Added validated scope override precedence: chat tags (`memd:scope:<scope>` / `memd:<project-key>`) → `model_scopes` Valve (JSON or `model=scope` pairs) → model metadata tags → `default_scope`.
  - Documented both networking options, MCP Streamable HTTP setup, Filter Function Valves, and troubleshooting in `docs/clients.md`, and added unit tests in `tests/test_openwebui_filter.py`.

- **Tier 1 hardening (`hooks/memd_hook.py`, `memd/server.py`, `memd/db.py`, `memd/inbox.py`, `memd_fetch/`)**:
  - Hook transport (`hooks/memd_hook.py`): added `validate_rpc_url()` (loopback-only `http(s)`, no embedded credentials/control chars, port range check) and HTTP(S)-only opener disabling proxies and redirects (`_NoRedirectHandler`).
  - `memd-fetch` (`memd_fetch/app.py`, `memd_fetch/policy.py`, `memd_fetch/extract.py`): added `16 KiB` request body limit (`413`), duplicate/invalid `Content-Length` checks, `2048`-char URL limit, `_safe_log_url()` redaction (userinfo/query/fragment/control chars), strict finite/positive/non-bool `limits` validation (`bad_policy`), `MAX_PDF_PAGES = 200` + incremental byte accounting, and broadened `pypdf` error handling (`bad_pdf`).
  - Core server & DB (`memd/server.py`, `memd/db.py`): added `2 MiB` RPC body limit (`413`), duplicate/invalid `Content-Length` rejection, security headers (`nosniff`, `no-referrer`, `no-store` on `/api/rpc`), connection-level `statement_timeout = '30s'`, and `504` handling for `QueryCanceled`.
  - Transcript inbox (`memd/inbox.py`): opened transcripts with `O_NOFOLLOW | O_NONBLOCK`, enforced regular-file check (`S_ISREG`) and `50 MiB` (`MAX_TRANSCRIPT_BYTES`) cap both pre-read and incrementally during line iteration.

- **Optional local read/audit web UI (`memd_ui/`, `Dockerfile.ui`, `deploy/compose.yaml`, `tests/test_ui.py`)**:
  - Added opt-in `memd-ui` service under Compose `profiles: ["ui"]`, bound to `127.0.0.1:7812:8080` on an isolated internal `ui-net` network reaching `memd-internal:7811` only.
  - Implemented stdlib-only HTTP server and read-only RPC proxy (`READ_ONLY_OPS` allowlist; forces `count_access=False` on `get`), with loopback `Host` (`421`), `Origin` / `Sec-Fetch-Site` CSRF (`403`), and constant-time Bearer auth (`401`) checks, plus strict CSP and `nosniff`/`no-referrer`/`no-store` headers.
  - Built zero-dependency offline frontend (`sessionStorage` token prompt, light/dark support, `textContent`-only DOM rendering) with Overview, Memories (+ clickable links/lineage & History), Hybrid Search, Audit (`dream_report`), and Documents views.
  - Added unit tests in `tests/test_ui.py`.

- **Local read-only document ingestion (`memd/local_docs.py`, `memd/config.py`, `memd/service.py`, `memd/server.py`, `tests/test_local_docs.py`)**:
  - Added `memd_ingest_local` MCP tool and `ingest_local` RPC op to ingest UTF-8 text/markup files (`.md`, `.markdown`, `.txt`, `.rst`, `.adoc`) from a read-only mount (`MEMD_DOCS_DIR`, default `/docs`), storing canonical `local://<rel_posix_path>` URIs in the existing `documents`/`chunks` tables with no schema migration.
  - Enforced mount-root containment in `memd/local_docs.py`: rejects absolute paths, `..` traversal, backslashes, NUL bytes, hidden dotfiles/dotdirs, symlinks (`O_NOFOLLOW`), binary/non-UTF-8 files, and oversized files; directory walks skip symlinks and dotfiles and isolate per-file failures.
  - Routed all local content through `chunker.clean`, `guard.redact` (text and title), and `ingest.wrap_untrusted`; added optional commented `/docs:ro` mount template in `deploy/compose.yaml` and `MEMD_LOCAL_MAX_FILES` (default `100`, max `500`).
  - Added unit tests in `tests/test_local_docs.py` and updated `tests/test_mcp_annotations.py` (16 tools).

- **Gemini CLI & Codex CLI hook adapters (`hooks/memd_hook.py`, `docs/clients.md`, `tests/test_hook.py`)**:
  - Added optional `--client {claude,gemini,codex}` flag (default `claude`) to `hooks/memd_hook.py`, keeping Claude Code invocations backwards-compatible and rejecting duplicate `--client` flags.
  - Mapped `prompt` to `BeforeAgent` for Gemini CLI and `UserPromptSubmit` for Codex CLI (both using `SessionStart` for `session-start`), reusing `/api/rpc` (`hook_session_start`, `hook_prompt`) with no server or migration changes.
  - Skipped `inbox_add` on `pre-compact` and `session-end` for non-Claude clients (since `memd/inbox.py` only parses Claude Code JSONL transcripts under `MEMD_HOST_TRANSCRIPTS_DIR`).
  - Guarded invalid-CLI usage `stderr` writes against `OSError` to preserve fail-open exit `0`.
  - Documented Gemini CLI (`~/.gemini/settings.json`, ms timeouts) and Codex CLI (`~/.codex/hooks.json`, s timeouts) hook configs in `docs/clients.md`, and expanded `tests/test_hook.py`.

- **Temporal validity (`memd/migrations/009_memory_expires_at.sql`, `memd/dream.py`, `memd/service.py`, `memd/server.py`, `cli/memd_cli.py`)**:
  - Added nullable `expires_at timestamptz` and partial index `memories_expires_at` (`WHERE expires_at IS NOT NULL`) via migration `009_memory_expires_at.sql`, and exposed the existing `supersedes` column (`001_init.sql`) cleanly by memory reference (`"name"` or `"scope/name"`).
  - Added strict timezone-aware ISO-8601 parsing for `expires_at`, `since`, and `until` (`Z` or explicit offset; naive timestamps rejected), rejecting `since > until` and self-superseding updates.
  - Added optional `expires_at` and `supersedes` to `memd_save`/`memd_update` (`""` clears on update; past `expires_at` returns a non-blocking `warning`), omitted `expires_at` from serialized output when unset, captured both fields in `memory_history` snapshots for `restore`, and returned `supersedes`/`superseded_by` on `memd_get`.
  - Filtered expired active memories (`expires_at IS NULL OR expires_at > now()`) by default in `search`, `list`, `hook_session_start`, `hook_prompt`, and save-time duplicate checks; added `since`, `until`, and `include_expired` to `memd_search`/`memd_list` and CLI `search`/`list`.
  - Extended `memd_dream_report` with `expiring_soon_days` (default `14`), `expired_memories`/`expired_memory_count`, and `expiring_memories`/`expiring_memory_count`, and updated `daydream` Phase 2 guidance.
  - Updated `cli/memd_cli.py` `get` output and `export` YAML frontmatter for `expires_at`, `supersedes`, and `superseded_by`, and added `tests/test_temporal.py`.

- **Parent/child chunking for oversized memories (`memd/migrations/008_memory_chunks.sql`, `memd/search.py`, `memd/service.py`, `memd/server.py`, `memd/dream.py`)**:
  - Added `memory_chunks` table (mirroring document `chunks`: `vector(384)`, HNSW cosine index, generated `tsvector` with GIN index, `ON DELETE CASCADE`) via migration `008_memory_chunks.sql`.
  - Oversized memories (`> 480` estimated tokens) are now automatically split with `chunker.chunk_markdown()` on `save`/`update`, embedding each chunk with parent `description` + `heading_path` context and setting `memories.embedding` to the first chunk's vector. Short memories stay single-vector with zero child rows.
  - Updated `_search()` to query `memory_chunks` alongside `memories` (applying scope, `type`, and `tags` filters), deduplicate hits per parent memory by highest score, and surface the winning chunk text in `excerpt` and `hook_prompt` recall.
  - Added `backfill_memory_chunks` RPC op to chunk pre-existing oversized active memories (migrations are SQL-only and cannot invoke `fastembed`).
  - Added unit tests in `tests/test_memory_chunks.py`.

- **Oversized-memory detection (`memd/dream.py`, `memd/service.py`, `memd/server.py`)**:
  - Added pure helpers `memory_token_count`, `oversized_warning`, and `find_oversized_memories` in `memd/dream.py` reusing `chunker.estimate_tokens()` against a `480`-token threshold (`bge-small-en-v1.5`'s `512`-token window with headroom).
  - Updated `memd_dream_report` to return `oversized_token_limit`, `oversized_memories` (sorted largest-first, capped by `max_pairs`), and `oversized_memory_count`, and added oversized-memory review guidance to the `daydream` Phase 2 prompt.
  - Added a non-blocking `warning` field to `memd_save` and `memd_update` responses when a memory exceeds `480` estimated tokens.
  - Added unit tests in `tests/test_dream_report.py`.

- **Memory `tags` & `AND`/`OR` filtering (`memd/migrations/007_memory_tags.sql`, `memd/service.py`, `memd/server.py`, `cli/memd_cli.py`)**:
  - Added `tags text[] NOT NULL DEFAULT '{}'` and a GIN index (`memories_tags_gin`) to `memories` via migration `007_memory_tags.sql`.
  - Normalized memory tags to unique lowercase kebab-case slugs (max 32 tags, max 64 chars) and checked raw tag values against `memd/guard.py` in `save` and `update`.
  - Exposed `tags` on `memd_save`, `memd_update` (`None` preserves, `[]` clears), `memd_list`, and `memd_search` (plus `tag_mode: "any" | "all"` for OR/AND filtering), captured `tags` in `memory_history` snapshots, and preserved existing tags when restoring pre-007 snapshots.
  - Added repeatable `--tag` and `--tag-mode {any,all}` flags to `cli/memd_cli.py list` and `search`, displayed tags in `get`, and exported sorted `tags:` YAML frontmatter in `export`.
  - Added unit tests in `tests/test_tags.py`.

- **Loopback default & offline hybrid-search eval (`memd/config.py`, `deploy/compose.yaml`, `tests/test_search_eval.py`)**:
  - Changed the `MEMD_LISTEN_HOST` code default from `0.0.0.0` to `127.0.0.1` to prevent accidental LAN exposure when running `memd.server` outside Docker, and set `MEMD_LISTEN_HOST: "0.0.0.0"` explicitly in `deploy/compose.yaml` (where host exposure remains `127.0.0.1:7811`).
  - Added an offline golden query evaluation test suite (`tests/test_search_eval.py`) verifying hybrid RRF ranking, `boost`, `SIM_WEIGHT`, scope isolation, and the loopback bind default without requiring PostgreSQL or an ONNX model.

- **Manual GHCR container publish workflow (`.github/workflows/publish.yml`)**:
  - Added a `workflow_dispatch` GitHub Actions workflow to build and publish `ghcr.io/<owner>/memd`, `ghcr.io/<owner>/memd-fetch`, and `ghcr.io/<owner>/memd-ui` (`linux/amd64`) using `GITHUB_TOKEN`, pinned Docker actions, `main`-scoped GHA layer caching, validated optional `tag` (rejecting `tag=latest` in favor of `main`-only `publish_latest`), explicit per-image OCI `title`/`description` labels, and an optional `create_release` input that creates a matching GitHub Release on `main` after publishing when `tag` is set (pre-flight validating tag/release uniqueness, syncing `--latest` with `publish_latest`, and attaching GHCR pull notes alongside `--generate-notes`).
  - Parameterized optional `MEMD_IMAGE_PREFIX` in `deploy/compose.yaml` (empty by default for local builds) so `/opt/memd/.env` can switch between local and GHCR images without editing `compose.yaml`.

## 2026-12-13

- **Atomic `memd_move` & rename (`memd/service.py`, `memd/server.py`)**:
  - Added `memd_move` MCP tool and `move` RPC op (`Memd.move()`) to re-scope (`to_scope`) and/or rename (`new_name`) a memory in place inside a single transaction, preserving its `id`, `memory_history` snapshots, and in-scope `links`-table backlink edges while re-resolving outgoing links, pruning/re-linking cross-scope referrers that lose visibility, and reporting `affected_backlinks`.
  - Switched `_find(..., lock=True)` from `FOR UPDATE` to `FOR NO KEY UPDATE` to avoid `FOR KEY SHARE` FK deadlocks during `_relink()`, and skipped degenerate empty wikilinks in `_relink()`.
  - Added unit tests in `tests/test_move.py` and updated `tests/test_mcp_annotations.py` (15 tools).

- **Server-side `memd_dream_report` tool (`memd/dream.py`, `memd/service.py`, `memd/server.py`)**:
  - Added read-only `memd_dream_report` MCP tool and `dream_report` RPC op scanning active memories for `pgvector` near-duplicate pairs, broken `[[wikilinks]]`, and stale memories in one call.
  - Updated `daydream` Phase 2 prompt to start with `memd_dream_report` before theme-by-theme reflection.
  - Added unit tests in `tests/test_dream_report.py` and updated `tests/test_mcp_annotations.py` (14 tools).

## 2026-12-12

- **Dynamic client attribution (`memd/client.py`)**:
  - Replaced hardcoded `source="claude"` in `memd_save` with dynamic attribution (`X-Memd-Client` HTTP header → MCP `clientInfo.name` → `"mcp"`), sanitized to a max 64-char lowercase slug (and rejecting secret-shaped values).
  - Honored `X-Memd-Client` on `/api/rpc` `save` when `source` is omitted and sanitized `source` in `Memd.save()`.
  - Added unit tests in `tests/test_client_attribution.py`.

- **Markdown snapshot export (`cli/memd_cli.py export`)**:
  - Added `export <out_dir>` subcommand to `cli/memd_cli.py` exporting memories (`global/<name>.md` and `projects/<key>/<name>.md`) with YAML 1.2 frontmatter, links, and `[[wikilink]]` bodies (stdlib-only, path-traversal guarded, supports `--scope`, `--exact-scope`, `--status active|archived|pending_review|all`, and `--json`).

- **Host CLI (`cli/memd_cli.py`)**:
  - Added stdlib-only host CLI with `doctor` (token permissions, `/healthz`, authenticated RPC stats, unreadable inbox warnings), `stats`, `list`, `search`, `get`, `history`, `restore`, and `rpc` subcommands (proxy-safe, never echoes tokens).
  - Added unit tests in `tests/test_cli.py` against a local loopback HTTP server and excluded `cli/` in `.dockerignore`.

- **MCP tool annotations**:
  - Added explicit MCP `ToolAnnotations` (`title`, `readOnlyHint`, `destructiveHint`, `idempotentHint`, `openWorldHint`) to all 13 `memd_*` tools in `memd/server.py` so MCP clients can safely identify read-only, idempotent, additive, destructive, and open-world operations.

- **CI & PR lint checks**:
  - Added `.github/workflows/ci.yml` running Ruff (`E`, `F`, `W`, `B`, ignoring `E501`), Docker Compose & `fetch.yaml.example` policy validation, Markdown link/anchor verification, and `pytest` unit tests on every PR and push to `main`.
  - Added `pyproject.toml` for `ruff` and `pytest` configuration, excluded `.github/` and `pyproject.toml` in `.dockerignore`, and cleaned up minor lint findings (`F401`, `B023`, `B904`, `B905`).
- **Multi-client documentation**:
  - Added [docs/clients.md](docs/clients.md) with setup guides for Claude Code (MCP + hooks), Gemini CLI / Antigravity, Codex CLI / ChatGPT, Ollama MCP frontends, and custom `/api/rpc` scripts.
  - Moved Claude Code setup and hooks out of [README.md](README.md) into [docs/clients.md](docs/clients.md) and removed the `History` section from [README.md](README.md).
- **API, reliability, and security hardening**:
  - Tightened `/api/rpc` request/argument validation (`400` on malformed body/`op`/`args` and `ValueError`, `type`/`kinds` validation in `list`/`search`, and `type`-filtered `memd_search` now queries memories only).
  - Clamped `inbox_review` (`limit`, `max_chars`, `min_chars`), env-configured crawl limits (validated before DB writes), and validated/short-circuited `chunks=[]` in `doc_get`.
  - Enabled `AsyncConnectionPool.check_connection`, guarded migration advisory-unlock in `finally`, and ensured DB pool cleanup on startup errors.
  - Caught mid-stream `httpcore.NetworkError` in `memd-fetch` (`422`), validated `etag`/`last_modified` string types (`400`), and parsed `/proc/net/ipv6_route` in `container_networks()`.
  - Hardened `hooks/memd_hook.py` against broken/full pipes (`0.5 s` lock timeout, `OSError` guards, stdout/stderr flush) and restricted `~/.cache/memd/identity.json` permissions (`0700`/`0600` via `NamedTemporaryFile`).
  - Broadened `openai-key` detection in `memd/guard.py` (`sk-proj-*`, `sk-svcacct-*`, `_`/`-`, excluding `sk-ant-*`) and replaced literal invisible Unicode chars in `memd/chunker.py` with `\uXXXX` escapes.
  - Bounded/hardened `tmpfs` mounts and added `shm_size: 128m` for `memd-db` in `deploy/compose.yaml`; added `.dockerignore` and removed `/app/memd/requirements.txt` in `Dockerfile`.
  - Added a `pytest` unit test suite under `tests/`.
- **Documentation & agent instructions**:
  - Replaced `CLAUDE.md` with `AGENTS.md` for agent-agnostic repository instructions.
  - Added [docs/reference.md](docs/reference.md) covering MCP tools, RPC ops, `memd-fetch` policy, secret guard patterns, and database migrations.
  - Updated [README.md](README.md) repository layout, configuration defaults, migration notes, and checkout path placeholders.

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
