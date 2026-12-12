"""Split extracted Markdown into heading-aware chunks sized for bge-small (512-token limit)."""

from __future__ import annotations

import math
import re
from dataclasses import dataclass

TARGET_TOKENS = 350
OVERLAP_TOKENS = 50

_HEADING = re.compile(r"^(#{1,6})\s+(.+?)\s*#*\s*$")
_FENCE = re.compile(r"^\s*(```|~~~)")
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\u200b-\u200f\u2028-\u202e\u2060-\u2064\ufeff]")


@dataclass
class Chunk:
    heading_path: str
    text: str


def estimate_tokens(text: str) -> int:
    """Conservative WordPiece estimate: the larger of a word- and a character-based guess."""
    words = len(text.split())
    return max(math.ceil(words * 1.4), math.ceil(len(text) / 3.5))


def clean(text: str) -> str:
    """Drop control and zero-width characters (keeps newlines and tabs)."""
    return _CONTROL.sub("", text.replace("\r\n", "\n").replace("\r", "\n"))


def _sections(markdown: str) -> list[tuple[str, list[str]]]:
    """Group lines into (heading_path, paragraphs). Code fences stay whole."""
    path: list[tuple[int, str]] = []
    sections: list[tuple[str, list[str]]] = []
    paras: list[str] = []
    buf: list[str] = []
    in_fence = False

    def flush_para():
        if buf and "".join(buf).strip():
            paras.append("\n".join(buf).strip())
        buf.clear()

    def flush_section():
        flush_para()
        if paras:
            sections.append((" › ".join(t for _, t in path), paras.copy()))
        paras.clear()

    for line in markdown.split("\n"):
        if _FENCE.match(line):
            in_fence = not in_fence
            buf.append(line)
            if not in_fence:
                flush_para()
            continue
        if in_fence:
            buf.append(line)
            continue
        m = _HEADING.match(line)
        if m:
            flush_section()
            level, title = len(m.group(1)), m.group(2).strip()
            path[:] = [(lv, t) for lv, t in path if lv < level]
            if not path or path[-1][1] != title:  # extractors often repeat the page title as a heading
                path.append((level, title))
            continue
        if not line.strip():
            flush_para()
        else:
            buf.append(line)
    flush_section()
    return sections


def _split_long(para: str, limit: int) -> list[str]:
    """Split one oversized paragraph on sentence, then word, boundaries."""
    pieces: list[str] = []
    current = ""
    for sentence in re.split(r"(?<=[.!?])\s+|\n", para):
        if not sentence:
            continue
        candidate = f"{current} {sentence}".strip()
        if estimate_tokens(candidate) <= limit:
            current = candidate
            continue
        if current:
            pieces.append(current)
        if estimate_tokens(sentence) <= limit:
            current = sentence
            continue
        # A single sentence is still too long: pack words.
        current = ""
        for word in sentence.split():
            candidate = f"{current} {word}".strip()
            if estimate_tokens(candidate) <= limit:
                current = candidate
            else:
                if current:
                    pieces.append(current)
                # A single huge "word" (e.g. minified code): hard-split by characters.
                while estimate_tokens(word) > limit:
                    cut = int(limit * 3.5)
                    pieces.append(word[:cut])
                    word = word[cut:]
                current = word
    if current:
        pieces.append(current)
    return pieces


def _tail(text: str, tokens: int) -> str:
    words = text.split()
    keep = max(1, int(tokens / 1.4))
    return " ".join(words[-keep:])


def chunk_markdown(markdown: str, target: int = TARGET_TOKENS, overlap: int = OVERLAP_TOKENS) -> list[Chunk]:
    chunks: list[Chunk] = []
    for heading_path, paras in _sections(clean(markdown)):
        units: list[str] = []
        for para in paras:
            units.extend([para] if estimate_tokens(para) <= target else _split_long(para, target))
        current = ""
        for unit in units:
            candidate = f"{current}\n\n{unit}" if current else unit
            if estimate_tokens(candidate) <= target:
                current = candidate
                continue
            # `unit` doesn't fit: close the chunk, start the next one with a
            # short overlap from its tail when that still fits.
            if current:
                chunks.append(Chunk(heading_path, current))
                with_overlap = f"{_tail(current, overlap)}\n\n{unit}"
                current = with_overlap if estimate_tokens(with_overlap) <= target else unit
            else:
                current = unit
        if current:
            chunks.append(Chunk(heading_path, current))
    return chunks
