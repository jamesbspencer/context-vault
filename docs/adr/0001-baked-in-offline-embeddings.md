# Baked-in offline embeddings

`memd` is a local-only memory service that must start predictably and never leak memory text to external providers. We bake `BAAI/bge-small-en-v1.5` (384 dimensions) into the container image at build time and run with `HF_HUB_OFFLINE=1` rather than calling an external embedding API or downloading weights at runtime.

## Consequences

Changing the embedding model or vector dimension requires rebuilding the image, adding a migration for the `vector(384)` columns across `memories`, `memory_chunks`, and `chunks`, and re-embedding existing rows.
