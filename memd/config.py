"""Runtime settings, read once from the environment."""

from __future__ import annotations

import ipaddress
import os
import re
from dataclasses import dataclass
from pathlib import Path

from psycopg.conninfo import make_conninfo

# Matches defaults in memd/rerank.py (kept here so config.py stays standalone-loadable).
DEFAULT_RERANKER_MODEL = "Xenova/ms-marco-MiniLM-L-6-v2"
DEFAULT_RERANKER_TOP_K = 30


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


_HOST_LABEL_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?$")
_HOST_PATTERN = re.compile(r"^(?:\[[0-9A-Fa-f:]+\]|[A-Za-z0-9.-]+)(?::(?:\*|[0-9]{1,5}))?\Z")


def parse_extra_allowed_hosts(raw: str) -> tuple[str, ...]:
    """Parse comma-separated Host allowlist entries (e.g. 'memd-internal:*').

    Rejects bare wildcards, schemes, paths, userinfo, empty labels, invalid IPv6,
    whitespace, and control chars. Canonicalizes lowercase host and numeric ports.
    """
    seen: list[str] = []
    for part in raw.split(","):
        if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in part):
            raise ValueError("MEMD_EXTRA_ALLOWED_HOSTS must not contain control characters")
        entry = part.strip()
        if not entry:
            continue
        if not _HOST_PATTERN.fullmatch(entry):
            raise ValueError(f"invalid MEMD_EXTRA_ALLOWED_HOSTS entry {entry!r}")
        if entry.startswith("["):
            inner, _, port_part = entry[1:].rpartition("]")
            try:
                addr = ipaddress.IPv6Address(inner)
            except ValueError:
                raise ValueError(f"invalid IPv6 literal in MEMD_EXTRA_ALLOWED_HOSTS entry {entry!r}") from None
            host_norm = f"[{addr.compressed}]"
            port_str = port_part[1:] if port_part.startswith(":") else ""
        elif ":" in entry:
            host_part, port_str = entry.rsplit(":", 1)
            labels = host_part.split(".")
            if any(not _HOST_LABEL_RE.fullmatch(lbl) for lbl in labels):
                raise ValueError(f"invalid hostname in MEMD_EXTRA_ALLOWED_HOSTS entry {entry!r}")
            host_norm = host_part.lower()
        else:
            labels = entry.split(".")
            if any(not _HOST_LABEL_RE.fullmatch(lbl) for lbl in labels):
                raise ValueError(f"invalid hostname in MEMD_EXTRA_ALLOWED_HOSTS entry {entry!r}")
            host_norm = entry.lower()
            port_str = ""
        if port_str and port_str != "*":
            port_num = int(port_str)
            if not (1 <= port_num <= 65535):
                raise ValueError(f"invalid port in MEMD_EXTRA_ALLOWED_HOSTS entry {entry!r}")
            norm = f"{host_norm}:{port_num}"
        elif port_str == "*":
            norm = f"{host_norm}:*"
        else:
            norm = host_norm
        if norm not in seen:
            seen.append(norm)
    return tuple(seen)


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
    # Optional extra Host-header entries for /mcp (e.g. shared internal Docker network aliases).
    extra_allowed_hosts: tuple[str, ...] = ()
    # Optional offline second-stage cross-encoder reranker (""/"none" disables).
    reranker: str = ""
    reranker_model: str = DEFAULT_RERANKER_MODEL
    reranker_top_k: int = DEFAULT_RERANKER_TOP_K

    @property
    def dsn(self) -> str:
        # make_conninfo quotes values, so a password with spaces, quotes or backslashes works.
        return make_conninfo(
            host=self.db_host, port=self.db_port, dbname=self.db_name, user=self.db_user, password=self.db_password
        )


def load() -> Settings:
    reranker_top_k = _int("MEMD_RERANKER_TOP_K", DEFAULT_RERANKER_TOP_K)
    if not (1 <= reranker_top_k <= 100):
        raise ValueError(f"MEMD_RERANKER_TOP_K must be between 1 and 100 (got {reranker_top_k})")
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
        extra_allowed_hosts=parse_extra_allowed_hosts(os.environ.get("MEMD_EXTRA_ALLOWED_HOSTS", "")),
        reranker=os.environ.get("MEMD_RERANKER", ""),
        reranker_model=os.environ.get("MEMD_RERANKER_MODEL", DEFAULT_RERANKER_MODEL),
        reranker_top_k=reranker_top_k,
    )
