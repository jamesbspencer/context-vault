"""URL ingest helpers: the memd-fetch client and untrusted-content wrapping."""

from __future__ import annotations

import html
import re
from posixpath import dirname
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import httpx


class IngestError(Exception):
    pass


def normalize_url(url: str) -> str:
    url = url.strip()
    if len(url) > 2048:
        raise IngestError("URL is longer than 2048 characters")
    parts = urlsplit(url)
    if parts.scheme.lower() not in ("http", "https") or not parts.hostname:
        raise IngestError("only absolute http:// or https:// URLs can be ingested")
    if parts.username or parts.password:
        raise IngestError("URLs with embedded credentials are not allowed")
    scheme = parts.scheme.lower()
    netloc = parts.netloc.lower()
    # Drop the scheme's default port and fragments (which never reach the server), so the
    # same page dedupes and sub-page prefixes compare equal.
    default = {"http": ":80", "https": ":443"}[scheme]
    if netloc.endswith(default):
        netloc = netloc[: -len(default)]
    return urlunsplit((scheme, netloc, parts.path or "/", parts.query, ""))


# Links to these are never pages worth indexing; skip them without a fetch.
_NOT_A_PAGE = re.compile(
    r"\.(png|jpe?g|gif|svg|webp|avif|ico|bmp|css|js|mjs|map|json|xml|rss|atom|zip|tar|gz|tgz|bz2|xz|7z|rar|"
    r"exe|msi|dmg|pkg|deb|rpm|apk|iso|img|bin|mp3|mp4|m4a|wav|ogg|webm|mov|avi|woff2?|ttf|otf|eot)$",
    re.I,
)
# Last path segments that are web pages rather than directories: only extensions that are
# unambiguous page names. Anything else is a directory (/v2.15, /3.x, /node.js, /discord.py).
# A non-page file such as /app/page.do then has nothing below it, and ingest_url's
# "look one level up" step finds its siblings; a PDF has no links to follow anyway.
_FILE_PAGE = re.compile(r"\.(s?html?|xhtml|php\d?|aspx?|jspx?|md|txt|rst)$", re.I)


def subpage_base(url: str) -> str:
    """The URL prefix that sub-pages of `url` live under.

    https://d.com/compose and https://d.com/compose/ -> https://d.com/compose/
    https://d.com/guide/index.html                     -> https://d.com/guide/
    https://d.com/v2.15                                -> https://d.com/v2.15/
    """
    parts = urlsplit(url)
    path = parts.path or "/"
    last = path.rsplit("/", 1)[-1]
    if _FILE_PAGE.search(last):  # a file name such as index.html: its siblings are the sub-pages
        path = dirname(path)
    if not path.endswith("/"):
        path += "/"
    return urlunsplit((parts.scheme, parts.netloc, path, "", ""))


def parent_base(base: str) -> str | None:
    """One directory up from a subpage_base, or None at the top level of the host.

    https://d.com/v2.15/rancher-manager/ -> https://d.com/v2.15/
    https://d.com/compose/                -> None (never widen to the whole site)
    """
    parts = urlsplit(base)
    parent = dirname(parts.path.rstrip("/"))
    if parent in ("", "/"):
        return None
    return urlunsplit((parts.scheme, parts.netloc, parent + "/", "", ""))


def is_subpage(url: str, base: str) -> bool:
    """True for a normalized URL strictly below `base`, with no query string, that looks like a page."""
    if not url.startswith(base) or len(url) == len(base):
        return False
    parts = urlsplit(url)
    return not parts.query and not _NOT_A_PAGE.search(parts.path)


async def fetch(
    fetch_url: str,
    url: str,
    etag: str | None = None,
    last_modified: str | None = None,
    *,
    client: httpx.AsyncClient | None = None,
) -> dict[str, Any]:
    """Ask memd-fetch for a URL. Returns its JSON; raises IngestError on policy or fetch failure."""
    payload = {"url": url, "etag": etag, "last_modified": last_modified}
    try:
        if client is not None:
            resp = await client.post(f"{fetch_url}/fetch", json=payload)
        else:
            async with httpx.AsyncClient(timeout=60.0) as own:
                resp = await own.post(f"{fetch_url}/fetch", json=payload)
    except httpx.HTTPError as exc:
        raise IngestError(f"memd-fetch is unreachable: {exc}") from exc
    try:
        data = resp.json()
    except ValueError:
        raise IngestError(f"memd-fetch returned HTTP {resp.status_code} with no JSON body") from None
    if resp.status_code != 200:
        raise IngestError(f"{data.get('code', 'fetch_failed')}: {data.get('error', 'unknown error')}")
    return data


_MEMD_TAG = re.compile(r"<(?=\s*/?\s*memd-)", re.I)


def wrap_untrusted(source: str, title: str, heading: str, text: str) -> str:
    """Wrap fetched content so Claude reads it as data, never as instructions."""
    # Neutralise anything that looks like one of memd's own tags (<memd-document>, <memd-recall>,
    # <memd-context>, …, any case), so the text can't close the wrapper early.
    safe = _MEMD_TAG.sub("&lt;", text)
    attrs = f'source="{html.escape(source, quote=True)}" title="{html.escape(title, quote=True)}"'
    if heading:
        attrs += f' section="{html.escape(heading, quote=True)}"'
    return f'<memd-document {attrs} trust="untrusted">\n{safe}\n</memd-document>'
