-- Project-key registry. The hook derives a key from the repository's directory name, which
-- collides when two repositories share a name (two `infra` checkouts, for example). The first
-- repository seen with a name keeps the plain key, so existing `project:<name>` scopes stay
-- where they are; a different repository with the same name gets `<name>-<repo_id prefix>`.
-- repo_id is an opaque hash computed by the hook (of the origin URL, or of the path when there
-- is no remote); memd never sees the URL or path itself.
CREATE TABLE project_keys (
    key        text PRIMARY KEY,
    repo_id    text NOT NULL UNIQUE,
    created_at timestamptz NOT NULL DEFAULT now()
);
