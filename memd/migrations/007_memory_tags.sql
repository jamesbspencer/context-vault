-- Add tags array to memories with a GIN index for fast AND/OR tag filtering.
ALTER TABLE memories ADD COLUMN tags text[] NOT NULL DEFAULT '{}';
CREATE INDEX memories_tags_gin ON memories USING gin (tags);
