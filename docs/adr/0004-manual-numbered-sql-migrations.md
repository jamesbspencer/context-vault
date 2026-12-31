# Manual numbered SQL migrations without an ORM

`memd`'s PostgreSQL schema relies heavily on `pgvector` HNSW indexes, generated `tsvector` columns, partial indexes, and hand-tuned hybrid-search SQL. We apply append-only numbered files in `memd/migrations/NNN_name.sql` tracked in `schema_migrations` instead of adopting an ORM or Alembic, keeping dependencies minimal and SQL behavior explicit.

## Consequences

Applied migrations must never be edited; every schema change requires a new numbered migration file and a `pg_dump` backup beforehand.
