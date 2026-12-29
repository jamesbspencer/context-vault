"""Runtime settings, read once from the environment."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from psycopg.conninfo import make_conninfo


def _read_secret(var: str, file_var: str) -> str:
    """Return a secret from `<var>` or from the file named by `<file_var>`."""
    if os.environ.get(var):
        return os.environ[var]
    path = os.environ.get(file_var)
    if path:
        return Path(path).read_text().strip()
    return ""


def _float(name: str, default: float) -> float:
    return float(os.environ.get(name, default))


def _int(name: str, default: int) -> int:
    return int(os.environ.get(name, default))


@dataclass(frozen=True)
class Settings:
    db_host: str
    db_port: int
    db_name: str
    db_user: str
    db_password: str
    api_token: str
    listen_host: str
    listen_port: int
    fetch_url: str
    embedder: str  # "fastembed" or "fake" (tests)
    model_name: str
    model_dir: str | None
    host_transcripts_dir: str
    transcripts_dir: str
    # Retrieval gates (cosine similarity) for hook injection. Tuned on bge-small with real
    # memories: relevant prompts score 0.65-0.80, unrelated ones <= 0.46.
    hook_min_sim_memory: float
    hook_min_sim_doc: float
    dedup_threshold: float  # distinct-but-related memories reach ~0.90; rephrasings >= 0.95
    max_chunks: int
    max_text_bytes: int
    # Sub-page ingest: how many link levels below the start page to follow, and the
    # most sub-pages one ingest may add.
    crawl_depth: int = 1
    crawl_max_pages: int = 25
    # Read-only local document mount for memd_ingest_local.
    docs_dir: str = "/docs"
    local_max_files: int = 100

    @property
    def dsn(self) -> str:
        # make_conninfo quotes values, so a password with spaces, quotes or backslashes works.
        return make_conninfo(
            host=self.db_host, port=self.db_port, dbname=self.db_name, user=self.db_user, password=self.db_password
        )


def load() -> Settings:
    return Settings(
        db_host=os.environ.get("MEMD_DB_HOST", "127.0.0.1"),
        db_port=_int("MEMD_DB_PORT", 5432),
        db_name=os.environ.get("MEMD_DB_NAME", "memd"),
        db_user=os.environ.get("MEMD_DB_USER", "memd"),
        db_password=_read_secret("MEMD_DB_PASSWORD", "MEMD_DB_PASSWORD_FILE"),
        api_token=_read_secret("MEMD_API_TOKEN", "MEMD_API_TOKEN_FILE"),
        listen_host=os.environ.get("MEMD_LISTEN_HOST") or "127.0.0.1",
        listen_port=_int("MEMD_LISTEN_PORT", 7811),
        fetch_url=os.environ.get("MEMD_FETCH_URL", "http://memd-fetch-internal:8080"),
        embedder=os.environ.get("MEMD_EMBEDDER", "fastembed"),
        model_name=os.environ.get("MEMD_MODEL", "BAAI/bge-small-en-v1.5"),
        model_dir=os.environ.get("MEMD_MODEL_DIR") or None,
        host_transcripts_dir=os.environ.get("MEMD_HOST_TRANSCRIPTS_DIR", ""),
        transcripts_dir=os.environ.get("MEMD_TRANSCRIPTS_DIR", "/transcripts"),
        docs_dir=os.environ.get("MEMD_DOCS_DIR") or "/docs",
        local_max_files=_int("MEMD_LOCAL_MAX_FILES", 100),
        hook_min_sim_memory=_float("MEMD_HOOK_MIN_SIM_MEMORY", 0.65),
        hook_min_sim_doc=_float("MEMD_HOOK_MIN_SIM_DOC", 0.70),
        dedup_threshold=_float("MEMD_DEDUP_THRESHOLD", 0.95),
        max_chunks=_int("MEMD_MAX_CHUNKS", 400),
        max_text_bytes=_int("MEMD_MAX_TEXT_BYTES", 1_000_000),
        crawl_depth=_int("MEMD_CRAWL_DEPTH", 1),
        crawl_max_pages=_int("MEMD_CRAWL_MAX_PAGES", 25),
    )
