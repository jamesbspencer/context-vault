-- Parent/child chunks for oversized memories (> bge-small's 512-token window headroom).
CREATE TABLE memory_chunks (
    id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    memory_id     uuid NOT NULL REFERENCES memories(id) ON DELETE CASCADE,
    ord           integer NOT NULL,
    heading_path  text NOT NULL DEFAULT '',
    text          text NOT NULL,
    embedding     vector(384) NOT NULL,
    tsv           tsvector GENERATED ALWAYS AS (
                      setweight(to_tsvector('english', heading_path), 'B') ||
                      setweight(to_tsvector('english', text), 'C')
                  ) STORED,
    UNIQUE (memory_id, ord)
);
CREATE INDEX memory_chunks_embedding_hnsw ON memory_chunks USING hnsw (embedding vector_cosine_ops);
CREATE INDEX memory_chunks_tsv_gin ON memory_chunks USING gin (tsv);
