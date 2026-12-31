"""
title: memd Memory Filter (Read/Recall)
author: memd (context-vault)
description: Injects <memd-context> and <memd-recall> per turn (configurable) from memd's /api/rpc. Strictly read/recall, fail-open, with per-model and chat-tag scope overrides.
version: 0.1.3
requirements: pydantic
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import os
import re
import stat
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from pydantic import BaseModel, Field

log = logging.getLogger("memd.openwebui")

MIN_PROMPT_CHARS = 15
PROMPT_MAX_CHARS = 2000
MAX_TOKEN_BYTES = 4096
MAX_RESPONSE_BYTES = 256 * 1024
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_HOST_LABEL_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?$")
_PROJECT_KEY_RE = re.compile(r"^[A-Za-z0-9._-]{1,200}$")
_CLIENT_SLUG_RE = re.compile(r"[^a-z0-9._-]+")
_TAG_SCOPE_PREFIX = "memd:scope:"
_TAG_PROJECT_PREFIX = "memd:"
_CONTEXT_MARKER = "<memd-context>"
_RECALL_MARKER = "<memd-recall>"


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.URLError(f"unexpected HTTP {code} redirect (redirects are disabled)")


def _build_opener() -> urllib.request.OpenerDirector:
    """HTTP(S)-only opener: no proxy inheritance, no file:// handler, no redirects."""
    opener = urllib.request.OpenerDirector()
    for handler in (
        urllib.request.ProxyHandler({}),
        urllib.request.HTTPHandler(),
        urllib.request.HTTPSHandler(),
        _NoRedirectHandler(),
        urllib.request.HTTPErrorProcessor(),
        urllib.request.HTTPDefaultErrorHandler(),
    ):
        opener.add_handler(handler)
    return opener


_OPENER = _build_opener()


def _validate_host_token(raw: str) -> str:
    """Validate and normalize a single hostname or IP literal (no scheme, port, or wildcards)."""
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in raw):
        raise ValueError("allowed_rpc_hosts must not contain control characters")
    host = raw.strip().removesuffix(".").lower()
    if not host:
        return ""
    if host.startswith("[") and host.endswith("]"):
        try:
            return ipaddress.IPv6Address(host[1:-1]).compressed
        except ValueError:
            raise ValueError(f"invalid IPv6 literal in allowed_rpc_hosts: {raw.strip()!r}") from None
    try:
        return ipaddress.ip_address(host).compressed
    except ValueError:
        pass
    labels = host.split(".")
    if any(not _HOST_LABEL_RE.fullmatch(lbl) for lbl in labels):
        raise ValueError(f"invalid allowed_rpc_hosts entry {raw.strip()!r}")
    return host


def parse_allowed_hosts(raw: str) -> frozenset[str]:
    """Parse comma-separated non-loopback hostnames explicitly permitted for RPC calls."""
    hosts: set[str] = set()
    for part in raw.split(","):
        norm = _validate_host_token(part)
        if norm:
            hosts.add(norm)
    return frozenset(hosts)


def validate_rpc_url(raw: str, allowed_hosts: frozenset[str] = frozenset()) -> str:
    """Require an http(s) URL targeting loopback or an explicitly allowlisted host.

    Rejects embedded credentials, control characters, invalid ports, and non-HTTP(S) schemes.
    """
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in raw):
        raise ValueError("rpc_url must not contain control characters")
    parts = urllib.parse.urlsplit(raw)
    host = (parts.hostname or "").removesuffix(".").lower()
    if parts.scheme not in ("http", "https") or not parts.netloc or not host:
        raise ValueError("invalid rpc_url (expected http:// or https:// URL)")
    if parts.username is not None or parts.password is not None:
        raise ValueError("rpc_url must not contain embedded credentials")
    try:
        port = parts.port
    except ValueError:
        raise ValueError("rpc_url has an invalid port") from None
    if port is not None and not (1 <= port <= 65535):
        raise ValueError("rpc_url port must be between 1 and 65535")
    if host not in _LOOPBACK_HOSTS and host not in allowed_hosts:
        raise ValueError(f"refusing rpc_url host {host!r} (not loopback or in allowed_rpc_hosts)")
    return raw


def normalize_scope(raw: str | None) -> str | None:
    """Validate and normalize a memd scope ('global' or 'project:<key>')."""
    if not raw or not isinstance(raw, str):
        return None
    val = raw.strip()
    if not val:
        return None
    if val.lower() == "global":
        return "global"
    if val.lower().startswith("project:"):
        key = val.split(":", 1)[1].strip()
        if _PROJECT_KEY_RE.fullmatch(key):
            return f"project:{key}"
    return None


def scope_to_project_key(scope: str) -> str | None:
    """Convert a validated scope string into the project_key arg for hook_* RPC ops."""
    if scope == "global":
        return None
    if scope.startswith("project:"):
        return scope.split(":", 1)[1]
    return None


def _parse_tag_override(raw_tag: Any) -> str | None:
    """Extract a scope override from a tag string or dict ({'name': ...})."""
    if isinstance(raw_tag, dict):
        tag = raw_tag.get("name") or raw_tag.get("id") or ""
    elif isinstance(raw_tag, str):
        tag = raw_tag
    else:
        return None
    tag = tag.strip()
    lower = tag.lower()
    if lower.startswith(_TAG_SCOPE_PREFIX):
        return normalize_scope(tag[len(_TAG_SCOPE_PREFIX) :])
    if lower.startswith(_TAG_PROJECT_PREFIX):
        candidate = tag[len(_TAG_PROJECT_PREFIX) :].strip()
        normalized = normalize_scope(candidate)
        if normalized is not None:
            return normalized
        if _PROJECT_KEY_RE.fullmatch(candidate):
            return f"project:{candidate}"
    return None


def _extract_tags(container: Any) -> list[Any]:
    if not isinstance(container, dict):
        return []
    tags = container.get("tags")
    if isinstance(tags, list):
        return tags
    return []


def parse_model_scopes(raw: str) -> dict[str, str]:
    """Parse per-model scope overrides from JSON object or 'model=scope' pairs."""
    text = (raw or "").strip()
    if not text:
        return {}
    mapping: dict[str, str] = {}
    if text.startswith("{"):
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError:
            log.warning("memd filter: invalid JSON in model_scopes valve; ignoring")
            return {}
        if not isinstance(parsed, dict):
            log.warning("memd filter: model_scopes JSON must be an object; ignoring")
            return {}
        for k, v in parsed.items():
            if not isinstance(k, str):
                continue
            scope = normalize_scope(v if isinstance(v, str) else None)
            if scope:
                mapping[k.strip()] = scope
            else:
                log.warning("memd filter: ignoring invalid scope for model %r", k.strip())
        return mapping

    for item in re.split(r"[,;\n]+", text):
        entry = item.strip()
        if not entry:
            continue
        if "=" not in entry:
            log.warning("memd filter: ignoring malformed model_scopes entry (expected model=scope)")
            continue
        model_id, scope_raw = entry.split("=", 1)
        model_id = model_id.strip()
        scope = normalize_scope(scope_raw)
        if model_id and scope:
            mapping[model_id] = scope
        else:
            log.warning("memd filter: ignoring invalid model_scopes entry for %r", model_id)
    return mapping


def resolve_scope(
    body: dict[str, Any],
    metadata: dict[str, Any] | None,
    *,
    default_scope: str = "global",
    model_scopes_raw: str = "",
) -> str:
    """Resolve memd scope: chat tags > model_scopes valve > model meta tags > default_scope."""
    meta = metadata if isinstance(metadata, dict) else {}
    body_meta = body.get("metadata") if isinstance(body.get("metadata"), dict) else {}

    # 1. Chat-level tags (check both __metadata__ and body.metadata)
    for tag in (*_extract_tags(meta), *_extract_tags(body_meta)):
        override = _parse_tag_override(tag)
        if override:
            return override

    # 2. Per-model mapping from Valve
    model_id = body.get("model") if isinstance(body.get("model"), str) else ""
    if model_id:
        model_map = parse_model_scopes(model_scopes_raw)
        if model_id in model_map:
            return model_map[model_id]
        lower_map = {k.lower(): v for k, v in model_map.items()}
        if model_id.lower() in lower_map:
            return lower_map[model_id.lower()]

    # 3. Model metadata tags (e.g. Open WebUI Workspace -> Models -> Tags)
    for container in (meta.get("model"), body_meta.get("model")):
        if not isinstance(container, dict):
            continue
        info = container.get("info") if isinstance(container.get("info"), dict) else {}
        info_meta = info.get("meta") if isinstance(info.get("meta"), dict) else {}
        for tag in (*_extract_tags(info_meta), *_extract_tags(container)):
            override = _parse_tag_override(tag)
            if override:
                return override

    norm_default = normalize_scope(default_scope)
    if norm_default:
        return norm_default
    if (default_scope or "").strip():
        log.warning("memd filter: invalid default_scope %r; falling back to 'global'", default_scope)
    return "global"


def extract_text(content: Any) -> str:
    """Extract plain text from string or multimodal OpenAI message content."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, dict) and item.get("type") == "text" and isinstance(item.get("text"), str):
                parts.append(item["text"])
            elif isinstance(item, str):
                parts.append(item)
        return "\n".join(parts)
    return ""


def _sanitize_client_name(raw: str) -> str:
    slug = _CLIENT_SLUG_RE.sub("-", (raw or "").strip().lower()).strip("-")
    return (slug or "open-webui")[:64]


def _validate_token(token: str) -> str:
    """Reject tokens with embedded whitespace or control characters."""
    cleaned = token.strip()
    if not cleaned:
        return ""
    if any(ord(ch) <= 0x20 or ord(ch) == 0x7F for ch in cleaned):
        return ""
    return cleaned


def _read_token_file(path_str: str) -> str:
    """Read a regular, non-symlink token file capped at MAX_TOKEN_BYTES."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    fd = os.open(path_str, flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return ""
        if st.st_size > MAX_TOKEN_BYTES:
            return ""
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, MAX_TOKEN_BYTES + 1 - total)
            if not chunk:
                break
            total += len(chunk)
            if total > MAX_TOKEN_BYTES:
                return ""
            chunks.append(chunk)
    finally:
        os.close(fd)
    return _validate_token(b"".join(chunks).decode("utf-8"))


def _inject_system_block(messages: list[dict[str, Any]], block: str) -> None:
    """Insert recalled memd data after existing leading system messages.

    Avoids placing retrieved context ahead of the model's primary system prompt
    and skips duplicate markers already present in the message list.
    """
    if not block:
        return
    present_markers = {m for m in (_CONTEXT_MARKER, _RECALL_MARKER) if m in block}
    for msg in messages:
        if isinstance(msg, dict) and msg.get("role") == "system":
            existing = extract_text(msg.get("content"))
            if block in existing or any(m in existing for m in present_markers):
                return
    insert_at = 0
    while insert_at < len(messages) and isinstance(messages[insert_at], dict) and messages[insert_at].get("role") == "system":
        insert_at += 1
    messages.insert(insert_at, {"role": "system", "content": block})


def _filter_new_blocks(messages: list[dict[str, Any]], blocks: list[str]) -> list[str]:
    """Drop only individual blocks whose marker is already present in system messages."""
    existing_system = "\n".join(
        extract_text(msg.get("content"))
        for msg in messages
        if isinstance(msg, dict) and msg.get("role") == "system"
    )
    kept: list[str] = []
    for block in blocks:
        markers = [m for m in (_CONTEXT_MARKER, _RECALL_MARKER) if m in block]
        if block in existing_system or (markers and any(m in existing_system for m in markers)):
            continue
        kept.append(block)
    return kept


class Filter:
    class Valves(BaseModel):
        enabled: bool = Field(
            default=True,
            description="Enable automatic memd context and recall injection (strictly read-only).",
        )
        rpc_url: str = Field(
            default="http://memd-internal:7811/api/rpc",
            description=(
                "memd /api/rpc endpoint. Use http://memd-internal:7811/api/rpc on a dedicated internal "
                "Docker network (preferred) or http://127.0.0.1:7811/api/rpc for host networking. "
                "Use https:// over any routed network."
            ),
        )
        allowed_rpc_hosts: str = Field(
            default="memd-internal",
            description=(
                "Comma-separated non-loopback hostnames permitted for rpc_url "
                "(loopback 127.0.0.1/localhost/::1 is always allowed)."
            ),
        )
        api_token: str = Field(
            default="",
            description=(
                "Bearer token for memd. Leave blank to read MEMD_API_TOKEN env var or "
                "MEMD_API_TOKEN_FILE / MEMD_TOKEN_FILE (/run/secrets/api_token, or "
                "<compose-dir>/secrets/api_token such as /opt/memd/secrets/api_token)."
            ),
        )
        token_file: str = Field(
            default="",
            description="Optional override path to a regular, non-symlink api_token file when api_token Valve is empty.",
        )
        default_scope: str = Field(
            default="global",
            description="Fallback memd scope ('global' or 'project:<key>') when no chat tag or model override matches.",
        )
        model_scopes: str = Field(
            default="",
            description=(
                "Per-model scope overrides as JSON object or 'model=scope' pairs "
                "(e.g. 'qwen3-coder=project:context-vault, llama3.2=global')."
            ),
        )
        inject_session_start: bool = Field(
            default=True,
            description="Inject <memd-context> (global/project memory index) into requests.",
        )
        session_start_every_turn: bool = Field(
            default=True,
            description=(
                "Re-inject <memd-context> on every user turn (recommended because Open WebUI "
                "filter injections are ephemeral and not saved in chat history). When false, "
                "inject only on the first user turn."
            ),
        )
        inject_prompt_recall: bool = Field(
            default=True,
            description="Inject <memd-recall> on user turns (prompts >= 15 chars, excluding '/'-prefixed commands).",
        )
        dedup_per_session: bool = Field(
            default=False,
            description=(
                "Pass chat_id as session_id to memd so recalled items are suppressed on later turns. "
                "Keep false for Open WebUI because injected system blocks are ephemeral and omitted "
                "from chat history on subsequent turns."
            ),
        )
        timeout_seconds: float = Field(
            default=3.0,
            gt=0.0,
            le=15.0,
            description="Per-request HTTP timeout in seconds.",
        )
        client_name: str = Field(
            default="open-webui",
            description="Value sent in X-Memd-Client header for advisory attribution.",
        )

    def __init__(self):
        self.valves = self.Valves()

    def _resolve_token(self) -> str:
        raw_valve = self.valves.api_token.strip()
        if raw_valve:
            token = _validate_token(raw_valve)
            if not token:
                log.warning("memd filter: api_token valve contains invalid whitespace or control characters")
            return token
        env_token = os.environ.get("MEMD_API_TOKEN", "").strip()
        if env_token:
            token = _validate_token(env_token)
            if not token:
                log.warning("memd filter: MEMD_API_TOKEN contains invalid whitespace or control characters")
            return token
        explicit_file = self.valves.token_file.strip()
        if explicit_file:
            try:
                token = _read_token_file(explicit_file)
                if token:
                    return token
                log.warning("memd filter: configured token_file is empty, invalid, or unsafe")
            except (OSError, UnicodeDecodeError) as exc:
                log.warning("memd filter: could not read configured token_file (%s)", type(exc).__name__)
            return ""
        candidates = (
            os.environ.get("MEMD_API_TOKEN_FILE", "").strip(),
            os.environ.get("MEMD_TOKEN_FILE", "").strip(),
            "/run/secrets/api_token",
            "/opt/memd/secrets/api_token",
        )
        for path_str in candidates:
            if not path_str:
                continue
            try:
                token = _read_token_file(path_str)
                if token:
                    return token
            except (OSError, UnicodeDecodeError):
                continue
        return ""

    def _rpc(self, op: str, args: dict[str, Any], *, url: str, token: str) -> Any:
        payload = json.dumps({"op": op, "args": args}).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=payload,
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
                "X-Memd-Client": _sanitize_client_name(self.valves.client_name),
            },
            method="POST",
        )
        with _OPENER.open(req, timeout=self.valves.timeout_seconds) as resp:
            raw = resp.read(MAX_RESPONSE_BYTES + 1)
        if len(raw) > MAX_RESPONSE_BYTES:
            raise ValueError("RPC response exceeded size limit")
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict) or "result" not in data:
            raise ValueError("unexpected RPC response shape")
        return data["result"]

    def _plan_inlet_ops(
        self,
        body: dict[str, Any],
        metadata: dict[str, Any] | None,
    ) -> list[tuple[str, dict[str, Any]]]:
        """Return RPC ops to run for this request, or [] when gated out."""
        if not self.valves.enabled:
            return []

        messages = body.get("messages")
        if not isinstance(messages, list) or not messages:
            return []

        user_messages = [m for m in messages if isinstance(m, dict) and m.get("role") == "user"]
        if not user_messages:
            return []

        prompt = extract_text(user_messages[-1].get("content")).strip()
        is_first_turn = len(user_messages) == 1
        want_start = (
            self.valves.inject_session_start
            and not prompt.startswith("/")
            and (self.valves.session_start_every_turn or is_first_turn)
        )
        want_recall = (
            self.valves.inject_prompt_recall
            and len(prompt) >= MIN_PROMPT_CHARS
            and not prompt.startswith("/")
        )
        if not want_start and not want_recall:
            return []

        meta = metadata if isinstance(metadata, dict) else {}
        body_meta = body.get("metadata") if isinstance(body.get("metadata"), dict) else {}
        chat_id = meta.get("chat_id") or body_meta.get("chat_id") or body.get("chat_id")
        session_id = (str(chat_id).strip() or None) if (self.valves.dedup_per_session and chat_id) else None

        scope = resolve_scope(
            body,
            meta,
            default_scope=self.valves.default_scope,
            model_scopes_raw=self.valves.model_scopes,
        )
        project_key = scope_to_project_key(scope)
        # In hooks_inbox.hook_prompt (memd/hooks_inbox.py), project_key=None with scope_unknown=False searches ALL scopes.
        # Keep explicit 'global' scope strictly global-only so project:* memories never leak.
        prompt_scope_unknown = project_key is None

        ops: list[tuple[str, dict[str, Any]]] = []
        if want_start:
            ops.append(("hook_session_start", {"project_key": project_key, "session_id": session_id}))
        if want_recall:
            ops.append(
                (
                    "hook_prompt",
                    {
                        "prompt": prompt[:PROMPT_MAX_CHARS],
                        "project_key": project_key,
                        "session_id": session_id,
                        "scope_unknown": prompt_scope_unknown,
                    },
                )
            )
        return ops

    async def _dispatch_rpc_ops(
        self,
        ops: list[tuple[str, dict[str, Any]]],
        *,
        url: str,
        token: str,
    ) -> list[str]:
        results = await asyncio.gather(
            *(asyncio.to_thread(self._rpc, op, args, url=url, token=token) for op, args in ops),
            return_exceptions=True,
        )
        blocks: list[str] = []
        for (op, _), res in zip(ops, results, strict=True):
            if isinstance(res, urllib.error.HTTPError):
                log.warning("memd filter: %s HTTP %s", op, res.code)
            elif isinstance(res, BaseException):
                log.warning("memd filter: %s failed (%s)", op, type(res).__name__)
            elif isinstance(res, str) and res.strip():
                blocks.append(res.strip())
        return blocks

    async def inlet(
        self,
        body: dict[str, Any],
        __metadata__: dict[str, Any] | None = None,
        __user__: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Inject <memd-context> / <memd-recall> after existing system messages (fail-open)."""
        ops = self._plan_inlet_ops(body, __metadata__)
        if not ops:
            return body

        try:
            allowed_hosts = parse_allowed_hosts(self.valves.allowed_rpc_hosts)
            url = validate_rpc_url(self.valves.rpc_url.strip(), allowed_hosts=allowed_hosts)
        except ValueError as exc:
            log.warning("memd filter disabled for request: %s", exc)
            return body

        token = await asyncio.to_thread(self._resolve_token)
        if not token:
            log.warning("memd filter: no API token configured; skipping recall")
            return body

        blocks = await self._dispatch_rpc_ops(ops, url=url, token=token)
        messages = body["messages"]
        new_blocks = _filter_new_blocks(messages, blocks)
        if new_blocks:
            _inject_system_block(messages, "\n\n".join(new_blocks))

        return body

    async def outlet(
        self,
        body: dict[str, Any],
        __metadata__: dict[str, Any] | None = None,
        __user__: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Strictly read/recall: pass responses through unmodified."""
        return body
