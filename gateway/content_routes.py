"""Owner-approved static content served from static/blog, static/guides and static/tools.

GET/HEAD /blog/{slug}, /guides/{slug} and /tools/{slug} return static/<kind>/<slug>.html.
/tools/{slug}.js returns static/tools/<slug>.js (browser-only tool scripts, same origin).
/.well-known/release.txt returns the commit this checkout is on. The site tool and its hourly check read it.
Files are read on every request, so a published page goes live without a restart.
ContentPaths re-scans the folders on every iteration, for the sitemap.
"""
from __future__ import annotations

import re
from pathlib import Path

from fastapi import APIRouter, HTTPException
from fastapi.responses import Response

KINDS = ("blog", "guides", "tools")
MAX_SLUG = 80
_SLUG = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")
HEADERS = {
    "Content-Security-Policy": "default-src 'none'; script-src 'self' https://static.cloudflareinsights.com; style-src 'self'; connect-src 'self' https://cloudflareinsights.com; img-src 'self'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'",
    "Referrer-Policy": "strict-origin-when-cross-origin",
    "X-Content-Type-Options": "nosniff",
}


def valid_slug(slug: str) -> bool:
    return len(slug) <= MAX_SLUG and _SLUG.fullmatch(slug) is not None


class ContentPaths:
    """Re-iterable: the given paths, then every published /<kind>/<slug> found on disk now."""

    def __init__(self, static, base=()):
        self.static = Path(static)
        self.base = list(base)

    def __iter__(self):
        yield from self.base
        for kind in KINDS:
            folder = self.static / kind
            if folder.is_dir():
                for path in sorted(folder.glob("*.html")):
                    if path.is_file() and valid_slug(path.stem):
                        yield f"/{kind}/{path.stem}"


def content_router(static) -> APIRouter:
    static = Path(static).resolve()
    router = APIRouter(include_in_schema=False)

    def read(kind: str, name: str) -> Response:
        stem, suffix, media = name, ".html", "text/html; charset=utf-8"
        if kind == "tools" and name.endswith(".js"):
            stem, suffix, media = name[:-3], ".js", "text/javascript; charset=utf-8"
        if not valid_slug(stem):
            raise HTTPException(404)
        folder = (static / kind).resolve()
        path = (folder / (stem + suffix)).resolve()
        if path.parent != folder or not path.is_file():
            raise HTTPException(404)
        try:
            body = path.read_bytes()
        except OSError:
            raise HTTPException(404) from None
        return Response(body, media_type=media, headers=HEADERS)

    def endpoint_for(kind: str):
        def endpoint(slug: str) -> Response:
            return read(kind, slug)
        return endpoint

    @router.api_route("/.well-known/release.txt", methods=["GET", "HEAD"], name="release")
    def release() -> Response:
        git = static.parent / ".git"
        try:
            commit = (git / "refs/heads/live").read_text().strip()
        except OSError:  # git packs refs into one file now and then
            packed = (git / "packed-refs").read_text() if (git / "packed-refs").is_file() else ""
            commit = next((line.split()[0] for line in packed.splitlines() if line.endswith(" refs/heads/live")), "")
        if not commit:
            raise HTTPException(404)
        return Response(commit + "\n", media_type="text/plain; charset=utf-8", headers={"Cache-Control": "no-store", "X-Robots-Tag": "noindex"})

    for kind in KINDS:
        router.add_api_route(f"/{kind}/{{slug}}", endpoint_for(kind), methods=["GET", "HEAD"], name=f"content_{kind}")
    return router
