"""Read-only repository and git-history ingestion helpers.

Operates strictly inside `MEMD_DOCS_DIR` (reusing `local_docs` containment and
`O_NOFOLLOW | O_NONBLOCK` file reading). Never exposes host paths or author emails.
"""

from __future__ import annotations

import logging
import os
import posixpath
import re
import selectors
import shutil
import stat
import subprocess
import time
from pathlib import Path

from . import local_docs

log = logging.getLogger(__name__)

DOC_EXTENSIONS: dict[str, str] = dict(local_docs.SUPPORTED_EXTENSIONS)
CODE_EXTENSIONS: dict[str, str] = {
    ".py": "text/x-python",
    ".js": "text/javascript",
    ".ts": "text/typescript",
    ".tsx": "text/typescript",
    ".jsx": "text/javascript",
    ".go": "text/x-go",
    ".rs": "text/x-rust",
    ".java": "text/x-java",
    ".kt": "text/x-kotlin",
    ".c": "text/x-c",
    ".h": "text/x-c",
    ".cpp": "text/x-c++",
    ".hpp": "text/x-c++",
    ".rb": "text/x-ruby",
    ".sh": "text/x-shellscript",
    ".yaml": "text/yaml",
    ".yml": "text/yaml",
    ".toml": "text/toml",
    ".json": "application/json",
    ".sql": "text/sql",
    ".tf": "text/plain",
    ".hcl": "text/plain",
}

IGNORED_DIRS: frozenset[str] = frozenset({
    "node_modules",
    "__pycache__",
    "venv",
    "dist",
    "build",
    "target",
    "vendor",
    "coverage",
    "htmlcov",
})
IGNORED_FILENAMES: frozenset[str] = frozenset({
    "package-lock.json",
    "pnpm-lock.yaml",
    "yarn.lock",
    "poetry.lock",
    "cargo.lock",
    "pipfile.lock",
    "composer.lock",
    "gemfile.lock",
})
IGNORED_SUFFIXES: tuple[str, ...] = (
    ".lock",
    ".pem",
    ".key",
    ".p12",
    ".pfx",
    ".crt",
    ".der",
    ".jks",
    ".keystore",
    ".env",
)
SENSITIVE_PREFIXES: tuple[str, ...] = (
    "id_rsa",
    "id_ed25519",
    "id_ecdsa",
    "id_dsa",
)

MAX_GIT_TIMEOUT_S = 15
MAX_GIT_OUTPUT_BYTES = 5 * 1024 * 1024
MAX_GIT_STDERR_BYTES = 4096
MAX_GITIGNORE_BYTES = 65_536
MAX_GITIGNORE_RULES = 500
MAX_GITIGNORE_PATTERN_LEN = 200
MAX_COMMIT_BODY_CHARS = 400
MAX_SCAN_ENTRIES = local_docs.MAX_SCAN_ENTRIES

_HIGH_SIGNAL_NAMES: frozenset[str] = frozenset({
    "readme.md",
    "readme.rst",
    "readme.txt",
    "readme",
    "agents.md",
    "claude.md",
    "glossary.md",
    "architecture.md",
    "contributing.md",
    "security.md",
    "changelog.md",
})
_GIT_META_NAMES: tuple[str, ...] = ("config", "HEAD", "index", "objects", "refs")


class RepoIngestError(ValueError):
    """Raised when a repository path, file, or git command cannot be safely read."""


def to_repo_uri(repo_rel: str, item_rel: str) -> str:
    """Canonical URI for a repository file or git-history summary (never exposes host paths)."""
    if repo_rel:
        return f"repo://{repo_rel}/{item_rel}"
    return f"repo://{item_rel}"


def _repo_label(repo_rel: str) -> str:
    return posixpath.basename(repo_rel) if repo_rel else "repo"


def _supported_extensions(include_code: bool) -> dict[str, str]:
    if not include_code:
        return DOC_EXTENSIONS
    return {**DOC_EXTENSIONS, **CODE_EXTENSIONS}


def _is_ignored_rel(rel_posix: str) -> bool:
    parts = [p for p in rel_posix.split("/") if p]
    if not parts:
        return True
    if any(p.startswith(".") for p in parts):
        return True
    if any(p.lower() in IGNORED_DIRS for p in parts[:-1]):
        return True
    name_low = parts[-1].lower()
    if name_low in IGNORED_FILENAMES:
        return True
    if name_low.startswith(SENSITIVE_PREFIXES):
        return True
    if name_low.endswith(IGNORED_SUFFIXES) or ".env." in name_low:
        return True
    if "secret" in name_low or "credential" in name_low:
        return True
    return False


def _file_priority(rel_in_repo: str) -> tuple[int, str]:
    low = rel_in_repo.lower()
    parts = low.split("/")
    if len(parts) == 1 and parts[0] in _HIGH_SIGNAL_NAMES:
        return (0, low)
    if "/adr/" in f"/{low}" or low.startswith("adr/"):
        return (1, low)
    if parts[0] == "docs":
        return (2, low)
    ext = posixpath.splitext(low)[1]
    if ext in DOC_EXTENSIONS:
        return (3, low)
    return (4, low)


def _git_env() -> dict[str, str]:
    return {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": os.environ.get("HOME", "/tmp"),
        "LC_ALL": "C.UTF-8",
        "GIT_OPTIONAL_LOCKS": "0",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_ALLOW_PROTOCOL": "",
    }


def _run_git(repo_dir: Path, args: list[str], *, max_bytes: int = MAX_GIT_OUTPUT_BYTES) -> tuple[bytes, bool]:
    """Run a hardened read-only git command with bounded stdout/stderr streaming.

    Returns ``(stdout_bytes, truncated)``. Never includes raw stderr paths in raised errors.
    """
    git_bin = shutil.which("git")
    if not git_bin:
        raise RepoIngestError("git binary is not installed in this environment")
    cmd = [
        git_bin,
        "-C",
        str(repo_dir),
        "-c",
        f"core.worktree={repo_dir}",
        "-c",
        "core.fsmonitor=false",
        "-c",
        "core.hooksPath=/dev/null",
        "-c",
        "core.excludesFile=/dev/null",
        "-c",
        "core.attributesFile=/dev/null",
        "-c",
        "core.alternateRefsCommand=",
        "-c",
        "diff.external=",
        "-c",
        "log.showSignature=false",
        "-c",
        "gpg.program=/bin/false",
        "-c",
        f"safe.directory={repo_dir}",
        "--no-pager",
        *args,
    ]
    try:
        proc = subprocess.Popen(
            cmd,
            env=_git_env(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
    except OSError as exc:
        raise RepoIngestError(f"git failed to execute: {exc.strerror or type(exc).__name__}") from None

    assert proc.stdout is not None and proc.stderr is not None
    sel = selectors.DefaultSelector()
    sel.register(proc.stdout, selectors.EVENT_READ, data="out")
    sel.register(proc.stderr, selectors.EVENT_READ, data="err")
    out_buf = bytearray()
    err_buf = bytearray()
    truncated = False
    deadline = time.monotonic() + MAX_GIT_TIMEOUT_S

    try:
        while sel.get_map():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                proc.kill()
                proc.wait(timeout=2)
                raise RepoIngestError(f"git command timed out after {MAX_GIT_TIMEOUT_S}s")
            events = sel.select(timeout=remaining)
            if not events:
                proc.kill()
                proc.wait(timeout=2)
                raise RepoIngestError(f"git command timed out after {MAX_GIT_TIMEOUT_S}s")
            for key, _ in events:
                chunk = os.read(key.fileobj.fileno(), 8192)
                if not chunk:
                    sel.unregister(key.fileobj)
                    continue
                if key.data == "out":
                    need = (max_bytes + 1) - len(out_buf)
                    if need > 0:
                        out_buf.extend(chunk[:need])
                    if len(out_buf) > max_bytes:
                        truncated = True
                        del out_buf[max_bytes:]
                        proc.kill()
                        proc.wait(timeout=2)
                        return bytes(out_buf), True
                else:
                    need = MAX_GIT_STDERR_BYTES - len(err_buf)
                    if need > 0:
                        err_buf.extend(chunk[:need])
        rc = proc.wait(timeout=max(0.5, deadline - time.monotonic()))
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=2)
        raise RepoIngestError(f"git command timed out after {MAX_GIT_TIMEOUT_S}s") from None
    finally:
        sel.close()
        proc.stdout.close()
        proc.stderr.close()

    if rc != 0:
        err_line = err_buf.decode("utf-8", errors="replace").strip().splitlines()
        log.warning("git command failed (rc=%s): %s", rc, err_line[0][:200] if err_line else "no stderr")
        raise RepoIngestError(f"git command failed (exit status {rc})")
    return bytes(out_buf), truncated


def _is_git_repo(repo_dir: Path) -> bool:
    """Return True only when `<repo_dir>/.git` is a real directory with no symlinked metadata."""
    git_dir = repo_dir / ".git"
    try:
        st = git_dir.lstat()
    except OSError:
        return False
    if not stat.S_ISDIR(st.st_mode):
        return False
    for name in _GIT_META_NAMES:
        entry = git_dir / name
        try:
            est = entry.lstat()
        except OSError:
            continue
        if stat.S_ISLNK(est.st_mode):
            return False
    return True


def _glob_to_regex(pattern: str) -> re.Pattern[str] | None:
    """Translate a simple gitignore glob to a segment-aware regex."""
    if not pattern or len(pattern) > MAX_GITIGNORE_PATTERN_LEN:
        return None
    if pattern.count("*") > 8:
        return None
    out: list[str] = []
    i = 0
    n = len(pattern)
    while i < n:
        ch = pattern[i]
        if ch == "*":
            if i + 1 < n and pattern[i + 1] == "*":
                out.append(".*")
                i += 2
            else:
                out.append("[^/]*")
                i += 1
        elif ch == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(ch))
            i += 1
    try:
        return re.compile("^" + "".join(out) + "$")
    except re.error:
        return None


def _load_root_gitignore(repo_dir: Path) -> list[tuple[bool, bool, bool, re.Pattern[str]]]:
    """Safely read `<repo_dir>/.gitignore` via `O_NOFOLLOW | O_NONBLOCK` (fallback when git is absent)."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(str(repo_dir / ".gitignore"), flags)
    except OSError:
        return []
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return []
        with os.fdopen(fd, "rb", closefd=False) as fh:
            data = fh.read(MAX_GITIGNORE_BYTES + 1)
    finally:
        os.close(fd)

    truncated = len(data) > MAX_GITIGNORE_BYTES
    if truncated:
        data = data[:MAX_GITIGNORE_BYTES]
    text = data.decode("utf-8", errors="replace")
    lines = text.splitlines()
    if truncated and lines:
        lines = lines[:-1]

    rules: list[tuple[bool, bool, bool, re.Pattern[str]]] = []
    for raw_line in lines:
        if len(rules) >= MAX_GITIGNORE_RULES:
            break
        s = raw_line.strip()
        if not s or s.startswith("#"):
            continue
        neg = s.startswith("!")
        if neg:
            s = s[1:].strip()
        dir_only = s.endswith("/")
        s = s.rstrip("/")
        anchored = s.startswith("/")
        s = s.lstrip("/")
        if not s:
            continue
        rx = _glob_to_regex(s)
        if rx is None:
            continue
        has_slash = "/" in s
        rules.append((neg, dir_only, anchored or has_slash, rx))
    return rules


def _matches_gitignore(rel_in_repo: str, rules: list[tuple[bool, bool, bool, re.Pattern[str]]]) -> bool:
    parts = rel_in_repo.split("/")
    dir_parts = parts[:-1]
    ignored = False
    ignored_parent = False
    for neg, dir_only, full_path, rx in rules:
        if neg and ignored_parent:
            continue
        if dir_only:
            matched = any(rx.match(seg) for seg in dir_parts) if not full_path else any(
                rx.match("/".join(dir_parts[: i + 1])) for i in range(len(dir_parts))
            )
            if matched:
                ignored = not neg
                if not neg:
                    ignored_parent = True
            continue
        if full_path:
            matched = bool(rx.match(rel_in_repo))
            if not matched:
                for i in range(len(dir_parts)):
                    if rx.match("/".join(dir_parts[: i + 1])):
                        matched = True
                        if not neg:
                            ignored_parent = True
                        break
        else:
            matched = any(rx.match(seg) for seg in parts)
            if matched and not neg and any(rx.match(seg) for seg in dir_parts):
                ignored_parent = True
        if matched:
            ignored = not neg
    return ignored


def _has_symlink_component(base: Path, parts: list[str]) -> bool:
    cur = base
    for part in parts:
        cur = cur / part
        try:
            st = cur.lstat()
        except OSError:
            return True
        if stat.S_ISLNK(st.st_mode):
            return True
    return False


def discover_repo_files(
    repo_dir: Path,
    docs_root: Path,
    *,
    include_code: bool = False,
    max_files: int = 100,
    max_scan_entries: int = MAX_SCAN_ENTRIES,
) -> tuple[list[tuple[Path, str, str]], int]:
    """Discover safe, non-ignored files in `repo_dir` under `docs_root`.

    Returns ``(selected, skipped_over_limit)`` where each item is
    ``(resolved_path, rel_to_docs_root, rel_to_repo_dir)``, prioritized with
    high-signal docs first (README, AGENTS, GLOSSARY, ADRs, docs/*).
    """
    if max_files < 0:
        raise RepoIngestError("max_files must be >= 0")
    root = local_docs._validated_root(docs_root)
    repo_resolved = repo_dir.resolve(strict=False)
    if repo_resolved != root and root not in repo_resolved.parents:
        raise RepoIngestError("path escapes the docs mount")
    exts = _supported_extensions(include_code)
    candidates: list[tuple[Path, str, str]] = []
    seen_rel: set[str] = set()

    raw_rel_paths: list[str] | None = None
    if _is_git_repo(repo_dir):
        try:
            out, truncated = _run_git(repo_dir, ["ls-files", "-z", "--cached", "--others", "--exclude-standard"])
            if truncated:
                raise RepoIngestError("repository file listing exceeded size limit; pass a narrower path")
            raw_rel_paths = []
            for item in out.split(b"\x00"):
                if not item:
                    continue
                try:
                    raw_rel_paths.append(item.decode("utf-8"))
                except UnicodeDecodeError:
                    continue
        except RepoIngestError as exc:
            if "exceeded size limit" in str(exc):
                raise
            raw_rel_paths = None

    if raw_rel_paths is not None:
        scanned = 0
        for rel_in_repo in raw_rel_paths:
            try:
                parts, _ = local_docs._parse_relative_parts(rel_in_repo)
            except local_docs.LocalDocError:
                continue
            if not parts:
                continue
            canon_rel = posixpath.join(*parts)
            if _is_ignored_rel(canon_rel):
                continue
            ext = posixpath.splitext(canon_rel)[1].lower()
            if ext not in exts:
                continue
            scanned += 1
            if scanned > max_scan_entries:
                raise RepoIngestError(
                    f"repository scan exceeded {max_scan_entries:,} entries; pass a narrower path"
                )
            if _has_symlink_component(repo_resolved, parts):
                continue
            fp = repo_resolved.joinpath(*parts)
            try:
                st = fp.lstat()
            except OSError:
                continue
            if not stat.S_ISREG(st.st_mode):
                continue
            resolved = fp.resolve(strict=False)
            if resolved == repo_resolved or repo_resolved not in resolved.parents:
                continue
            if resolved == root or root not in resolved.parents:
                continue
            rel_to_root = resolved.relative_to(root).as_posix()
            if rel_to_root in seen_rel:
                continue
            seen_rel.add(rel_to_root)
            candidates.append((resolved, rel_to_root, canon_rel))
    else:
        rules = _load_root_gitignore(repo_resolved)
        scanned = 0
        try:
            for cur_root, dirnames, filenames in os.walk(str(repo_resolved), followlinks=False):
                cur = Path(cur_root)
                dirnames[:] = sorted(
                    d
                    for d in dirnames
                    if not d.startswith(".")
                    and d.lower() not in IGNORED_DIRS
                    and not (cur / d).is_symlink()
                )
                for fname in sorted(filenames):
                    scanned += 1
                    if scanned > max_scan_entries:
                        raise RepoIngestError(
                            f"repository scan exceeded {max_scan_entries:,} entries; pass a narrower path"
                        )
                    fp = cur / fname
                    rel_in_repo = fp.relative_to(repo_resolved).as_posix()
                    if _is_ignored_rel(rel_in_repo):
                        continue
                    if rules and _matches_gitignore(rel_in_repo, rules):
                        continue
                    ext = fp.suffix.lower()
                    if ext not in exts:
                        continue
                    try:
                        st = fp.lstat()
                    except OSError:
                        continue
                    if not stat.S_ISREG(st.st_mode):
                        continue
                    resolved = fp.resolve(strict=False)
                    if resolved == repo_resolved or repo_resolved not in resolved.parents:
                        continue
                    if resolved == root or root not in resolved.parents:
                        continue
                    rel_to_root = resolved.relative_to(root).as_posix()
                    if rel_to_root in seen_rel:
                        continue
                    seen_rel.add(rel_to_root)
                    candidates.append((resolved, rel_to_root, rel_in_repo))
        except OSError as exc:
            raise RepoIngestError(f"cannot scan repository: {exc.strerror or type(exc).__name__}") from None

    candidates.sort(key=lambda item: _file_priority(item[2]))
    if len(candidates) <= max_files:
        return candidates, 0
    return candidates[:max_files], len(candidates) - max_files


def read_repo_file(
    file_path: Path,
    docs_root: Path,
    max_bytes: int,
    *,
    rel_to_root: str,
    include_code: bool = False,
) -> tuple[str, str, str]:
    """Safely read a regular UTF-8 repository file via `local_docs.read_local_file`."""
    try:
        return local_docs.read_local_file(
            file_path,
            docs_root,
            max_bytes,
            rel_posix_path=rel_to_root,
            extensions=_supported_extensions(include_code),
        )
    except local_docs.LocalDocError as exc:
        raise RepoIngestError(str(exc)) from None


def read_git_history(
    repo_dir: Path,
    repo_rel: str,
    *,
    max_commits: int = 50,
    max_bytes: int = 200_000,
) -> tuple[str, str, str, int]:
    """Extract a privacy-safe Markdown summary of recent git commits (no author emails).

    Returns ``(head_sha, title, markdown_text, commit_count)``.
    """
    if not _is_git_repo(repo_dir):
        raise RepoIngestError("directory is not a git repository")
    n = max(1, min(int(max_commits), 500))
    head_bytes, _ = _run_git(repo_dir, ["rev-parse", "--short", "HEAD"], max_bytes=128)
    head = head_bytes.decode("utf-8", errors="replace").strip()
    fmt = "%h%x1f%ad%x1f%an%x1f%s%x1f%b%x1e"
    raw_bytes, truncated = _run_git(
        repo_dir,
        [
            "log",
            f"-n{n}",
            "--date=short",
            "--no-merges",
            "--no-ext-diff",
            "--no-textconv",
            "--no-show-signature",
            f"--format={fmt}",
        ],
        max_bytes=max_bytes,
    )
    records = raw_bytes.split(b"\x1e")
    if truncated and records:
        records = records[:-1]

    label = _repo_label(repo_rel)
    header = [f"# Git History: {label}", "", f"HEAD: `{head}`", ""]
    lines: list[str] = list(header)
    used_bytes = len("\n".join(header).encode("utf-8"))
    count = 0
    for raw_rec in records:
        rec = raw_rec.decode("utf-8", errors="replace").strip()
        if not rec:
            continue
        fields = rec.split("\x1f")
        if len(fields) < 4:
            continue
        short_sha, date_s, author, subject = fields[0].strip(), fields[1].strip(), fields[2].strip(), fields[3].strip()
        body = fields[4].strip() if len(fields) > 4 else ""
        if not short_sha or not subject:
            continue
        entry = [f"- {date_s} `{short_sha}` **{subject}** ({author})"]
        if body:
            trimmed = " ".join(body.splitlines())[:MAX_COMMIT_BODY_CHARS]
            entry.append(f"  {trimmed}")
        entry_bytes = sum(len(line.encode("utf-8")) + 1 for line in entry)
        if used_bytes + entry_bytes > max_bytes:
            break
        lines.extend(entry)
        used_bytes += entry_bytes
        count += 1

    if count == 0:
        raise RepoIngestError("no non-merge commits found in git history")

    return head, f"Git History: {label} ({head})", "\n".join(lines), count
