-- Sub-page ingest: remember each page's links (NULL = not recorded, for pages ingested
-- before this migration), and which page a sub-page was found from.
ALTER TABLE documents
    ADD COLUMN links     text[],
    ADD COLUMN parent_id uuid REFERENCES documents(id) ON DELETE SET NULL;
CREATE INDEX documents_parent ON documents (parent_id);
