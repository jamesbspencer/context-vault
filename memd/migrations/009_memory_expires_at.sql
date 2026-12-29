-- Add optional expiration timestamp to memories with a partial index for expiration sweeps/reports,
-- plus a partial index on the existing `supersedes` self-FK for `superseded_by` lookups.
ALTER TABLE memories ADD COLUMN expires_at timestamptz;
CREATE INDEX memories_expires_at ON memories (expires_at) WHERE expires_at IS NOT NULL;
CREATE INDEX memories_supersedes ON memories (supersedes) WHERE supersedes IS NOT NULL;
