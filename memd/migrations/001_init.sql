-- memd initial schema: memories, history, links, inbox, session injections,
-- ingested documents and their chunks.

CREATE EXTENSION IF NOT EXISTS vector;
CREATE EXTENSION IF NOT EXISTS pgcrypto;

CREATE TYPE memory_type AS ENUM ('user', 'feedback', 'project', 'reference');
CREATE TYPE memory_status AS ENUM ('active', 'archived', 'pending_review');
CREATE TYPE doc_status AS ENUM ('active', 'archived');

CREATE TABLE memories (
    id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    name             text NOT NULL CHECK (name ~ '^[a-z0-9][a-z0-9-]{0,99}$'),
    scope            text NOT NULL CHECK (scope = 'global' OR scope ~ '^project:[A-Za-z0-9._-]{1,200}$'),
    type             memory_type NOT NULL,
    description      text NOT NULL,
    body             text NOT NULL,
    status           memory_status NOT NULL DEFAULT 'active',
    source           text NOT NULL DEFAULT 'manual',
    supersedes       uuid REFERENCES memories(id) ON DELETE SET NULL,
    created_at       timestamptz NOT NULL DEFAULT now(),
    updated_at       timestamptz NOT NULL DEFAULT now(),
    last_accessed_at timestamptz,
    access_count     integer NOT NULL DEFAULT 0,
    content_hash     text NOT NULL,
    embedding        vector(384) NOT NULL,
    tsv              tsvector GENERATED ALWAYS AS (
                         setweight(to_tsvector('english', replace(name, '-', ' ')), 'A') ||
                         setweight(to_tsvector('english', description), 'B') ||
                         setweight(to_tsvector('english', body), 'C')
                     ) STORED,
    UNIQUE (scope, name)
);
CREATE INDEX memories_embedding_hnsw ON memories USING hnsw (embedding vector_cosine_ops);
CREATE INDEX memories_tsv_gin ON memories USING gin (tsv);
CREATE INDEX memories_scope_type_status ON memories (scope, type, status);

CREATE TABLE memory_history (
    id          bigserial PRIMARY KEY,
    memory_id   uuid NOT NULL REFERENCES memories(id) ON DELETE CASCADE,
    snapshot    jsonb NOT NULL,
    changed_at  timestamptz NOT NULL DEFAULT now(),
    reason      text NOT NULL
);
CREATE INDEX memory_history_memory ON memory_history (memory_id, id);

CREATE TABLE links (
    src_id uuid NOT NULL REFERENCES memories(id) ON DELETE CASCADE,
    dst_id uuid NOT NULL REFERENCES memories(id) ON DELETE CASCADE,
    PRIMARY KEY (src_id, dst_id),
    CHECK (src_id <> dst_id)
);

CREATE TABLE inbox (
    session_id      text PRIMARY KEY,
    transcript_path text NOT NULL,
    project_key     text,
    queued_at       timestamptz NOT NULL DEFAULT now(),
    reviewed_at     timestamptz
);
CREATE INDEX inbox_pending ON inbox (queued_at) WHERE reviewed_at IS NULL;

CREATE TABLE documents (
    id             uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    url            text NOT NULL,
    final_url      text NOT NULL,
    title          text NOT NULL,
    scope          text NOT NULL CHECK (scope = 'global' OR scope ~ '^project:[A-Za-z0-9._-]{1,200}$'),
    content_type   text NOT NULL,
    fetched_at     timestamptz NOT NULL DEFAULT now(),
    content_hash   text NOT NULL,
    etag           text,
    last_modified  text,
    status         doc_status NOT NULL DEFAULT 'active',
    tags           text[] NOT NULL DEFAULT '{}',
    note           text,
    text           text NOT NULL,
    redactions     integer NOT NULL DEFAULT 0,
    created_at     timestamptz NOT NULL DEFAULT now(),
    UNIQUE (final_url, scope)
);
CREATE INDEX documents_url ON documents (url);

CREATE TABLE document_versions (
    id           bigserial PRIMARY KEY,
    document_id  uuid NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
    text         text NOT NULL,
    content_hash text NOT NULL,
    fetched_at   timestamptz NOT NULL,
    archived_at  timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE chunks (
    id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    document_id   uuid NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
    ord           integer NOT NULL,
    heading_path  text NOT NULL DEFAULT '',
    text          text NOT NULL,
    embedding     vector(384) NOT NULL,
    tsv           tsvector GENERATED ALWAYS AS (
                      setweight(to_tsvector('english', heading_path), 'B') ||
                      setweight(to_tsvector('english', text), 'C')
                  ) STORED,
    UNIQUE (document_id, ord)
);
CREATE INDEX chunks_embedding_hnsw ON chunks USING hnsw (embedding vector_cosine_ops);
CREATE INDEX chunks_tsv_gin ON chunks USING gin (tsv);

CREATE TABLE session_injections (
    session_id  text NOT NULL,
    item_id     uuid NOT NULL,
    injected_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (session_id, item_id)
);
CREATE INDEX session_injections_age ON session_injections (injected_at);
