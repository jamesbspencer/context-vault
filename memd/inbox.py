"""Turn Claude Code JSONL transcripts into compact excerpts for memory review."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path

_REMINDER = re.compile(r"<system-reminder>.*?</system-reminder>", re.S)


class TranscriptPathError(ValueError):
    pass


def map_path(host_path: str, host_root: str, container_root: str) -> Path:
    """Map a host transcript path into the read-only mount, refusing anything outside it."""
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
    return mapped


def _text_of(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = [b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text"]
        return "\n".join(p for p in parts if p)
    return ""


def excerpt(path: Path, max_chars: int = 30_000) -> str:
    """User and assistant text turns (no tool calls/results, no system reminders)."""
    turns: list[str] = []
    with path.open(encoding="utf-8", errors="replace") as fh:
        for line in fh:
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            role = rec.get("type")
            if role not in ("user", "assistant") or rec.get("isMeta"):
                continue
            msg = rec.get("message") or {}
            text = _REMINDER.sub("", _text_of(msg.get("content"))).strip()
            if text:
                turns.append(f"[{role}] {text}")
    full = "\n\n".join(turns)
    if len(full) <= max_chars:
        return full
    head = max_chars // 4
    return full[:head] + "\n\n[… middle of session omitted …]\n\n" + full[-(max_chars - head):]
