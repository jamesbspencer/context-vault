"""Turn fetched bytes into Markdown text plus a title."""

from __future__ import annotations

import io
import zlib
from html.parser import HTMLParser
from pathlib import PurePosixPath
from urllib.parse import urljoin, urlsplit, urlunsplit

from .fetcher import FetchError


def _fallback_title(url: str) -> str:
    parts = urlsplit(url)
    name = PurePosixPath(parts.path).name
    return f"{parts.hostname}{'/' + name if name else ''}"


def _decode(body: bytes, charset: str | None) -> str:
    for enc in (charset, "utf-8"):
        if not enc:
            continue
        try:
            return body.decode(enc)
        except (LookupError, UnicodeDecodeError):
            continue
    return body.decode("utf-8", errors="replace")


def extract_html(body: bytes, url: str, charset: str | None = None, *, html: str | None = None) -> tuple[str, str]:
    import trafilatura

    if html is None:
        html = _decode(body, charset)
    text = trafilatura.extract(
        html,
        url=url,
        output_format="markdown",
        include_tables=True,
        include_comments=False,
        include_links=False,
        include_images=False,
        include_formatting=True,
        favor_recall=True,
        deduplicate=True,
    )
    if not text or not text.strip():
        raise FetchError("no readable content found in the page", "no_content")
    meta = trafilatura.extract_metadata(html, default_url=url)
    title = (meta.title if meta and meta.title else None) or _fallback_title(url)
    return title.strip(), text.strip()


MAX_LINKS = 1000


class _LinkParser(HTMLParser):
    def __init__(self, base: str):
        super().__init__(convert_charrefs=True)
        self.base = base
        self.hrefs: list[str] = []

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "base" and a.get("href") and not self.hrefs:
            self.base = urljoin(self.base, a["href"])
        elif tag == "a" and a.get("href") and "nofollow" not in (a.get("rel") or "").lower().split():
            self.hrefs.append(a["href"])


def extract_links(body: bytes, url: str, charset: str | None = None, *, html: str | None = None) -> list[str]:
    """Absolute http(s) links in an HTML page, without fragments, in page order, de-duplicated."""
    parser = _LinkParser(url)
    try:
        parser.feed(html if html is not None else _decode(body, charset))
        parser.close()
    except Exception:  # noqa: BLE001 - malformed HTML: keep what was parsed
        pass
    seen: dict[str, None] = {}
    for href in parser.hrefs:
        href = href.strip()
        if not href or href.startswith(("#", "javascript:", "mailto:", "tel:", "data:")):
            continue
        try:
            parts = urlsplit(urljoin(parser.base, href))
        except ValueError:
            continue
        if parts.scheme not in ("http", "https") or not parts.hostname:
            continue
        seen.setdefault(urlunsplit((parts.scheme, parts.netloc, parts.path or "/", parts.query, "")), None)
        if len(seen) >= MAX_LINKS:
            break
    return list(seen)


MAX_PDF_PAGES = 200


def extract_pdf(
    body: bytes,
    url: str,
    *,
    max_pages: int = MAX_PDF_PAGES,
    max_text_bytes: int = 1_000_000,
) -> tuple[str, str]:
    from pypdf import PdfReader
    from pypdf.errors import PdfReadError

    try:
        reader = PdfReader(io.BytesIO(body))
        if reader.is_encrypted:
            raise FetchError("the PDF is encrypted", "unsupported_type")
        if len(reader.pages) > max_pages:
            raise FetchError(f"PDF has {len(reader.pages)} pages (limit {max_pages})", "too_large")
        pages = []
        total_bytes = 0
        for i, page in enumerate(reader.pages, start=1):
            text = (page.extract_text() or "").strip()
            if text:
                chunk = f"## Page {i}\n\n{text}"
                total_bytes += (2 if pages else 0) + len(chunk.encode("utf-8"))
                if total_bytes > max_text_bytes:
                    raise FetchError(f"extracted PDF text exceeds {max_text_bytes:,} bytes", "too_large")
                pages.append(chunk)
        title = None
        if reader.metadata and reader.metadata.title:
            title = str(reader.metadata.title).strip()
    except (PdfReadError, ValueError, KeyError, TypeError, RecursionError, zlib.error) as exc:
        raise FetchError(f"unreadable PDF: {exc}", "bad_pdf") from exc
    if not pages:
        raise FetchError("the PDF has no extractable text (scanned images are not supported)", "no_content")
    return title or _fallback_title(url), "\n\n".join(pages)


def extract(
    body: bytes,
    content_type: str,
    url: str,
    charset: str | None = None,
    *,
    max_text_bytes: int = 1_000_000,
    html: str | None = None,
) -> tuple[str, str]:
    if content_type in ("text/html", "application/xhtml+xml"):
        return extract_html(body, url, charset, html=html)
    if content_type == "application/pdf":
        return extract_pdf(body, url, max_text_bytes=max_text_bytes)
    if content_type in ("text/plain", "text/markdown", "text/x-markdown"):
        text = _decode(body, charset).strip()
        if not text:
            raise FetchError("the document is empty", "no_content")
        first = text.splitlines()[0].lstrip("# ").strip()
        title = first[:120] if content_type != "text/plain" and text.startswith("#") else _fallback_title(url)
        return title, text
    raise FetchError(f"content type {content_type} is not supported", "unsupported_type")
