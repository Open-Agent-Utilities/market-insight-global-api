# Market Insight Global (market-insight-global.com): agent notes

This clone tracks the `live` branch of the VPS checkout (`oa-vps:apps/mig`). Pushing `live` updates the running site's files. Never push to GitHub, and never touch `main` (it must stay equal to GitHub's main).

## Content pattern
- Articles: `static/blog/<slug>.html` served at `https://market-insight-global.com/blog/<slug>`
- Guides and landing pages: `static/guides/<slug>.html` at `/guides/<slug>`
- Browser-only tools: `static/tools/<slug>.html` at `/tools/<slug>`, script in `static/tools/<slug>.js` at `/tools/<slug>.js`
- Slugs: lowercase letters, digits and single hyphens, at most 80 characters.
- Each file is a complete HTML document. It is read per request, so publishing needs no restart. The sitemap lists every page automatically.
- Shared stylesheet: `static/content.css` (the site styles from `static/templates/site-styles.html` plus article rules), linked as `/static/content.css`. Wrap content in `<div class="wrap">` like the home page.
- Routing lives in `gateway/content_routes.py` (wired in `gateway/main.py`).
- Add each new article, guide or tool page to `static/tools/index.html`.

## Lint rules (enforced by `bash scripts/clickspal-publish.sh --lint`)
- No inline `<script>` code, no `<style>` blocks, no `style=` attributes, no `on*=` handlers (the CSP blocks them).
- Tool JavaScript lives in a separate same-origin file (`/tools/<slug>.js`).
- `<link rel="canonical" href="https://market-insight-global.com/<kind>/<slug>">`, self-referencing, no trailing slash.
- A non-empty `<title>` and `<meta name="description">`.

## Publishing
`bash scripts/clickspal-publish.sh` publishes committed content: it checks scope, lints, pushes and smoke-checks every changed URL, and reverts on failure.

## Off limits
- Everything outside `static/blog`, `static/guides`, `static/tools` and `static/content.css`. Code changes (`gateway/`, `main.py`, `static/templates/`) are manual and need a staging boot and a gateway restart.
- `data/`, `deploy/`, databases, systemd units, tunnels and `/home/hermes/apps/_shared` on the VPS.
