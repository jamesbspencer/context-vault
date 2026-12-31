-- Multi-user and team support (additive; existing rows remain intact with NULL owners/authors).
-- NULL owner/author rows belong to the bootstrap admin (MEMD_API_TOKEN).
-- Users are soft-deactivated (active = false) rather than hard-deleted.

CREATE TABLE users (
    id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    slug         text NOT NULL UNIQUE CHECK (slug ~ '^[a-z0-9][a-z0-9-]{0,63}$'),
    display_name text NOT NULL DEFAULT '',
    role         text NOT NULL CHECK (role IN ('admin', 'member')),
    active       boolean NOT NULL DEFAULT true,
    created_at   timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE teams (
    id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    slug         text NOT NULL UNIQUE CHECK (slug ~ '^[a-z0-9][a-z0-9-]{0,63}$'),
    display_name text NOT NULL DEFAULT '',
    created_at   timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE team_members (
    team_id    uuid NOT NULL REFERENCES teams(id) ON DELETE CASCADE,
    user_id    uuid NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    role       text NOT NULL CHECK (role IN ('owner', 'editor', 'viewer')),
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (team_id, user_id)
);
CREATE INDEX team_members_user ON team_members (user_id);

CREATE TABLE api_tokens (
    id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id      uuid NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    token_hash   text NOT NULL UNIQUE CHECK (token_hash ~ '^[0-9a-f]{64}$'),
    token_prefix text NOT NULL CHECK (char_length(token_prefix) <= 16),
    label        text NOT NULL DEFAULT '',
    read_only    boolean NOT NULL DEFAULT false,
    expires_at   timestamptz,
    revoked_at   timestamptz,
    last_used_at timestamptz,
    created_at   timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX api_tokens_user ON api_tokens (user_id);

-- Normalized project ownership keyed by canonical project key (004_project_key_aliases.sql
-- changed project_keys PK to repo_id so multiple alias rows share one key). Keeping ownership
-- in a separate table prevents split-brain owners across alias rows and keeps hook alias
-- inserts (INSERT INTO project_keys (key, repo_id) ... ON CONFLICT DO NOTHING) unchanged.
-- Unassigned keys (no row, or both columns NULL) remain admin-only (fail-closed).
CREATE TABLE project_owners (
    key           text PRIMARY KEY,
    owner_user_id uuid REFERENCES users(id) ON DELETE SET NULL,
    team_id       uuid REFERENCES teams(id) ON DELETE SET NULL,
    created_at    timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT project_owners_single_owner
        CHECK (NOT (owner_user_id IS NOT NULL AND team_id IS NOT NULL))
);
CREATE INDEX project_owners_user ON project_owners (owner_user_id) WHERE owner_user_id IS NOT NULL;
CREATE INDEX project_owners_team ON project_owners (team_id) WHERE team_id IS NOT NULL;

-- Expand scope CHECK constraints to allow user:<slug> and team:<slug>.
ALTER TABLE memories DROP CONSTRAINT memories_scope_check;
ALTER TABLE memories ADD CONSTRAINT memories_scope_check CHECK (
    scope = 'global'
    OR scope ~ '^project:[A-Za-z0-9._-]{1,200}$'
    OR scope ~ '^user:[a-z0-9][a-z0-9-]{0,63}$'
    OR scope ~ '^team:[a-z0-9][a-z0-9-]{0,63}$'
);

ALTER TABLE documents DROP CONSTRAINT documents_scope_check;
ALTER TABLE documents ADD CONSTRAINT documents_scope_check CHECK (
    scope = 'global'
    OR scope ~ '^project:[A-Za-z0-9._-]{1,200}$'
    OR scope ~ '^user:[a-z0-9][a-z0-9-]{0,63}$'
    OR scope ~ '^team:[a-z0-9][a-z0-9-]{0,63}$'
);

-- Attribution columns (nullable; NULL means bootstrap admin / legacy single-user row).
-- Unindexed because users are soft-deactivated (active = false) rather than hard-deleted.
ALTER TABLE memories ADD COLUMN created_by uuid REFERENCES users(id) ON DELETE SET NULL;
ALTER TABLE memories ADD COLUMN updated_by uuid REFERENCES users(id) ON DELETE SET NULL;

ALTER TABLE documents ADD COLUMN created_by uuid REFERENCES users(id) ON DELETE SET NULL;
ALTER TABLE documents ADD COLUMN updated_by uuid REFERENCES users(id) ON DELETE SET NULL;

-- User isolation for transcript inbox and session injections.
-- ON DELETE RESTRICT prevents deleted users' private rows from re-parenting to bootstrap admin (NULL).
-- session_injections keeps PK (session_id, item_id) here for compatibility with single-user upserts;
-- the store-layer wiring PR must enforce per-user ownership / migrate conflict keys for multi-user.
ALTER TABLE inbox ADD COLUMN user_id uuid REFERENCES users(id) ON DELETE RESTRICT;
CREATE INDEX inbox_user_pending ON inbox (user_id, queued_at) WHERE reviewed_at IS NULL;

ALTER TABLE session_injections ADD COLUMN user_id uuid REFERENCES users(id) ON DELETE RESTRICT;
CREATE INDEX session_injections_user ON session_injections (user_id);
