"""Read-only local document helpers: mount-root containment, discovery, and UTF-8 reading."""

from __future__ import annotations

import errno
import logging
import os
import posixpath
import stat
from collections.abc import Mapping
from pathlib import Path

log = logging.getLogger(__name__)

SUPPORTED_EXTENSIONS: dict[str, str] = {
    ".md": "text/markdown",
    ".markdown": "text/markdown",
    ".txt": "text/plain",
    ".rst": "text/x-rst",
    ".adoc": "text/asciidoc",
}

MAX_SCAN_ENTRIES = 10_000


class LocalDocError(ValueError):
    """Raised when a local document path or file cannot be safely ingested."""


def to_local_uri(rel_posix_path: str) -> str:
    """Canonical URI for a document under the local docs mount (never exposes host paths)."""
    return f"local://{rel_posix_path}"


def _parse_relative_parts(rel_path: str) -> tuple[list[str], bool]:
    """Validate and split a relative POSIX path into safe non-hidden segments."""
    if not isinstance(rel_path, str):
        raise LocalDocError("path must be a string")
    if "\x00" in rel_path:
        raise LocalDocError("path must not contain NUL bytes")
    if "\\" in rel_path:
        raise LocalDocError("path must use forward slashes")

    raw = rel_path.strip()
    if raw.startswith("/"):
        raise LocalDocError("path must be relative to the docs mount")

    trailing_slash = raw.endswith("/")
    parts = [p for p in raw.split("/") if p]
    if any(p == ".." for p in parts):
        raise LocalDocError("path must not contain '..' traversal segments")
    parts = [p for p in parts if p != "."]
    if any(p.startswith(".") for p in parts):
        raise LocalDocError("hidden files and directories cannot be ingested")
    return parts, trailing_slash


def _validated_root(docs_root: str | Path) -> Path:
    raw = str(docs_root).strip()
    if not raw or raw == "/":
        raise LocalDocError("MEMD_DOCS_DIR must be a non-root directory path")
    root = Path(raw).resolve(strict=False)
    if root == Path("/"):
        raise LocalDocError("MEMD_DOCS_DIR must be a non-root directory path")
    if not root.is_dir():
        raise LocalDocError("docs mount is not available or not a directory")
    return root


def resolve_doc_path(rel_path: str, docs_root: str) -> tuple[Path, str]:
    """Resolve a path relative to `docs_root`, blocking traversal, dotfiles, and symlink escapes.

    Checks every intermediate path segment for symlinks (not only the leaf).
    Returns ``(resolved_path, canonical_rel_posix_path)``. ``""`` and ``"."`` resolve to the
    mount root itself (with canonical relative path ``""``) for directory ingestion.
    """
    parts, trailing_slash = _parse_relative_parts(rel_path)
    root = _validated_root(docs_root)

    if not parts:
        return root, ""

    canonical_rel = posixpath.join(*parts)
    cur = root
    for part in parts:
        cur = cur / part
        if cur.is_symlink():
            raise LocalDocError(f"refusing symlink: {canonical_rel}")

    resolved = cur.resolve(strict=False)
    if resolved != root and root not in resolved.parents:
        raise LocalDocError("path escapes the docs mount")
    try:
        exists = resolved.exists()
        is_dir = resolved.is_dir() if exists else False
    except OSError as exc:
        raise LocalDocError(f"cannot access {canonical_rel}: {exc.strerror or type(exc).__name__}") from None
    if not exists:
        raise LocalDocError(f"local path not found: {canonical_rel}")
    if trailing_slash and not is_dir:
        raise LocalDocError(f"trailing slash is only valid for directories: {canonical_rel}")
    return resolved, canonical_rel


def _title_from_text(text: str, ext: str, rel_posix_path: str) -> str:
    if ext in (".md", ".markdown"):
        for line in text.splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            if stripped.startswith("#"):
                heading = stripped.lstrip("#").strip()
                if heading:
                    return heading
            break
    return posixpath.basename(rel_posix_path) or rel_posix_path


def _open_nofollow_relative(root: Path, rel_posix_path: str) -> int:
    """Open a regular file inside `root` using dir_fd traversal with O_NOFOLLOW | O_NONBLOCK."""
    parts, _ = _parse_relative_parts(rel_posix_path)
    if not parts:
        raise LocalDocError("path must refer to a file")

    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    file_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)

    dfd = os.open(str(root), dir_flags)
    try:
        for part in parts[:-1]:
            next_fd = os.open(part, dir_flags, dir_fd=dfd)
            os.close(dfd)
            dfd = next_fd
        return os.open(parts[-1], file_flags, dir_fd=dfd)
    finally:
        os.close(dfd)


def read_local_file(
    path: Path,
    docs_root: Path,
    max_bytes: int,
    rel_posix_path: str = "",
    *,
    extensions: Mapping[str, str] | None = None,
) -> tuple[str, str, str]:
    """Safely read a regular UTF-8 document file inside `docs_root`.

    Traverses from `docs_root` using ``dir_fd`` with ``O_DIRECTORY | O_NOFOLLOW`` on every
    directory segment and ``O_NOFOLLOW | O_NONBLOCK`` on the file leaf so symlink swaps and
    FIFOs cannot escape the mount root or hang the reader.
    Returns ``(title, content_type, text)``.
    """
    root = _validated_root(docs_root)
    if path.is_symlink():
        raise LocalDocError(f"refusing symlink: {rel_posix_path or path.name}")
    resolved = path.resolve(strict=False)
    if resolved != root and root not in resolved.parents:
        raise LocalDocError("path escapes the docs mount")

    rel = rel_posix_path or resolved.relative_to(root).as_posix()
    ext = posixpath.splitext(rel)[1].lower()
    allowed_exts = SUPPORTED_EXTENSIONS if extensions is None else extensions
    content_type = allowed_exts.get(ext)
    if content_type is None:
        supported = ", ".join(sorted(allowed_exts))
        raise LocalDocError(f"unsupported file type '{ext or '(none)'}'; supported: {supported}")

    try:
        fd = _open_nofollow_relative(root, rel)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise LocalDocError(f"refusing symlink: {rel}") from None
        raise LocalDocError(f"cannot open {rel}: {exc.strerror or type(exc).__name__}") from None

    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise LocalDocError(f"not a regular file: {rel}")
        if st.st_size > max_bytes:
            raise LocalDocError(f"file exceeds {max_bytes:,} byte limit: {rel}")
        with os.fdopen(fd, "rb", closefd=False) as fh:
            data = fh.read(max_bytes + 1)
    finally:
        os.close(fd)

    if len(data) > max_bytes:
        raise LocalDocError(f"file exceeds {max_bytes:,} byte limit: {rel}")
    if b"\x00" in data:
        raise LocalDocError(f"binary file rejected: {rel}")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise LocalDocError(f"file is not valid UTF-8: {rel}") from None
    if not text.strip():
        raise LocalDocError(f"file is empty: {rel}")

    title = _title_from_text(text, ext, rel)
    return title, content_type, text


def iter_local_files(
    dir_path: Path,
    docs_root: Path,
    *,
    recursive: bool = True,
    max_files: int = 100,
    max_scan_entries: int = MAX_SCAN_ENTRIES,
) -> tuple[list[tuple[Path, str]], int]:
    """List supported regular files under `dir_path`, sorted by relative POSIX path.

    Skips symlinks, non-regular files (FIFOs/devices), hidden dotfiles/dotdirs, and unsupported
    extensions. Enforces ``max_scan_entries`` while walking so huge trees cannot exhaust memory.
    Returns ``(selected_files, skipped_over_limit)``.
    """
    if max_files < 0:
        raise LocalDocError("max_files must be >= 0")
    root = _validated_root(docs_root)
    found: list[tuple[Path, str]] = []
    scanned = 0

    def _on_walk_error(exc: OSError) -> None:
        log.warning("skipping unreadable directory under docs mount: %s", exc.strerror or type(exc).__name__)

    try:
        if recursive:
            for cur_root, dirnames, filenames in os.walk(str(dir_path), followlinks=False, onerror=_on_walk_error):
                cur = Path(cur_root)
                dirnames[:] = sorted(
                    d for d in dirnames if not d.startswith(".") and not (cur / d).is_symlink()
                )
                for fname in sorted(filenames):
                    scanned += 1
                    if scanned > max_scan_entries:
                        raise LocalDocError(
                            f"directory scan exceeded {max_scan_entries:,} entries; pass a narrower path"
                        )
                    if fname.startswith("."):
                        continue
                    fp = cur / fname
                    try:
                        st = fp.lstat()
                    except OSError:
                        continue
                    if not stat.S_ISREG(st.st_mode):
                        continue
                    if fp.suffix.lower() not in SUPPORTED_EXTENSIONS:
                        continue
                    resolved = fp.resolve(strict=False)
                    if resolved == root or root not in resolved.parents:
                        continue
                    found.append((resolved, resolved.relative_to(root).as_posix()))
        else:
            with os.scandir(dir_path) as it:
                entries = sorted(it, key=lambda e: e.name)
            for entry in entries:
                scanned += 1
                if scanned > max_scan_entries:
                    raise LocalDocError(
                        f"directory scan exceeded {max_scan_entries:,} entries; pass a narrower path"
                    )
                if entry.name.startswith("."):
                    continue
                try:
                    if entry.is_symlink() or not entry.is_file(follow_symlinks=False):
                        continue
                except OSError:
                    continue
                fp = Path(entry.path)
                if fp.suffix.lower() not in SUPPORTED_EXTENSIONS:
                    continue
                resolved = fp.resolve(strict=False)
                if resolved == root or root not in resolved.parents:
                    continue
                found.append((resolved, resolved.relative_to(root).as_posix()))
    except OSError as exc:
        raise LocalDocError(f"cannot scan directory: {exc.strerror or type(exc).__name__}") from None

    found.sort(key=lambda item: item[1])
    if len(found) <= max_files:
        return found, 0
    return found[:max_files], len(found) - max_files
