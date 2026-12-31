# Single-instance RBAC, strict user privacy, and pure `AccessPolicy`

`memd` supports multiple **Users** and **Teams** inside a single PostgreSQL instance rather than deploying separate databases per tenant. Existing single-user installs continue working unchanged because `MEMD_API_TOKEN` resolves to `BOOTSTRAP_ADMIN` (`user_id=None`, `instance_role="admin"`).

Authorization is split into three explicit layers:

- **`memd/policy.py` (`AccessPolicy`)**: a pure, zero-I/O module that evaluates every read, write, move, and link-visibility decision from a preloaded **`Principal`** (`instance_role`, `team_roles`, `owned_projects`, `team_projects`, `read_only`). Keeping policy pure avoids hidden database lookups inside authorization checks and makes every rule directly unit-testable.
- **`memd/auth.py` (`Authenticator`)**: resolves Bearer tokens at the HTTP/ASGI boundary (constant-time match for `MEMD_API_TOKEN`, otherwise SHA-256 lookup against `api_tokens` via `MemdStore.lookup_token`) and stores the `Principal` on a shallow copy of ASGI `scope["memd_principal"]` (no `ContextVar`).
- **`memd/service.py` & `memd/store.py`**: propagate the `Principal` fail-closed via `Memd.with_principal(principal)` and enforce `AccessPolicy` plus owner filtering across memories, documents, **Transcript Inbox**, **Session Injections**, stats, backfill, and **Dream Report**.

Key invariants:

- **Strict `user:<slug>` privacy**: a personal `user:<slug>` scope is readable and writable only by its owner; other users and even `admin` principals (including `BOOTSTRAP_ADMIN`) are denied.
- **Normalized project ownership**: `project_owners` is keyed by canonical project `key` (not `project_keys.repo_id`) so aliases for the same repository cannot split ownership. Unassigned `project:<key>` scopes fail closed for non-admin `member` principals.
- **Safe defaults for tokens**: API tokens store only a SHA-256 hash and a 12-char display prefix; raw tokens are returned once at creation. `read_only` tokens cannot mutate memories, documents, inbox rows, or `session_injections`.

## Consequences

- Adding a new MCP tool, RPC op, or background query requires explicit `AccessPolicy` enforcement and owner scoping before exposing data.
- Single-instance multi-user deployments rely on application-level authorization rather than PostgreSQL Row-Level Security (RLS), so every new store query must accept and apply caller scope filters.
- `BOOTSTRAP_ADMIN` keeps legacy single-user tokens working without migration friction while remaining subject to strict `user:<other>` exclusion.
