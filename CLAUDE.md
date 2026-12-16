# Market Insight Global (market-insight-global.com): agent notes

This clone tracks the `live` branch of the VPS checkout (`oa-vps:apps/mig`). Pushing `live` updates the running site's files at once and unchecked, so pages go out only with the site tool (see Publishing). Never push to GitHub, and never touch `main` (it must stay equal to GitHub's main).

## Content pattern
- Articles: `static/blog/<slug>.html` served at `https://market-insight-global.com/blog/<slug>`
- Guides and landing pages: `static/guides/<slug>.html` at `/guides/<slug>`
- Browser-only tools: `static/tools/<slug>.html` at `/tools/<slug>`, script in `static/tools/<slug>.js` at `/tools/<slug>.js`
- Slugs: lowercase letters, digits and single hyphens, at most 80 characters.
- Each file is a complete HTML document. It is read per request, so publishing needs no restart. The sitemap lists every page automatically.
- Shared stylesheet: `static/content.css` (the site styles from `static/templates/site-styles.html` plus article rules), linked as `/static/content.css`. Wrap content in `<div class="wrap">` like the home page.
- Routing lives in `gateway/content_routes.py` (wired in `gateway/main.py`).
- Add each new article, guide or tool page to `static/tools/index.html`.

## Lint rules (checked by `/Users/macbook/.site-ops/tool/bin/site check market-insight-global`)
- No inline `<script>` code, no `<style>` blocks, no `style=` attributes, no `on*=` handlers (the CSP blocks them).
- Tool JavaScript lives in a separate same-origin file (`/tools/<slug>.js`).
- `<link rel="canonical" href="https://market-insight-global.com/<kind>/<slug>">`, self-referencing, no trailing slash.
- A non-empty `<title>` and `<meta name="description">`.

## Publishing
Commit on `live`, then run `/Users/macbook/.site-ops/tool/bin/site publish market-insight-global`. It checks the new pages on the real address before anyone else can see them, moves the VPS checkout forward, proves the public site, and goes back by itself on a failure. It ends with a receipt that has pictures. `site rollback market-insight-global` goes back one version.
- It publishes pages only. If it names files changed by hand on the VPS, save that work there first, never overwrite it.
- `/.well-known/release.txt` shows the live commit. Do not remove that route from `gateway/content_routes.py`.

## Code changes
Anything in `gateway/` is released by hand: boot a copy on another port, push `live`, restart `mig-gateway` (user service on the VPS), check `/health`, then run `site publish market-insight-global --adopt` so the record matches. The services run on their own Python in `/home/hermes/venvs/sites` (drop-in `80-own-python.conf`), not on the Hermes Agent's. New packages go there.

## Off limits
- Everything outside `static/blog`, `static/guides`, `static/tools` and `static/content.css`. Code changes (`gateway/`, `main.py`, `static/templates/`) are manual and need a staging boot and a gateway restart.
- `data/`, `deploy/`, databases, systemd units, tunnels and `/home/hermes/apps/_shared` on the VPS.
