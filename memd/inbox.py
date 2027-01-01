"""Turn Claude Code JSONL transcripts into compact excerpts for memory review."""

from __future__ import annotations

import errno
import json
import os
import re
import stat
from collections import deque
from pathlib import Path

_REMINDER = re.compile(r"<system-reminder>.*?</system-reminder>", re.S)
MAX_TRANSCRIPT_BYTES = 50 * 1024 * 1024


class TranscriptPathError(ValueError):
    pass


def map_path(host_path: str, host_root: str, container_root: str, *, user_slug: str | None = None) -> Path:
    """Map a host transcript path into the read-only mount, refusing anything outside it.

    When ``user_slug`` is provided (multi-user token), the resolved path must remain
    strictly inside ``<container_root>/<user_slug>/`` so directory symlinks cannot
    escape into another user's transcripts.
    """
    if not host_root:
        raise TranscriptPathError("MEMD_HOST_TRANSCRIPTS_DIR is not configured")
    host_root = os.path.normpath(host_root)
    norm = os.path.normpath(host_path)
    if not os.path.isabs(norm) or not os.path.isabs(host_root):
        raise TranscriptPathError("transcript paths must be absolute")
    if os.path.commonpath([norm, host_root]) != host_root:
        raise TranscriptPathError(f"transcript is outside {host_root}")
    rel = os.path.relpath(norm, host_root)
    mapped = Path(container_root, rel).resolve()
    root = Path(container_root).resolve()
    if mapped != root and root not in mapped.parents:
        raise TranscriptPathError("transcript path escapes the transcripts mount")
    if user_slug is not None:
        user_root = Path(container_root, user_slug).resolve()
        if user_root != root and root not in user_root.parents:
            raise TranscriptPathError("user transcript directory escapes the transcripts mount")
        if mapped == user_root or user_root not in mapped.parents:
            raise TranscriptPathError(f"transcript escapes user directory {user_slug!r}")
    return mapped


def _text_of(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = [b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text"]
        return "\n".join(p for p in parts if isinstance(p, str) and p)
    return ""


def excerpt(path: Path, max_chars: int = 30_000, max_file_bytes: int = MAX_TRANSCRIPT_BYTES) -> str:
    """User and assistant text turns (no tool calls/results, no system reminders).

    Opens with ``O_NOFOLLOW | O_NONBLOCK`` and verifies a regular file under ``max_file_bytes``
    so symlinks, FIFOs, and runaway files cannot escape or hang the reader.
    """
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise TranscriptPathError(f"refusing symlink transcript: {path.name}") from None
        raise
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise TranscriptPathError(f"transcript is not a regular file: {path.name}")
        if st.st_size > max_file_bytes:
            raise TranscriptPathError(f"transcript exceeds {max_file_bytes:,} bytes: {path.name}")
        bytes_read = 0
        head_limit = max_chars // 4
        tail_limit = max_chars - head_limit
        head_buf = ""
        tail_chunks: deque[str] = deque()
        tail_len = 0
        total_len = 0
        with os.fdopen(fd, "rb", closefd=False) as fh:
            for raw_line in fh:
                bytes_read += len(raw_line)
                if bytes_read > max_file_bytes:
                    raise TranscriptPathError(f"transcript exceeds {max_file_bytes:,} bytes: {path.name}")
                line = raw_line.decode("utf-8", errors="replace")
                try:
                    rec = json.loads(line)
                except (json.JSONDecodeError, RecursionError):
                    continue
                if not isinstance(rec, dict):
                    continue
                role = rec.get("type")
                if role not in ("user", "assistant") or rec.get("isMeta"):
                    continue
                msg = rec.get("message")
                if not isinstance(msg, dict):
                    continue
                text = _REMINDER.sub("", _text_of(msg.get("content"))).strip()
                if not text:
                    continue
                turn = f"[{role}] {text}"
                piece = turn if total_len == 0 else "\n\n" + turn
                total_len += len(piece)
                if len(head_buf) < max_chars + 1:
                    head_buf += piece[: max_chars + 1 - len(head_buf)]
                tail_chunks.append(piece)
                tail_len += len(piece)
                # Drop leading chunks once we have safely more than tail_limit characters.
                while tail_chunks and tail_len - len(tail_chunks[0]) >= tail_limit:
                    tail_len -= len(tail_chunks.popleft())
    finally:
        os.close(fd)
    if total_len <= max_chars:
        return head_buf
    tail = "" if tail_limit == 0 else "".join(tail_chunks)[-tail_limit:]
    return head_buf[:head_limit] + "\n\n[… middle of session omitted …]\n\n" + tail
