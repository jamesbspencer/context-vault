-- Add optional typed relation column to link edges (default 'related')
-- and indexes for lightweight 1-2 hop neighborhood traversal and as_of lookups.
ALTER TABLE links
    ADD COLUMN relation text NOT NULL DEFAULT 'related'
    CHECK (relation IN ('related', 'causes', 'fixes', 'contradicts', 'depends_on', 'supersedes'));

CREATE INDEX IF NOT EXISTS links_dst_id ON links (dst_id);
CREATE INDEX IF NOT EXISTS links_src_relation ON links (src_id, relation);
CREATE INDEX IF NOT EXISTS links_dst_relation ON links (dst_id, relation);
CREATE INDEX IF NOT EXISTS memory_history_memory_changed_at
    ON memory_history (memory_id, changed_at, id);
