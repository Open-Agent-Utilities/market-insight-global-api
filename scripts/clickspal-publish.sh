#!/usr/bin/env bash
# Publish ClicksPal content commits to the live site on the Open Agents VPS.
# ClicksPal commits approved pages to the `live` branch of this clone, then runs this.
# It refuses anything outside the content scope, lints every new or changed page,
# pushes to the VPS (files are read per request, so no restart), smoke-checks every
# changed URL and reverts the publish on any failure.
#   bash scripts/clickspal-publish.sh          publish
#   bash scripts/clickspal-publish.sh --lint   lint every content page locally, change nothing
set -euo pipefail

# ---- site config ----
HOST=market-insight-global.com
APP=mig
SHARED_CSS=static/content.css
HUB=static/tools/index.html
# ---------------------
VPS=oa-vps
ORIGIN="https://$HOST"
REPO="$(cd "$(dirname "$0")/.." && pwd)"
cd "$REPO"

fail() { echo "PUBLISH REFUSED: $*" >&2; exit 1; }
retry() { local n; for n in 1 2 3 4; do "$@" && return 0; [ "$n" = 4 ] && return 1; sleep 10; done; }

lint() {  # lint the given files and check the hub against the current content tree
  python3 - "$HOST" "$HUB" "$@" <<'PY'
import re, sys, pathlib
from html.parser import HTMLParser
from urllib.parse import unquote, urljoin, urlsplit

host, hub_file, *files = sys.argv[1:]
kinds = ("blog", "guides", "tools")
slug_re = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")
bad = 0
def problem(f, msg):
    global bad; bad += 1; print(f"LINT {f}: {msg}")

def valid_slug(slug):
    return len(slug) <= 80 and slug_re.fullmatch(slug)

for f in files:
    p = pathlib.Path(f)
    kind, name = p.parent.name, p.name
    stem, ext = p.stem, p.suffix
    if p.parent.parent.name != "static" or kind not in kinds:
        problem(f, "not in static/blog, static/guides or static/tools"); continue
    if not valid_slug(stem):
        problem(f, "slug must be lowercase letters, digits and single hyphens, at most 80 characters")
    if ext == ".js":
        if kind != "tools": problem(f, "scripts are allowed only in static/tools")
        continue
    if ext != ".html":
        problem(f, "only .html pages (and .js in static/tools) are allowed"); continue
    s = p.read_text(encoding="utf-8")
    for m in re.finditer(r"<script\b([^>]*)>(.*?)</script\s*>", s, re.I | re.S):
        attrs, body = m.group(1), m.group(2)
        src = re.search(r"""\bsrc\s*=\s*["']([^"']+)["']""", attrs, re.I)
        if not src: problem(f, "inline <script> (move the code to /tools/<slug>.js)"); continue
        if body.strip(): problem(f, "<script src> with inline content")
        u = src.group(1)
        if not ((u.startswith("/") and not u.startswith("//")) or u.startswith(f"https://{host}/")
                or u.startswith("https://static.cloudflareinsights.com/")):
            problem(f, f"script from another origin: {u}")
    if re.search(r"<style\b", s, re.I): problem(f, "<style> block (use the shared stylesheet)")
    if re.search(r"<[a-z][^>]*\sstyle\s*=", s, re.I): problem(f, "inline style= attribute")
    if re.search(r"<[a-z][^>]*\son[a-z]+\s*=", s, re.I): problem(f, "inline on* event handler")
    if re.search(r"javascript:", s, re.I): problem(f, "javascript: URL")
    want = f"https://{host}/{kind}/{stem}"
    canon = re.findall(r"""<link\b[^>]*\brel\s*=\s*["']canonical["'][^>]*>""", s, re.I)
    hrefs = [re.search(r"""\bhref\s*=\s*["']([^"']*)["']""", c, re.I) for c in canon]
    hrefs = [h.group(1) for h in hrefs if h]
    if hrefs != [want]: problem(f, f"needs exactly one self-canonical {want} (found {hrefs or 'none'})")
    t = re.search(r"<title>([^<]*)</title>", s, re.I)
    if not t or not t.group(1).strip(): problem(f, "missing <title>")
    d = re.search(r"""<meta\b[^>]*\bname\s*=\s*["']description["'][^>]*\bcontent\s*=\s*["']([^"']*)["']""", s, re.I) or \
        re.search(r"""<meta\b[^>]*\bcontent\s*=\s*["']([^"']*)["'][^>]*\bname\s*=\s*["']description["']""", s, re.I)
    if not d or not d.group(1).strip(): problem(f, "missing meta description")
    if "—" in s or "–" in s: problem(f, "em or en dash in copy")

class HubLinks(HTMLParser):
    def __init__(self):
        super().__init__()
        self.hrefs = []

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            href = dict(attrs).get("href")
            if href:
                self.hrefs.append(href)

hub = pathlib.Path(hub_file)
if not hub.is_file():
    problem(hub, f"missing hub file; create {hub}")
else:
    links = HubLinks()
    links.feed(hub.read_text(encoding="utf-8"))
    hub_url = f"https://{host}/{hub.parent.name}/{hub.stem}"
    linked = set()
    for href in links.hrefs:
        try:
            url = urlsplit(urljoin(hub_url, href))
        except ValueError:
            problem(hub, f"invalid link: {href}")
            continue
        if url.scheme not in ("http", "https") or url.netloc.lower() != host:
            continue
        kind, _, slug = unquote(url.path)[1:].removesuffix("/").partition("/")
        if kind not in kinds:
            continue
        suffix = ".html"
        if kind == "tools" and slug.endswith(".js"):
            slug, suffix = slug[:-3], ".js"
        folder = pathlib.Path("static") / kind
        target = folder / (slug + suffix)
        if not valid_slug(slug) or not target.is_file() or target.resolve().parent != folder.resolve():
            problem(hub, f"dead hub link {href}; no served file at {target}")
        else:
            linked.add(target)

    for kind in kinds:
        for page in sorted((pathlib.Path("static") / kind).glob("*.html")):
            if page.is_file() and page != hub and page not in linked:
                problem(page, f"missing from hub; add a link for {page} to {hub}")
sys.exit(1 if bad else 0)
PY
}

content_files() { find static/blog static/guides static/tools -type f 2>/dev/null | sort || true; }

if [ "${1:-}" = "--lint" ]; then
  files=$(content_files)
  # shellcheck disable=SC2086
  lint $files
  echo "LINT OK: $(echo "$files" | wc -l | tr -d ' ') files."
  exit 0
fi

[ "$(git rev-parse --abbrev-ref HEAD)" = live ] || fail "not on the live branch"
[ -z "$(git status --porcelain --untracked-files=no)" ] || fail "uncommitted changes in tracked files"

# Drift: if someone changed files on the VPS by hand, snapshot them there first, then rebase onto it.
drift=$(retry ssh -o BatchMode=yes "$VPS" "cd ~/apps/$APP && git status --porcelain -uall | grep -vE '(^|/)__pycache__/|\.pyc$|^.. data/|^.. deploy/|\.db$|\.sqlite|\.log$|(^|/)mail/.*\.eml$|^.. sdks/.*/dist/|egg-info|(^|/)\.env' || true") \
  || fail "cannot reach $VPS"
if [ -n "$drift" ]; then
  echo "VPS tree has drift; committing a live drift snapshot there:"; echo "$drift" | sed 's/^/  /'
  retry ssh -o BatchMode=yes "$VPS" "bash -s" <<EOF || fail "drift snapshot failed on the VPS (nothing published)"
set -euo pipefail
cd ~/apps/$APP
[ "\$(git branch --show-current)" = live ] || { echo "VPS checkout is not on live"; exit 1; }
mapfile -t P < <(git status --porcelain -uall | grep -vE '(^|/)__pycache__/|\.pyc$|^.. data/|^.. deploy/|\.db$|\.sqlite|\.log$|(^|/)mail/.*\.eml$|^.. sdks/.*/dist/|egg-info|(^|/)\.env' | cut -c4-)
git add -A -- "\${P[@]}"
if git diff --cached -U0 | grep '^+' | grep -qiE 'whsec_|rk_live|sk_live|pk_live|ghp_|password='; then
  git reset -q; echo "secret pattern in the drift; left uncommitted"; exit 1
fi
git -c user.name="Open Agents VPS" -c user.email=noreply@anthropic.com commit -q -m "live drift $(date -u +%F)" -m "Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
EOF
fi
retry git fetch --quiet origin live || fail "fetch from $VPS failed"
if ! git merge-base --is-ancestor origin/live HEAD; then
  git rebase origin/live || { git rebase --abort; fail "rebase onto origin/live failed; resolve by hand"; }
fi

prev=$(git rev-parse origin/live)
changed=$(git diff --name-only --no-renames "$prev"..HEAD)
[ -n "$changed" ] || { echo "Nothing to publish: HEAD equals origin/live."; exit 0; }
while IFS= read -r f; do
  case "$f" in
    static/blog/*.html|static/guides/*.html|static/tools/*.html|static/tools/*.js) ;;
    "$SHARED_CSS") [ -n "$SHARED_CSS" ] || fail "$f is outside the content scope" ;;
    *) fail "$f is outside the content scope; code changes are manual (see CLAUDE.md)" ;;
  esac
  [[ "$f" == */*/*/* ]] && fail "$f is nested; pages live directly in their folder"
done <<< "$changed"
echo "Changed files:"; echo "$changed" | sed 's/^/  /'

present=(); removed=()
while IFS= read -r f; do
  [ "$f" = "$SHARED_CSS" ] && continue
  if [ -f "$f" ]; then present+=("$f"); else removed+=("$f"); fi
done <<< "$changed"
lint ${present[@]+"${present[@]}"} || fail "lint failed"

# From here on, any failure reverts the publish commits and pushes the revert.
published=0; smoke_ok=0
restore() {
  if [ "$published" = 1 ] && [ "$smoke_ok" = 0 ]; then
    echo "Reverting $prev..HEAD." >&2
    if git revert --no-edit "$prev"..HEAD >&2 && retry git push --quiet origin HEAD:live >&2; then
      echo "REVERTED: the live site is back to the content of $prev." >&2
    else
      echo "REVERT FAILED: check the live branch by hand. The site may serve the failed publish." >&2
    fi
  fi
}
trap restore EXIT
smoke_fail() { echo "SMOKE CHECK FAILED: $*" >&2; exit 1; }

retry git push --quiet origin HEAD:live || fail "push to $VPS failed (nothing published)"
published=1
sleep 2

UA='Mozilla/5.0 (Macintosh; Intel Mac OS X 14_0) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36 clickspal-publish'
cb() { echo "cb=$RANDOM$(date +%s)"; }
# A page can fail for a few seconds while a deploy rolls out, so ask up to four times before calling it broken.
code() {  # path [expected status, default 200]
  local want=${2:-200} c n
  for n in 1 2 3 4; do
    c=$(curl -s -o /dev/null --max-time 20 -A "$UA" -w '%{http_code}' "$ORIGIN$1?$(cb)" || true)
    [ "$c" = "$want" ] && break
    [ "$n" = 4 ] || sleep 5
  done
  printf '%s' "$c"
}
sitemap=$(curl -fsS --retry 3 --retry-delay 5 --retry-all-errors --max-time 20 -A "$UA" "$ORIGIN/sitemap.xml?$(cb)") || smoke_fail "sitemap fetch failed"
for p in / /sitemap.xml; do c=$(code "$p"); [ "$c" = 200 ] || smoke_fail "$p answered $c"; done
count=0
for f in ${present[@]+"${present[@]}"}; do
  rel=${f#static/}; url="/${rel%.html}"
  if [[ "$f" == *.js ]]; then
    c=$(code "/$rel"); [ "$c" = 200 ] || smoke_fail "/$rel answered $c"
  else
    c=$(code "$url"); [ "$c" = 200 ] || smoke_fail "$url answered $c"
    headers=$(curl -s -D - -o /dev/null --max-time 20 -A "$UA" "$ORIGIN$url?$(cb)" || true)
    c=$(printf '%s' "$headers" | head -1 | awk '{print $2}')
    [ "$c" = 200 ] || smoke_fail "$url answered $c"
    printf '%s' "$headers" | grep -qi '^content-security-policy:' || smoke_fail "$url has no CSP header"
    printf '%s' "$sitemap" | grep -qF "<loc>$ORIGIN$url</loc>" || smoke_fail "$url is not in the sitemap"
  fi
  count=$((count + 1))
done
for f in ${removed[@]+"${removed[@]}"}; do
  rel=${f#static/}; url="/${rel%.html}"; [[ "$f" == *.js ]] && url="/$rel"
  c=$(code "$url" 404); [ "$c" = 404 ] || smoke_fail "removed $url answered $c"
  printf '%s' "$sitemap" | grep -qF "<loc>$ORIGIN$url</loc>" && smoke_fail "removed $url is still in the sitemap"
  count=$((count + 1))
done
smoke_ok=1
echo "PUBLISHED to $HOST: $(git rev-parse --short HEAD), $count changed URLs checked."
