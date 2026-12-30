"""Secret detection: refuse secrets in memories, redact them in ingested documents."""

from __future__ import annotations

import re

# (kind, pattern). Patterns aim at real credential shapes, not prose that
# merely mentions passwords.
_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("private-key", re.compile(r"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY(?: BLOCK)?-----[\s\S]*?(?:-----END (?:[A-Z0-9]+ )*PRIVATE KEY(?: BLOCK)?-----|\Z)")),
    ("aws-access-key-id", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("aws-secret-access-key", re.compile(r"(?i)aws_?secret_?access_?key\s*[:=]\s*['\"]?[A-Za-z0-9/+=]{40}")),
    ("github-token", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{60,})\b")),
    ("slack-token", re.compile(r"\bxox[abposr]-[A-Za-z0-9-]{10,}")),
    ("slack-webhook", re.compile(r"https://hooks\.slack\.com/services/T[A-Za-z0-9]+/B[A-Za-z0-9]+/[A-Za-z0-9]+")),
    ("vault-token", re.compile(r"\bhv[sbr]\.[A-Za-z0-9_-]{24,}")),
    ("jwt", re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}")),
    ("bearer-token", re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/-]{24,}=*")),
    ("anthropic-key", re.compile(r"\bsk-ant-[A-Za-z0-9_-]{20,}")),
    ("openai-key", re.compile(r"\bsk-(?!ant-)(?:proj-|svcacct-)?[A-Za-z0-9_-]{32,}")),
    (
        "password-assignment",
        re.compile(
            r"(?i)\b(?:[A-Za-z0-9_.-]*[_-])?"
            r"(?:password|passwd|pwd|secret|api[_-]?key|api[_-]?token|access[_-]?token|auth[_-]?token|client[_-]?secret)"
            r"\s*[:=]\s*['\"]?(?![<{$])[^\s'\"<>]{8,}"
        ),
    ),
]


def find(text: str) -> list[str]:
    """Return the kinds of secret found in `text` (empty when clean)."""
    return sorted({kind for kind, pat in _PATTERNS if pat.search(text)})


def redact(text: str) -> tuple[str, int]:
    """Replace every secret with `[REDACTED:<kind>]`; return the new text and the count."""
    count = 0
    for kind, pat in _PATTERNS:
        text, n = pat.subn(f"[REDACTED:{kind}]", text)
        count += n
    return text, count
