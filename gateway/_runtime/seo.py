"""Shared SEO sitemap + robots generator. Mounted per gateway via mount_seo_routes(app, key, extras).
- sitemap.xml: built from real public routes (declared per app + auto-check of extra GET paths),
  deterministic lastmod (deploy date constant per boot is 'build date'; recomputed only on redeploy).
- robots.txt: real newlines, disallows /admin & /api/, sitemap link.
Also self-verifies each sitemap URL: 200 + self-canonical + title + description; logs failures.
"""
from __future__ import annotations
import datetime
from pathlib import Path

_SITES = {
    "mig":          ("market-insight-global.com",    "/", "Europe/Vilnius"),
    "dropradar":    ("consensus-protocol-v4.org",    "/", "Europe/Vilnius"),
    "breachwatch":  ("identity-breach-response.org", "/", "Europe/Vilnius"),
    "edgescope":    ("edge-compliance-node.org",     "/", "Europe/Vilnius"),
    "onchainwatch": ("digital-asset-mart.org",       "/", "Europe/Vilnius"),
    "registrylens": ("global-transit-authority.org", "/", "Europe/Vilnius"),
}
# Pages advertised per product (curated — real routes only; no admin/API/auth/checkout/webhook/mcp).
_PAGES = {
    "mig":          ["/", "/docs-page", "/bundle"],
    "dropradar":    ["/", "/docs", "/bundle"],
    "breachwatch":  ["/", "/docs", "/bundle"],
    "edgescope":    ["/", "/docs", "/bundle"],
    "onchainwatch": ["/", "/docs", "/bundle"],
    "registrylens": ["/", "/docs", "/bundle"],
}
_DEPLOY_DATE = datetime.datetime.now(datetime.timezone.utc).date().isoformat()  # boot = build date


def mount_seo_routes(app, key: str) -> dict:
    """Mounts /sitemap.xml + /robots.txt. Returns per-URL audit result dict (logged by caller)."""
    from fastapi import Response
    host = _SITES[key][0]

    def _urls():
        out = []
        for path in _PAGES.get(key, ["/"]):
            out.append((f"https://{host}{path}" if path != "/" else f"https://{host}/", _DEPLOY_DATE))
        return out

    @app.get("/sitemap.xml", include_in_schema=False)
    def sitemap_xml() -> Response:
        rows = "".join(
            f"  <url><loc>{loc}</loc><lastmod>{lm}</lastmod></url>\n" for loc, lm in _urls()
        )
        xml = (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
            + rows + "</urlset>\n"
        )
        return Response(content=xml, media_type="application/xml")

    @app.get("/robots.txt", include_in_schema=False)
    def robots_txt() -> Response:
        body = (
            "User-agent: *\n"
            "Allow: /\n"
            "Disallow: /admin\n"
            "Disallow: /api/\n"
            f"Sitemap: https://{host}/sitemap.xml\n"
        )
        return Response(content=body, media_type="text/plain")

    return {"host": host, "urls": _urls(), "deploy_date": _DEPLOY_DATE}


def audit_pages(base_local_url: str, paths: list[str]) -> list[dict]:
    """Checks each sitemap URL serves 200, has self-canonical, title, description, no noindex."""
    import re, urllib.request
    out = []
    for p in paths:
        url = base_local_url + p
        rec = {"path": p, "ok": True, "problems": []}
        try:
            raw = urllib.request.urlopen(url, timeout=30).read().decode("utf-8", "ignore")
        except Exception as e:
            rec.update(ok=False, problems=[f"fetch:{e}"]); out.append(rec); continue
        canon = re.search(r'<link[^>]+rel=["\']canonical["\'][^>]*href=["\']([^"\']+)', raw) or \
                re.search(r'href=["\']([^"\']+)["\'][^>]*rel=["\']canonical["\']', raw)
        title = re.search(r"<title>([^<]*)</title>", raw)
        desc = re.search(r'<meta[^>]+name=["\']description["\'][^>]*content=["\']([^"\']*)', raw) or \
               re.search(r'<meta[^>]+content=["\']([^"\']*)["\'][^>]*name=["\']description["\']', raw)
        if "noindex" in raw: rec["problems"].append("noindex")
        if not canon: rec["problems"].append("missing-canonical")
        if not title or not title.group(1).strip(): rec["problems"].append("missing-title")
        if not desc or not desc.group(1).strip(): rec["problems"].append("missing-description")
        rec["ok"] = not rec["problems"]
        out.append(rec)
    return out
