"""Read-only local wiki export ingestion helpers.

Supports Markdown/text/RST/AsciiDoc wiki trees (Outline, GitHub Wiki, Obsidian,
Notion/Confluence Markdown exports) and HTML wiki exports (Confluence/MediaWiki)
strictly inside ``MEMD_DOCS_DIR``, reusing ``local_docs`` containment and
``O_NOFOLLOW | O_NONBLOCK`` file reads. Never exposes host paths.
"""

from __future__ import annotations

import json
import os
import posixpath
import re
import stat
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

from . import local_docs


class WikiIngestError(ValueError):
    """Raised when a local wiki export path or file cannot be safely ingested."""


HTML_EXTENSIONS: dict[str, str] = {
    ".html": "text/html",
    ".htm": "text/html",
}
WIKI_EXTENSIONS: dict[str, str] = {
    **local_docs.SUPPORTED_EXTENSIONS,
    **HTML_EXTENSIONS,
}

_IGNORED_DIRS: frozenset[str] = frozenset({"_assets", "assets", "attachments", "images", "media", "static"})
_SKIP_TAGS: frozenset[str] = frozenset({"script", "style", "noscript", "svg"})
_BLOCK_TAGS: frozenset[str] = frozenset({"p", "div", "section", "article", "tr", "br", "hr", "pre", "blockquote"})
_HEADING_TAGS: dict[str, int] = {"h1": 1, "h2": 2, "h3": 3, "h4": 4, "h5": 5, "h6": 6}


class _WikiHTMLConverter(HTMLParser):
    """Minimal stdlib HTML-to-Markdown-like text converter for wiki exports."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip_depth = 0
        self._in_title = False
        self.title = ""
        self._parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t in _SKIP_TAGS:
            self._skip_depth += 1
            return
        if self._skip_depth:
            return
        if t == "title":
            self._in_title = True
        elif t in _HEADING_TAGS:
            self._parts.append(f"\n\n{'#' * _HEADING_TAGS[t]} ")
        elif t == "li":
            self._parts.append("\n- ")
        elif t in ("td", "th"):
            self._parts.append(" | ")
        elif t in _BLOCK_TAGS:
            self._parts.append("\n\n")

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in _SKIP_TAGS and self._skip_depth > 0:
            self._skip_depth -= 1
            return
        if self._skip_depth:
            return
        if t == "title":
            self._in_title = False
        elif t in _HEADING_TAGS or t in _BLOCK_TAGS:
            self._parts.append("\n\n")

    def handle_data(self, data: str) -> None:
        if self._skip_depth:
            return
        if self._in_title:
            self.title += data
            return
        self._parts.append(data)

    def get_text(self) -> str:
        raw = "".join(self._parts)
        raw = re.sub(r"[ \t]+\n", "\n", raw)
        raw = re.sub(r"\n{3,}", "\n\n", raw)
        return raw.strip()


def html_to_text(html: str) -> tuple[str, str]:
    """Extract ``(title, structured_text)`` from an HTML wiki export page."""
    conv = _WikiHTMLConverter()
    conv.feed(html)
    conv.close()
    return re.sub(r"\s+", " ", conv.title).strip(), conv.get_text()


def _parse_frontmatter(text: str) -> tuple[dict[str, str], list[str], str]:
    """Parse minimal YAML frontmatter for wiki metadata (stdlib only)."""
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}, [], text
    end_idx: int | None = None
    for idx in range(1, len(lines)):
        if lines[idx].strip() == "---":
            end_idx = idx
            break
    if end_idx is None:
        return {}, [], text
    meta: dict[str, str] = {}
    tags: list[str] = []
    in_tags = False
    for line in lines[1:end_idx]:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if in_tags and stripped.startswith("- "):
            val = stripped[2:].strip().strip("'\"")
            if val:
                tags.append(val)
            continue
        in_tags = False
        if ":" not in line:
            continue
        key, raw_val = line.split(":", 1)
        key = key.strip().lower()
        val_raw = raw_val.strip()
        if key == "tags":
            if not val_raw:
                in_tags = True
            elif val_raw.startswith("[") and val_raw.endswith("]"):
                try:
                    parsed = json.loads(val_raw)
                    if isinstance(parsed, list):
                        tags.extend(str(x).strip() for x in parsed if str(x).strip())
                        continue
                except json.JSONDecodeError:
                    pass
                inner = val_raw[1:-1].strip()
                if inner:
                    tags.extend(x.strip().strip("'\"") for x in inner.split(",") if x.strip())
            elif val_raw:
                tags.append(val_raw.strip("'\""))
            continue
        if val_raw:
            if val_raw.startswith('"') and val_raw.endswith('"'):
                try:
                    meta[key] = str(json.loads(val_raw))
                    continue
                except json.JSONDecodeError:
                    pass
            meta[key] = val_raw.strip("'\"")
    body = "\n".join(lines[end_idx + 1 :]).strip()
    return meta, tags, body


def wiki_uri(wiki_rel: str, page_rel: str) -> str:
    """Build a canonical ``wiki://<space>/<page>`` URI without host paths."""
    space = wiki_rel.strip("/")
    page = page_rel.strip("/")
    if space:
        return f"wiki://{posixpath.join(space, page)}"
    return f"wiki://{page}"


def _human_segment(seg: str) -> str:
    stem = Path(seg).stem if "." in seg else seg
    return re.sub(r"[-_]+", " ", stem).strip() or stem


def discover_wiki_pages(
    docs_root: Path,
    target: Path,
    *,
    max_files: int,
    max_scan_entries: int = local_docs.MAX_SCAN_ENTRIES,
) -> tuple[list[tuple[Path, str, str]], int]:
    """Discover safe wiki export files under ``target`` (must be inside ``docs_root``).

    Returns ``(selected[(path, wiki_rel, page_rel)], skipped_count)``.
    """
    wiki_rel = "" if target == docs_root else target.relative_to(docs_root).as_posix()
    entries: list[tuple[Path, str, str]] = []
    skipped = 0
    if target.is_file():
        if target.suffix.lower() not in WIKI_EXTENSIONS:
            raise WikiIngestError(f"unsupported wiki file extension: {target.suffix!r}")
        parent_rel = posixpath.dirname(wiki_rel)
        return [(target, parent_rel, target.name)], 0

    def _on_walk_error(exc: OSError) -> None:
        nonlocal skipped
        skipped += 1

    scanned = 0
    for dirpath, dirnames, filenames in os.walk(target, followlinks=False, onerror=_on_walk_error):
        cur = Path(dirpath)
        kept_dirs: list[str] = []
        for d in sorted(dirnames):
            scanned += 1
            if scanned > max_scan_entries:
                raise WikiIngestError(f"wiki directory scan exceeded limit ({max_scan_entries} entries)")
            if d.startswith(".") or d.lower() in _IGNORED_DIRS:
                continue
            if (cur / d).is_symlink():
                skipped += 1
                continue
            kept_dirs.append(d)
        dirnames[:] = kept_dirs

        for fname in sorted(filenames):
            scanned += 1
            if scanned > max_scan_entries:
                raise WikiIngestError(f"wiki directory scan exceeded limit ({max_scan_entries} entries)")
            if fname.startswith("."):
                continue
            fpath = cur / fname
            try:
                st = fpath.lstat()
            except OSError:
                skipped += 1
                continue
            if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
                skipped += 1
                continue
            if fpath.suffix.lower() not in WIKI_EXTENSIONS:
                continue
            page_rel = fpath.relative_to(target).as_posix()
            entries.append((fpath, wiki_rel, page_rel))

    entries.sort(key=lambda item: item[2])
    if len(entries) > max_files:
        skipped += len(entries) - max_files
        entries = entries[:max_files]
    return entries, skipped


def read_wiki_file(
    file_path: Path,
    docs_root: Path,
    max_bytes: int,
    *,
    wiki_rel: str,
    page_rel: str,
) -> dict[str, Any]:
    """Read a wiki page securely via ``local_docs.read_local_file`` and format hierarchy metadata."""
    ext = file_path.suffix.lower()
    content_type = WIKI_EXTENSIONS.get(ext)
    if content_type is None:
        raise WikiIngestError(f"unsupported wiki file extension: {ext!r}")
    root = local_docs._validated_root(docs_root)
    try:
        rel_to_root = file_path.relative_to(root).as_posix()
    except ValueError:
        raise WikiIngestError("wiki file escapes docs mount") from None
    try:
        _title, content_type, raw_text = local_docs.read_local_file(
            file_path,
            root,
            max_bytes,
            rel_to_root,
            extensions=WIKI_EXTENSIONS,
        )
    except local_docs.LocalDocError as exc:
        raise WikiIngestError(str(exc)) from None
    return format_wiki_page(
        wiki_rel=wiki_rel,
        page_rel=page_rel,
        raw_text=raw_text,
        content_type=content_type,
    )


def format_wiki_page(
    *,
    wiki_rel: str,
    page_rel: str,
    raw_text: str,
    content_type: str,
) -> dict[str, Any]:
    """Parse a wiki page and prepend concise hierarchy/metadata context."""
    parts = [p for p in page_rel.split("/") if p]
    file_name = parts[-1] if parts else page_rel
    dir_parts = parts[:-1]
    space = wiki_rel.split("/")[-1] if wiki_rel else "wiki"

    meta: dict[str, str] = {}
    page_tags: list[str] = []
    if content_type == "text/html":
        html_title, body = html_to_text(raw_text)
        title = html_title or _human_segment(file_name)
    else:
        meta, page_tags, body = _parse_frontmatter(raw_text)
        ext = Path(file_name).suffix.lower()
        title = meta.get("title") or local_docs._title_from_text(body, ext, page_rel)

    hierarchy_segs = [_human_segment(space)] + [_human_segment(d) for d in dir_parts] + [title]
    hierarchy = " / ".join(s for s in hierarchy_segs if s)

    header_lines = [f"Space: {space}", f"Hierarchy: {hierarchy}"]
    if meta.get("parent"):
        header_lines.append(f"Parent: {meta['parent']}")
    if meta.get("updated_at") or meta.get("updated"):
        header_lines.append(f"Updated: {meta.get('updated_at') or meta.get('updated')}")

    enriched = "\n".join(header_lines) + "\n\n" + body
    return {
        "uri": wiki_uri(wiki_rel, page_rel),
        "title": title[:200],
        "text": enriched,
        "content_type": content_type,
        "hierarchy": hierarchy,
        "page_tags": page_tags,
    }
