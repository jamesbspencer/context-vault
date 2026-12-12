"""memd-fetch HTTP API: POST /fetch {url, etag?, last_modified?} -> extracted Markdown and links."""

from __future__ import annotations

import logging
import os

import uvicorn
from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from . import __version__, policy as policy_mod
from .extract import extract, extract_links
from .fetcher import FetchError, fetch
from .policy import PolicyError

log = logging.getLogger("memd-fetch")

POLICY = policy_mod.load(
    os.environ.get("MEMD_FETCH_POLICY", "/etc/memd-fetch/fetch.yaml"),
    local_networks=policy_mod.container_networks(),
)


def _do_fetch(url: str, etag: str | None, last_modified: str | None) -> dict:
    resp = fetch(POLICY, url, etag=etag, last_modified=last_modified)
    if resp is None:
        return {"status": "not_modified"}
    title, text = extract(resp.body, resp.content_type, resp.final_url, resp.charset)
    if len(text.encode()) > POLICY.max_text_bytes:
        raise FetchError(f"extracted text exceeds {POLICY.max_text_bytes:,} bytes", "too_large")
    return {
        "status": "ok",
        "final_url": resp.final_url,
        "title": title,
        "content_type": resp.content_type,
        "etag": resp.etag,
        "last_modified": resp.last_modified,
        "text": text,
        "links": extract_links(resp.body, resp.final_url, resp.charset)
        if resp.content_type in ("text/html", "application/xhtml+xml")
        else [],
    }


async def fetch_endpoint(request: Request) -> JSONResponse:
    try:
        payload = await request.json()
        if not isinstance(payload, dict) or not isinstance(payload.get("url"), str):
            raise TypeError("body must be a JSON object with string url")
        url = payload["url"]
        etag = payload.get("etag")
        last_modified = payload.get("last_modified")
        if (etag is not None and not isinstance(etag, str)) or (
            last_modified is not None and not isinstance(last_modified, str)
        ):
            raise TypeError("etag and last_modified must be strings")
    except (ValueError, KeyError, TypeError):
        return JSONResponse({"error": "body must be JSON with a url", "code": "bad_request"}, status_code=400)
    try:
        result = await run_in_threadpool(_do_fetch, url, etag, last_modified)
    except PolicyError as exc:
        log.warning("blocked %s: %s", url, exc)
        return JSONResponse({"error": str(exc), "code": exc.code}, status_code=403)
    except FetchError as exc:
        log.info("failed %s: %s", url, exc)
        return JSONResponse({"error": str(exc), "code": exc.code}, status_code=422)
    log.info("fetched %s (%s)", result.get("final_url", url), result["status"])
    return JSONResponse(result)


async def healthz(request: Request) -> JSONResponse:
    return JSONResponse({"status": "ok", "version": __version__})


app = Starlette(routes=[Route("/fetch", fetch_endpoint, methods=["POST"]), Route("/healthz", healthz)])


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    uvicorn.run(app, host="0.0.0.0", port=int(os.environ.get("MEMD_FETCH_PORT", 8080)), server_header=False)


if __name__ == "__main__":
    main()
