"""FastAPI gateway — Metered Market & Macro Data API.

Envelope: every response is {"ok": bool, "data": ..., "meta": {...}}.
Auth: Authorization: Bearer mig_xxx. Quotas per calendar month, per tier.
"""
from __future__ import annotations

import asyncio
from contextlib import closing
import json
import os
import sys
from datetime import datetime, timezone
from math import ceil
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import sys as _oa_sys
if "/home/hermes/apps/_shared" not in _oa_sys.path:
    _oa_sys.path.insert(0, "/home/hermes/apps/_shared")
import rapidapi_auth, openapi_polish
from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import Response, HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from jinja2 import Environment, FileSystemLoader, select_autoescape
from starlette.background import BackgroundTask

from adapters import public_data as pd
from metering import TIERS, MeteringDB

ADMIN_USER = os.environ.get("MIG_ADMIN_USER", "migadmin")
ADMIN_PASS = os.environ.get("MIG_ADMIN_PASS", "")

STATIC_DIR = Path(__file__).resolve().parents[1] / "static"
VIEWS = Environment(loader=FileSystemLoader(STATIC_DIR / "templates"), autoescape=select_autoescape(("html",)))

app = FastAPI(title="Market Insight Global Data API", version="2.0.0", docs_url="/api-docs")
app.add_middleware(
    CORSMiddleware, allow_origins=["*"], allow_methods=["GET", "POST"], allow_headers=["*"],
    expose_headers=["Retry-After", "X-Quota-Reset-At"],
)


# ---- branding ----
import sys as _sb
_RUNTIME = Path(__file__).resolve().parents[2] / "_shared"
if not _RUNTIME.is_dir():
    _RUNTIME = Path(__file__).resolve().parent / "_runtime"
_sb.path.insert(0, str(_RUNTIME))
from branding import mount_brand_routes
import checkout_action, paid_catalog, quota_admission, stripe_checkout
from gateway_guard import require_admin
from portfolio_stats import PortfolioStats
import paid_recovery
import mig_traffic_stats
import quota_notices
import mig_subscriptions
import mig_monthly_quota
from mig_billing import (
    CHECKOUT_AMOUNTS, ORIGIN, PLAN_NAMES, PRICING_URL, PUBLIC_PLANS, SUPPORT_EMAIL,
    create_checkout, quota_upgrade_options, upgrade_options,
)
from metering import _conn
mount_brand_routes(app, 'mig')
paid_catalog.mount_llms(app, "mig", "MIG")

DB = MeteringDB()

def _shared_db():
    return _conn(DB._path)

with DB.conn as _runtime_db:
    quota_admission.initialize(_runtime_db)
    mig_monthly_quota.initialize(_runtime_db)
    stripe_checkout.initialize(_runtime_db)
    mig_subscriptions.initialize(_runtime_db)
    paid_recovery.initialize(_runtime_db)
    quota_notices.initialize(_runtime_db)
    mig_traffic_stats.initialize(_runtime_db)
data_dir = Path(DB._path).parent
data_dir.mkdir(parents=True, exist_ok=True)


async def auth(
    request: Request, authorization: str | None = Header(default=None),
) -> tuple[object, str]:
    rapid = rapidapi_auth.authenticate_rapidapi(request, "mig", valid_tiers=("starter", "builder", "pro"))
    if rapid is not None:
        return rapid, "rapidapi"
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(
            status_code=401,
            detail={
                "error": "missing_api_key",
                "message": "Provide 'Authorization: Bearer mig_...' header. " + _KEY_SIGNUP_HELP["free_key"],
                **_KEY_SIGNUP_HELP,
                "get_free_key_url": "https://market-insight-global.com/docs#get-access",
                "docs_url": "https://market-insight-global.com/docs",
            },
        )
    raw = authorization.partition(" ")[2].strip()
    row = DB.lookup(raw)
    if row is None:
        raise HTTPException(
            401,
            detail={
                "error": "invalid_api_key",
                "message": "Unknown API key.",
                "get_free_key_url": "https://market-insight-global.com/docs#get-access",
            },
        )
    if not row["active"]:
        raise HTTPException(
            403,
            detail={
                "error": "key_disabled",
                "message": "Key disabled. Contact support or re-register.",
                "contact": "support@market-insight-global.com",
            },
        )
    now = datetime.now(timezone.utc)
    tier, principal = row["tier"], row["key_hash"]
    month = now.strftime("%Y-%m")
    limit = mig_monthly_quota.effective_limit(DB.conn, principal, month, TIERS[tier]["monthly_quota"])
    hold = quota_admission.admit(_shared_db, principal, limit, now=int(now.timestamp()))
    if hold is None:
        used = DB.usage(principal, month=month)
        headers = {"Cache-Control": "private, no-store"}
        detail = {
            "error": "quota_exceeded",
            "used": used,
            "quota": limit,
            "upgrade_options": [],
        }
        retry = 1
        if used >= limit:
            next_month = datetime(now.year + (now.month == 12), now.month % 12 + 1, 1, tzinfo=timezone.utc)
            reset = next_month.strftime("%Y-%m-%dT%H:%M:%SZ")
            options = upgrade_options(tier)
            request.state.quota_notice = (principal, tier, now, reset, options)
            checkout_options = quota_upgrade_options(principal, options)
            await asyncio.to_thread(
                mig_traffic_stats.record_quota_denial, DB._path, principal, now,
                mig_traffic_stats.direct_endpoint(request),
            )
            detail.update(
                reason="monthly_exhausted", message=f"Monthly quota exhausted for tier '{tier}'",
                upgrade_options=checkout_options,
                pricing_url=PRICING_URL, resets_on="1st of next month (UTC)",
                resets_at_utc=reset,
            )
            if not options:
                detail["contact"] = SUPPORT_EMAIL
            retry = ceil((next_month - now).total_seconds())
            headers["X-Quota-Reset-At"] = reset
        else:
            detail.update(reason="in_flight", message="Quota is temporarily reserved by in-flight requests. Retry shortly.")
        detail["retry_after_seconds"] = retry
        headers["Retry-After"] = str(retry)
        raise HTTPException(429, detail=detail, headers=headers)
    request.state.quota_hold = hold
    return row, hold.prior_remaining


@app.middleware("http")
async def meter(request: Request, call_next):
    response = await mig_traffic_stats.metered(request, call_next, _shared_db, DB._path)
    if request.url.path.startswith("/v1/sec/watch/"):
        response.headers["Cache-Control"] = "private, no-store"
    if notice := getattr(request.state, "quota_notice", None):
        response.background = BackgroundTask(quota_notices.send, DB._path, *notice)
    return response


_PUBLIC_HOST = "market-insight-global.com"
_PUBLIC_HTML_PATHS = {"/", "/docs", "/pricing", "/bundle", "/terms", "/privacy"}
_RETIRED_HOSTS = {"py-lib-repository.dev", "www.py-lib-repository.dev"}


@app.middleware("http")
async def canonical_public_pages(request: Request, call_next):
    host = request.headers.get("host", "").partition(":")[0].lower().rstrip(".")
    if host in _RETIRED_HOSTS:
        return PlainTextResponse(
            "This site has been retired.\n", status_code=410, headers={"Cache-Control": "no-store"},
        )

    path = request.scope["path"]
    canonical_path = path[:-1] if len(path) > 2 and path.endswith("/") else path
    if canonical_path == "/docs-page":
        canonical_path = "/docs"
    if (
        request.method in {"GET", "HEAD"}
        and host in {_PUBLIC_HOST, f"www.{_PUBLIC_HOST}"}
        and canonical_path in _PUBLIC_HTML_PATHS
        and (request.scope["scheme"] != "https" or host != _PUBLIC_HOST or path != canonical_path)
    ):
        query = request.scope["query_string"].decode("latin-1")
        target = f"https://{_PUBLIC_HOST}{canonical_path}"
        if query:
            target += f"?{query}"
        return RedirectResponse(target, status_code=308, headers={"Cache-Control": "no-store"})
    return await call_next(request)


# ------------------------------------------------------------- endpoints -
def ok(data, **meta):
    return {"ok": True, "data": data, "meta": meta or {}}

def _selfserve_ip_guard(request, conn_):
    from datetime import datetime, timezone
    """Rate-limit free key minting: 5/day per IP.Best-effort; IP from CF/XFF headers."""
    ip = (request.headers.get("x-forwarded-for", request.headers.get("cf-connecting-ip", ""))
          .split(",")[0].strip() or (request.client.host if request.client else "unknown"))
    day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    conn_.execute("""CREATE TABLE IF NOT EXISTS key_ips(day TEXT, ip TEXT, n INT DEFAULT 0,
                     PRIMARY KEY(day, ip))""")
    row = conn_.execute("SELECT n FROM key_ips WHERE day=? AND ip=?", (day, ip)).fetchone()
    if row and row["n"] >= 5:
        raise HTTPException(429, detail={"error": "too_many_free_keys_from_ip",
            "retry": "tomorrow", "note": "paid tiers unaffected"})
    conn_.execute("""INSERT INTO key_ips(day,ip,n) VALUES(?,?,1)
                     ON CONFLICT(day,ip) DO UPDATE SET n=n+1""", (day, ip))
    conn_.commit()


@app.get("/health")
async def health():
    return {"ok": True, "data": {"status": "up", "version": app.version}}


@app.get("/v1/macro/series")
async def macro(request: Request, dataset: str = "CPI", limit: int = 24,
                authpair: tuple = Depends(auth)):
    row, remaining = authpair
    request.state.mig_key = row
    tier_row = TIERS[row["tier"]]
    if limit < 1:
        raise HTTPException(422, detail={"error": "invalid_limit"})
    limit = min(limit, 24 if row["tier"] == "free" else 240)
    ttl = 86400 if row["tier"] == "free" else tier_row["max_freshness_min"] * 60
    data = await pd.macro_series(dataset, limit, ttl_seconds=ttl)
    if "error" in data:
        raise HTTPException(400, detail=data["error"])
    return ok(data, freshness_hours=round(ttl / 3600, 4))


@app.get("/v1/markets/snapshot")
async def markets(request: Request, symbols: str = "SPY,QQQ,BTC-EUR",
                  authpair: tuple = Depends(auth)):
    row, remaining = authpair
    request.state.mig_key = row
    syms = [s.strip().upper() for s in symbols.split(",") if s.strip()][:12 if row["tier"] != "free" else 3]
    ttl_seconds = TIERS[row["tier"]]["max_freshness_min"] * 60
    data = await pd.market_snapshot(syms, ttl_seconds=ttl_seconds)
    return ok(data, max_quote_cache_age_seconds=ttl_seconds)


@app.get("/v1/analytics/yield-curve")
async def curve(request: Request, country: str = "US", authpair: tuple = Depends(auth)):
    row, remaining = authpair
    request.state.mig_key = row
    data = await pd.yield_curve(country, ttl_seconds=TIERS[row["tier"]]["max_freshness_min"] * 60)
    if "error" in data:
        raise HTTPException(400, detail=data["error"])
    return ok(data)


@app.get("/v1/news/sentiment")
async def news(request: Request, hours: int = 24, authpair: tuple = Depends(auth)):
    row, remaining = authpair
    request.state.mig_key = row
    hours = max(1, min(hours, 168))
    data = await pd.news_sentiment(hours=hours, ttl_seconds=TIERS[row["tier"]]["max_freshness_min"] * 60)
    return ok(data, items_visible=len(data.get("items", [])))



# ------------------------------------------------------------- checkout -
@app.post("/checkout/{tier}")
async def checkout(tier: str, request: Request):
    """Create a Stripe Checkout subscription session. Machine-readable reply."""
    checkout_action.require_origin(request, ORIGIN)
    session = await create_checkout(tier, request, list_tiers=True)
    return JSONResponse({"ok": True, "data": session}, headers=stripe_checkout.NO_STORE)


@app.get("/pay/{tier}", include_in_schema=False)
@app.get("/pay/{tier}/upgrade", include_in_schema=False)
async def pay_confirmation(tier: str, request: Request):
    if tier not in CHECKOUT_AMOUNTS:
        raise HTTPException(404, detail={"error": "unknown_tier"}, headers=stripe_checkout.NO_STORE)
    return checkout_action.confirmation(
        os.environ.get("STRIPE_SECRET_KEY", ""), "mig", tier,
        f"Market Insight Global {PLAN_NAMES[tier]}", f"€{PUBLIC_PLANS[tier]['price_eur']} per month", "/pricing",
        upgrade=request.url.path.endswith("/upgrade"),
        terms=paid_catalog.checkout_terms(tier, "mig"),
    )


def _active_checkout_principal(owner):
    with closing(_shared_db()) as db:
        principal = mig_subscriptions._principal(db, owner)
        if principal is not None and db.execute(
            "SELECT 1 FROM api_keys WHERE key_hash=? AND active=1", (principal,),
        ).fetchone():
            return principal
    return None


@app.post("/pay/{tier}", include_in_schema=False)
@app.post("/pay/{tier}/upgrade", include_in_schema=False)
async def pay_submit(tier: str, request: Request):
    upgrade = request.url.path.endswith("/upgrade")
    ref, owner, expiry = await checkout_action.form_intent(
        request, ORIGIN, os.environ.get("STRIPE_SECRET_KEY", ""), "mig", tier, upgrade=upgrade,
        terms=paid_catalog.checkout_terms(tier, "mig"),
    )
    principal = None
    if owner is not None:
        principal = await asyncio.to_thread(_active_checkout_principal, owner)
        if principal is None:
            raise HTTPException(400, detail={"error": "invalid_checkout_link"}, headers=stripe_checkout.NO_STORE)
    session = await create_checkout(
        tier, request, idempotency_key=ref, owner=owner, expires_at=expiry + 31 * 60 if upgrade else None,
    )
    if principal is not None:
        await asyncio.to_thread(
            mig_traffic_stats.record_quota_checkout, DB._path, principal, datetime.now(timezone.utc), session["session_id"],
        )
    return checkout_action.checkout_redirect(session["checkout_url"])


@app.get("/pay-test", include_in_schema=False)
async def pay_test_redirect():
    raise HTTPException(410, detail={"error": "checkout_retired"})

# ------------------------------------------------------------ self-serve -
_SELF_SERVE_RATE: dict[str, float] = {}


from verified_signup_routes import signup_router
app.include_router(signup_router(DB.verified_keys, "mig", include_in_schema=True))
app.include_router(quota_notices.router(DB._path, VIEWS.get_template("quota-unsubscribe.html")))


# --------------------------------------------------------------- admin ---
from fastapi.security import HTTPBasic, HTTPBasicCredentials

security = HTTPBasic(auto_error=False)


def _require_admin(creds: HTTPBasicCredentials | None):
    require_admin(creds, ADMIN_USER, ADMIN_PASS)


@app.post("/admin/issue", include_in_schema=False)
async def admin_issue(tier: str = "free", label: str = "", email: str = "",
                      creds: HTTPBasicCredentials | None = Depends(security)):
    _require_admin(creds)
    key = DB.issue_key(tier=tier, label=label, email=email)
    return {"ok": True, "data": {"api_key": key, "tier": tier}}


@app.post("/admin/tier", include_in_schema=False)
async def admin_set_tier(request: Request,
                         creds: HTTPBasicCredentials | None = Depends(security)):
    _require_admin(creds)  # 401 before body validation
    body = await request.json()
    api_key = body.get("api_key", "")
    tier = body.get("tier", "")
    if not api_key or not tier:
        raise HTTPException(422, detail="api_key and tier required")
    changed = DB.set_tier(api_key, tier)
    if not changed:
        raise HTTPException(404, detail="key not found")
    return {"ok": True, "data": {"tier": tier}}


@app.get("/admin/operational-stats", include_in_schema=False)
async def admin_stats(creds: HTTPBasicCredentials | None = Depends(security)):
    _require_admin(creds)
    return {"ok": True, "data": DB.stats()}









# Stripe webhook (signature-checked when STRIPE_WEBHOOK_SECRET is set)
@app.post("/webhooks/stripe")
async def stripe_webhook(request: Request):
    event = await stripe_checkout.read_event(request, os.environ.get("STRIPE_WEBHOOK_SECRET", ""))
    return await mig_subscriptions.webhook_reply(event, _shared_db, os.environ.get("STRIPE_SECRET_KEY", ""))




@app.api_route("/bundle", methods=["GET", "HEAD"], response_class=HTMLResponse, include_in_schema=False)
def bundle_page():
    return HTMLResponse((STATIC_DIR / "bundle.html").read_text(), headers={"X-Robots-Tag": "noindex"})


# Serve the marketing site
STATIC_DIR = Path(__file__).resolve().parents[1] / "static"




@app.api_route("/", methods=["GET", "HEAD"], response_class=HTMLResponse, include_in_schema=False)
async def home_router():
    return VIEWS.get_template("home.html").render(plans=PUBLIC_PLANS, plan_names=PLAN_NAMES)


@app.api_route("/pricing", methods=["GET", "HEAD"], response_class=HTMLResponse, include_in_schema=False)
def pricing_page():
    return VIEWS.get_template("pricing.html").render(plans=PUBLIC_PLANS, plan_names=PLAN_NAMES)


@app.head("/terms", response_class=HTMLResponse, include_in_schema=False)
@app.get("/terms", response_class=HTMLResponse)
def service_terms():
    return (STATIC_DIR / "templates" / "terms.html").read_text()


@app.head("/privacy", response_class=HTMLResponse, include_in_schema=False)
@app.get("/privacy", response_class=HTMLResponse)
def service_privacy():
    return (STATIC_DIR / "templates" / "privacy.html").read_text()


@app.api_route("/docs", methods=["GET", "HEAD"], response_class=HTMLResponse, include_in_schema=False)
async def docs_page():
    return (STATIC_DIR / "templates" / "docs.html").read_text()


app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


app.include_router(paid_recovery.router(DB._path))

@app.get("/thanks", response_class=HTMLResponse)
async def thanks(session_id: str = ""):
    return await mig_subscriptions.thank_you(_shared_db, session_id, os.environ.get("STRIPE_SECRET_KEY", ""))

# ---- MCP streamable-HTTP transport (/mcp and /v1/mcp) ----
import sys as _sys
_sys.path.insert(0, str(_RUNTIME))
from mcp_transport import email_signup_help, format_tool_path
from portfolio_mcp_transport import _proxy, build_mcp_router
from _shared_mirror import monthly_quota


_MCP_PORT = 8801
_MCP_NAME, _MCP_VER, _MCP_DESC = ('mig-financial-data', '2.0.0', 'Real-time SEC Catalyst & Red-Flag Alpha Tape API and MCP server. Ranks open-market Form 4 insider buys (stripping 10b5-1 sales and grants), 8-K structural red flags (auditor resignations, restatements, C-suite departures, Friday 4PM+ ET drops), and universal YoY XBRL earnings-quality forensics across 10,331 US tickers. Keyless trial: 15 free read-only MCP calls/IP/UTC day.')

from _shared_mirror import sec_insiders, edgar_batch, lei_lookup, lei_candidates, lei_parents, sec_8k, sec_updates, sec_fact_changes
from _shared_mirror import sec_earnings

from _shared_mirror import fred_revision, fred_vintage, sec_watch

_MCP_TOOL_TABLE = [
    {"name": "mig_alpha_tape", "description": "Read the live daily SEC Alpha Tape: open-market Form 4 cluster buys (10b5-1 stripped, scored 0-100) and 8-K structural red flags (4.01, 4.02, 5.02 departures, Friday after-close).", "method": "GET", "path": "/v1/alpha/tape?signal_type={signal_type}&min_score={min_score}&limit={limit}",
     "schema": {"type": "object", "properties": {"signal_type": {"type": "string", "enum": ["all", "cluster_buy", "red_flag_8k"], "default": "all"}, "min_score": {"type": "integer", "minimum": 0, "maximum": 100, "default": 0}, "limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 15}}}, "body": None},
    {"name": "mig_ticker_verdict", "description": "Compact (<800 token) SEC catalyst and red-flag verdict for any US ticker or CIK combining 90d Form 4 conviction, 8-K red flags, and XBRL forensic checks.", "method": "GET", "path": "/v1/alpha/verdict/{issuer}",
     "schema": {"type": "object", "properties": {"issuer": {"type": "string"}}, "required": ["issuer"]}, "body": None},
    {"name": "mig_insider_trades", "description": sec_insiders.DESCRIPTION, "method": "POST", "path": "/v1/sec/insider-transactions",
     "schema": {"type": "object", "properties": {"issuer": {"type": "string"}, "limit": {"type": "integer", "default": 5}}, "required": ["issuer"]}, "body": True},
    {"name": "mig_financials_diff", "description": "Universal SEC XBRL YoY financials and forensic accounting anomaly checks (cash flow divergence, receivables bloat, inventory buildup) for any US public ticker or CIK.", "method": "GET", "path": "/v1/alpha/financials-diff/{issuer}",
     "schema": {"type": "object", "properties": {"issuer": {"type": "string"}}, "required": ["issuer"]}, "body": None},
    {"name": "mig_institutional_diff", "description": edgar_batch.HOLDINGS_DESCRIPTION, "method": "POST", "path": "/v1/sec/13f/compare",
     "schema": edgar_batch.HOLDINGS_SCHEMA, "body": True},
    {"name": "mig_company_resolve", "description": "Resolve a company legal name to GLEIF LEI candidates, or look up an exact 20-char LEI with Level 2 direct and ultimate accounting parent links.", "method": "POST", "path": "/v1/alpha/company-resolve",
     "schema": {"type": "object", "properties": {"lei": {"type": "string"}, "legal_name": {"type": "string"}, "jurisdiction": {"type": "string"}, "include_parents": {"type": "boolean", "default": True}}}, "body": True},
    {"name": "mig_macro_revisions", "description": "Query FRED macro series, US Treasury yield curve inversion flags, or compare two ALFRED quarterly US GDP vintages to eliminate look-ahead bias.", "method": "POST", "path": "/v1/alpha/macro-revisions",
     "schema": {"type": "object", "properties": {"mode": {"type": "string", "enum": ["series", "yield_curve", "gdp_revisions"], "default": "yield_curve"}, "series_id": {"type": "string", "default": "GDP"}, "earlier_as_of": {"type": "string"}, "later_as_of": {"type": "string"}, "observation_start": {"type": "string"}, "observation_end": {"type": "string"}}}, "body": True},
    {"name": "mig_watch", "description": "Create, poll, replay by cursor, or delete a persistent SEC Form 4 and 8-K issuer watchlist (requires API key).", "method": "POST", "path": "/v1/alpha/watch",
     "schema": {"type": "object", "properties": {"action": {"type": "string", "enum": ["register", "check", "replay", "delete"]}, "issuers": {"type": "array", "items": {"type": "string"}}, "watch_id": {"type": "string"}, "cursor": {"type": "integer"}, "limit": {"type": "integer", "default": 20}}, "required": ["action"]}, "body": True},
]

def _mcp_handler(tool, args, caller_key):
    props = (tool.get("schema") or {}).get("properties", {})
    filled = {k: v for k, v in args.items()}
    for k, spec_ in props.items():
        if k not in filled and isinstance(spec_, dict) and "default" in spec_:
            filled[k] = spec_["default"]
    path = format_tool_path(tool["path"], filled)
    out = _proxy(f"http://127.0.0.1:{_MCP_PORT}", path, token=caller_key,
                 payload=filled if tool["body"] else None, internal_mcp_tag=mig_traffic_stats.INTERNAL_TAG)
    return out.get("data", out) if isinstance(out, dict) else out

_build_tools = [{"name": t["name"], "description": t["description"], "inputSchema": t["schema"],
                 "caller_bound": True, "handler": (lambda arguments, caller_key, t=t: _mcp_handler(t, arguments, caller_key))} for t in _MCP_TOOL_TABLE]
_build_tools.append({
    "name": "mig_account_status", "description": monthly_quota.DESCRIPTION, "inputSchema": monthly_quota.SCHEMA,
    "caller_bound": True,
    "handler": lambda arguments, caller_key: monthly_quota.receipt(
        arguments, caller_key, DB.verified_keys, TIERS, limit_for=mig_monthly_quota.effective_limit,
    ),
})
_MCP_MANIFEST = json.loads((Path(__file__).resolve().parents[1] / "sdks" / "mig_data" / "mcp_manifest.json").read_text())
_KEY_SIGNUP_HELP = email_signup_help(_MCP_MANIFEST["server"]["auth"]["free_key_signup"])
_PORTFOLIO_STATS = PortfolioStats(DB._path, "mig", DB.lookup, email_column="stripe_customer",
                                  extra_snapshot=mig_traffic_stats.stats)
app.include_router(_PORTFOLIO_STATS.router())
app.include_router(build_mcp_router(
    _MCP_NAME, _MCP_VER, _MCP_DESC, _MCP_PORT, _build_tools,
    manifest=_MCP_MANIFEST, signup_help=_KEY_SIGNUP_HELP,
    lookup_key=DB.lookup, portfolio_stats=_PORTFOLIO_STATS,
))


# ---- ownership proof files (Grok/Glama, static per Atlas) ----
_GLAMA_JSON = '{"$schema":"https://glama.ai/mcp/schemas/connector.json","claim":"glama_claim_Q6AAcY25nPulVnvCOiu3KagUTXl2RU4E"}'
_REGISTRY_AUTH = 'v=MCPv1; k=ed25519; p=fyXd7wuf/b21VWRq+5UB5IfsLx9wFfHas6R6juB705I='

@app.get("/.well-known/glama.json", include_in_schema=False)
def _glama_json():
    return Response(content=_GLAMA_JSON, media_type="application/json")

@app.get("/.well-known/mcp-registry-auth", include_in_schema=False)
def _registry_auth():
    return Response(content=_REGISTRY_AUTH + "\n", media_type="text/plain")
# ---- SEO: sitemap.xml + robots.txt (shared module) ----
import sys as _sse
_sse.path.insert(0, str(_RUNTIME))
from _runtime.seo import mount_seo_routes as _msr, audit_pages as _audp
import _runtime.seo as _mig_seo
from content_routes import ContentPaths, content_router
_mig_seo._PAGES['mig'] = ContentPaths(STATIC_DIR, _mig_seo._PAGES['mig'])
_SEO_INFO = _msr(app, 'mig')
app.include_router(content_router(STATIC_DIR))



from pydantic import BaseModel, ConfigDict, Field


class InsiderRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    issuer: str = Field(min_length=1, max_length=16)
    limit: int = Field(default=3, strict=True, ge=1, le=sec_insiders.MAX_LIMIT)


_edgar = sec_insiders.Edgardata()
_sec_watches = sec_watch.Watchlists(lambda: DB.conn)
_sec_fact_sources = sec_fact_changes.Sources()
_sec_earnings_sources = sec_fact_changes.Sources()


@app.post("/v1/sec/insider-transactions", description=sec_insiders.DESCRIPTION)
async def insider_transactions(request: Request, body: InsiderRequest, authpair: tuple = Depends(auth)):
    row, _ = authpair
    try:
        issuer = sec_insiders.issuer_value(body.issuer)
        result = await _edgar.lookup(issuer, body.limit)
    except ValueError as error:
        raise HTTPException(400, detail=str(error)) from None
    except sec_insiders.IssuerNotFound:
        raise HTTPException(404, detail="Issuer was not found in SEC data.") from None
    except sec_insiders.IssuerAmbiguous:
        raise HTTPException(409, detail="Ticker matched more than one issuer. Send a CIK.") from None
    except sec_insiders.SourceUnavailable:
        raise HTTPException(503, detail="SEC data is temporarily unavailable.") from None
    request.state.mig_key = row
    return ok(result)


class LeiRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    lei: str = Field(min_length=20,max_length=20)


class LeiCandidatesRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    legal_name: str = Field(min_length=lei_candidates.NAME_MIN, max_length=lei_candidates.NAME_MAX)
    jurisdiction: str | None = Field(default=None, pattern=lei_candidates.JURISDICTION_PATTERN)


class Form4UpdatesRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    issuer: str = Field(min_length=1,max_length=16)
    cursor: str | None = Field(default=None,pattern=edgar_batch.UPDATES_CURSOR_PATTERN)
    limit: int = Field(default=10,strict=True,ge=1,le=edgar_batch.UPDATES_LIMIT)


class Form8KUpdatesRequest(Form4UpdatesRequest):
    cursor: str | None = Field(default=None, pattern=edgar_batch.UPDATES_CURSOR_PATTERN)
    limit: int = Field(default=10, strict=True, ge=1, le=sec_8k.LIMIT)


class SecUpdatesRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    issuer: str = Field(min_length=1, max_length=16)
    form4_cursor: str | None = Field(default=None, pattern=edgar_batch.UPDATES_CURSOR_PATTERN)
    form8k_cursor: str | None = Field(default=None, pattern=edgar_batch.UPDATES_CURSOR_PATTERN)
    form4_limit: int = Field(default=10, strict=True, ge=1, le=edgar_batch.UPDATES_LIMIT)
    form8k_limit: int = Field(default=10, strict=True, ge=1, le=sec_8k.LIMIT)


class SecEarningsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    issuer: str = Field(min_length=1, max_length=16)
    previous_accession: str = Field(pattern=sec_8k.CURSOR_PATTERN)
    current_accession: str = Field(pattern=sec_8k.CURSOR_PATTERN)


class HoldingsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    cik: str = Field(pattern=r"^[0-9]{1,10}$")


class SecFactRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    issuer: str = Field(min_length=1, max_length=16)
    concept: sec_fact_changes.Concept
    comparison: sec_fact_changes.Comparison = "yoy"
    period_end: str | None = Field(default=None, pattern=sec_fact_changes.DATE_PATTERN)
    unit: str = Field(default="USD", pattern=sec_fact_changes.SCHEMA["properties"]["unit"]["pattern"])


class SecFactPacketRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    issuer: str = Field(min_length=1, max_length=16)
    concepts: list[sec_fact_changes.Concept] = Field(min_length=1, max_length=len(sec_fact_changes.CONCEPTS))
    comparison: sec_fact_changes.Comparison = "yoy"
    period_end: str | None = Field(default=None, pattern=sec_fact_changes.DATE_PATTERN)
    unit: str = Field(default="USD", pattern=sec_fact_changes.SCHEMA["properties"]["unit"]["pattern"])


def _batch_issuer(value):
    try:
        return sec_insiders.issuer_value(value)
    except ValueError as error:
        raise HTTPException(400,detail=str(error)) from None


async def _batch_sec(read):
    acquired = False

    async def reserve():
        nonlocal acquired
        await _edgar.concurrency.acquire()
        acquired = True

    try:
        try:
            await asyncio.wait_for(reserve(),timeout=2)
        except asyncio.TimeoutError:
            raise HTTPException(503,detail="SEC lookup is busy. Retry shortly.") from None
        return await read()
    except sec_insiders.IssuerNotFound:
        raise HTTPException(404,detail="Issuer was not found in SEC data.") from None
    except sec_insiders.IssuerAmbiguous:
        raise HTTPException(409,detail="Ticker matched multiple issuers. Send a CIK.") from None
    except sec_insiders.SourceUnavailable:
        raise HTTPException(503,detail="SEC data is temporarily unavailable.") from None
    except ValueError as error:
        raise HTTPException(400,detail=str(error)) from None
    finally:
        if acquired:
            _edgar.concurrency.release()


@app.post("/v1/entities/lei",description=lei_lookup.DESCRIPTION)
async def entity_lei(request: Request, body: LeiRequest, authpair: tuple = Depends(auth)):
    row, _ = authpair
    try:
        lei = lei_lookup.identifier(body.lei)
    except ValueError as error:
        raise HTTPException(400,detail=str(error)) from None
    report = await lei_lookup.lookup(lei)
    request.state.mig_key = row
    return ok(report)


@app.post("/v1/entities/lei/parents", description=lei_parents.DESCRIPTION)
async def entity_parents(request: Request, body: LeiRequest, authpair: tuple = Depends(auth)):
    row, _ = authpair
    try:
        identifier = lei_lookup.identifier(body.lei)
    except ValueError as error:
        raise HTTPException(400, detail=str(error)) from None
    result = await lei_parents.lookup(identifier)
    request.state.mig_key = row
    return ok(result)


@app.post("/v1/entities/lei/candidates", description=lei_candidates.DESCRIPTION)
async def entity_lei_candidates(request: Request, body: LeiCandidatesRequest, authpair: tuple = Depends(auth)):
    row, _ = authpair
    try:
        name = lei_candidates.query_name(body.legal_name)
    except ValueError as error:
        raise HTTPException(400, detail=str(error)) from None
    jurisdiction = body.jurisdiction.upper() if body.jurisdiction else None
    report = await lei_candidates.search(name, jurisdiction)
    request.state.mig_key = row
    return ok(report)


@app.post("/v1/sec/insider-transactions/updates",description=edgar_batch.UPDATES_DESCRIPTION)
async def insider_updates(request: Request, body: Form4UpdatesRequest, authpair: tuple = Depends(auth)):
    row, _ = authpair
    issuer = _batch_issuer(body.issuer)
    report = await _batch_sec(lambda:edgar_batch.updates(_edgar,issuer,body.cursor,body.limit))
    request.state.mig_key = row
    return ok(report)


@app.post("/v1/sec/8k/updates", description=sec_8k.DESCRIPTION)
async def current_report_updates(request: Request, body: Form8KUpdatesRequest, authpair: tuple = Depends(auth)):
    row, _ = authpair
    issuer = _batch_issuer(body.issuer)
    report = await _batch_sec(lambda: sec_8k.updates(_edgar, issuer, body.cursor, body.limit))
    request.state.mig_key = row
    return ok(report)


@app.post("/v1/sec/updates", description=sec_updates.DESCRIPTION)
async def combined_sec_updates(request: Request, body: SecUpdatesRequest, authpair: tuple = Depends(auth)):
    row, _ = authpair
    issuer = _batch_issuer(body.issuer)
    report = await _batch_sec(lambda: sec_updates.updates(
        _edgar, issuer, form4_cursor=body.form4_cursor, form8k_cursor=body.form8k_cursor,
        form4_limit=body.form4_limit, form8k_limit=body.form8k_limit,
    ))
    request.state.mig_key = row
    return ok(report)


@app.post("/v1/sec/watch/register", description=sec_watch.REGISTER)
async def register_sec_watch(request: Request, body: sec_watch.RegisterRequest, authpair: tuple = Depends(auth)):
    actor, _ = authpair
    ciks = await _batch_sec(lambda: sec_watch.resolve(_edgar, body.issuers))
    result = _sec_watches.register(actor, ciks)
    if result["status"] != "watch_limit_reached":
        request.state.mig_key = actor
    return ok(result)


@app.post("/v1/sec/watch/check", description=sec_watch.CHECK)
async def check_sec_watch(request: Request, body: sec_watch.WatchRequest, authpair: tuple = Depends(auth)):
    actor, _ = authpair
    snapshot = _sec_watches.snapshot(actor, body.watch_id)
    checkpoints, receipts, pending = await _batch_sec(lambda: sec_watch.poll(_edgar, snapshot))
    events = _sec_watches.commit(actor, body.watch_id, snapshot, checkpoints, pending)
    if events is None:
        return ok({"status": "check_superseded", "watch_id": body.watch_id, "events": []})
    statuses = [receipt[stream]["status"] for receipt in receipts for stream in sec_watch.STREAMS]
    healthy = sum(status in sec_watch.ADVANCES for status in statuses)
    if healthy:
        request.state.mig_key = actor
    status = "checked" if healthy == len(statuses) else "partial" if healthy else "no_streams_completed"
    return ok({"status": status, "watch_id": body.watch_id, "coverage": "recent_index_by_acceptance_time",
               "issuers": receipts, "events": events})


@app.post("/v1/sec/watch/replay", description=sec_watch.REPLAY)
async def replay_sec_watch(request: Request, body: sec_watch.ReplayRequest, authpair: tuple = Depends(auth)):
    actor, _ = authpair
    result = _sec_watches.replay(actor, body.watch_id, body.cursor, body.limit)
    if result["status"] == "ok":
        request.state.mig_key = actor
    return ok(result)


@app.post("/v1/sec/watch/delete", description=sec_watch.DELETE)
async def delete_sec_watch(body: sec_watch.WatchRequest, authpair: tuple = Depends(auth)):
    actor, _ = authpair
    return ok(_sec_watches.delete(actor, body.watch_id))


@app.post("/v1/sec/facts/compare", description=sec_fact_changes.DESCRIPTION)
async def quarterly_sec_fact_change(request: Request, body: SecFactRequest, authpair: tuple = Depends(auth)):
    row, _ = authpair
    issuer = _batch_issuer(body.issuer)
    try:
        end = sec_fact_changes.period_end_value(body.period_end)
    except ValueError as error:
        raise HTTPException(400, detail=str(error)) from None
    report = await _batch_sec(lambda: sec_fact_changes.compare(
        _edgar, _sec_fact_sources, issuer, concept=body.concept,
        comparison=body.comparison, period_end=end, unit=body.unit,
    ))
    request.state.mig_key = row
    return ok(report)


@app.post("/v1/sec/13f/compare",description=edgar_batch.HOLDINGS_DESCRIPTION)
async def holdings_compare(request: Request, body: HoldingsRequest, authpair: tuple = Depends(auth)):
    row, _ = authpair
    cik = _batch_issuer(body.cik)
    report = await _batch_sec(lambda:edgar_batch.holdings(_edgar,cik))
    request.state.mig_key = row
    return ok(report)


@app.post("/v1/macro/fred-vintage", description=fred_vintage.DESCRIPTION)
async def macro_fred_vintage(request: Request, body: fred_vintage.Request, authpair: tuple = Depends(auth)):
    row, _ = authpair
    try:
        result = await fred_vintage.lookup(body)
    except ValueError as error:
        raise HTTPException(400, detail=str(error)) from None
    request.state.mig_key = row
    return ok(result)


@app.post("/v1/macro/fred-vintage/compare", description=fred_revision.DESCRIPTION)
async def macro_fred_revision_compare(request: Request, body: fred_revision.Request, authpair: tuple = Depends(auth)):
    row, _ = authpair
    try:
        result = await fred_revision.compare(body)
    except ValueError as error:
        raise HTTPException(400, detail=str(error)) from None
    request.state.mig_key = row
    return ok(result)


@app.post("/v1/sec/earnings/compare", description=sec_earnings.DESCRIPTION)
async def earnings_exhibit_compare(request: Request, body: SecEarningsRequest, authpair: tuple = Depends(auth)):
    row, _ = authpair
    issuer = _batch_issuer(body.issuer)
    report = await _batch_sec(lambda: sec_earnings.compare(
        _edgar, _sec_earnings_sources, issuer, body.previous_accession, body.current_accession,
    ))
    request.state.mig_key = row
    return ok(report)


@app.post("/v1/sec/facts/packet", description=sec_fact_changes.PACKET_DESCRIPTION)
async def sec_fact_packet(request: Request, body: SecFactPacketRequest, authpair: tuple = Depends(auth)):
    row, _ = authpair
    issuer = _batch_issuer(body.issuer)
    try:
        period_end = sec_fact_changes.period_end_value(body.period_end)
    except ValueError as error:
        raise HTTPException(400, detail=str(error)) from None
    result = await _batch_sec(lambda: sec_fact_changes.compare_packet(
        _edgar, _sec_fact_sources, issuer, concepts=body.concepts, comparison=body.comparison,
        period_end=period_end, unit=body.unit,
    ))
    request.state.mig_key = row
    return ok(result)


# ---- Move 2: SEC Catalyst & Red-Flag Alpha Tape + Universal XBRL Forensics ----
import alpha_engine
from collections import deque as _alpha_deque
import threading as _alpha_threading
import time as _alpha_time
import anon_mcp_trial as _anon_trial

_PUB_RL_LOCK = _alpha_threading.Lock()
_PUB_RL_BUCKETS: dict[str, _alpha_deque] = {}


def _public_rate_check(request: Request, bucket: str, max_per_min: int) -> None:
    ip = _anon_trial.client_ip(request)
    key = f"{bucket}:{ip}"
    now = _alpha_time.monotonic()
    with _PUB_RL_LOCK:
        if len(_PUB_RL_BUCKETS) > 2048:
            stale = [k for k, dq in _PUB_RL_BUCKETS.items() if not dq or now - dq[-1] > 60.0]
            for k in stale:
                _PUB_RL_BUCKETS.pop(k, None)
        dq = _PUB_RL_BUCKETS.setdefault(key, _alpha_deque())
        while dq and now - dq[0] > 60.0:
            dq.popleft()
        if len(dq) >= max_per_min:
            raise HTTPException(429, detail={"error": "rate_limited", "retry_after_seconds": 60})
        dq.append(now)


@app.get("/public/alpha-tape", include_in_schema=False)
async def public_alpha_tape(request: Request, signal_type: str = "all"):
    _public_rate_check(request, "tape", 30)
    if signal_type not in ("all", "cluster_buy", "red_flag_8k"):
        signal_type = "all"
    data = await asyncio.to_thread(alpha_engine.get_alpha_tape, signal_type=signal_type, limit=8)
    return JSONResponse({"ok": True, "data": data}, headers={"Cache-Control": "public, max-age=120"})


@app.get("/public/ticker-verdict", include_in_schema=False)
async def public_ticker_verdict(request: Request, issuer: str = "NVDA"):
    _public_rate_check(request, "verdict", 12)
    if alpha_engine.resolve_issuer_local(issuer) is None:
        raise HTTPException(404, detail={"error": "unknown_ticker", "message": "Enter a valid US stock ticker (e.g. NVDA, AAPL, MSFT) or 10-digit SEC CIK."})
    try:
        data = await asyncio.to_thread(alpha_engine.compute_ticker_verdict, issuer, public_mode=True)
    except RuntimeError:
        raise HTTPException(429, detail={"error": "busy", "message": "Live SEC lookup budget reached for this minute. Try NVDA or AAPL, or retry shortly."}) from None
    except Exception:
        raise HTTPException(503, detail={"error": "sec_unavailable", "message": "SEC EDGAR is temporarily unavailable."}) from None
    return JSONResponse({"ok": True, "data": data}, headers={"Cache-Control": "public, max-age=300"})


@app.get("/v1/alpha/tape")
async def v1_alpha_tape(request: Request, signal_type: str = "all", min_score: int = 0, limit: int = 15,
                        authpair: tuple = Depends(auth)):
    row, _ = authpair
    if signal_type not in ("all", "cluster_buy", "red_flag_8k"):
        raise HTTPException(422, detail={"error": "invalid_signal_type"})
    cap = 15 if row["tier"] == "free" else 100
    data = await asyncio.to_thread(alpha_engine.get_alpha_tape, signal_type=signal_type, min_score=min_score, limit=min(limit, cap))
    request.state.mig_key = row
    return ok(data)


@app.get("/v1/alpha/verdict/{issuer}")
async def v1_alpha_verdict(request: Request, issuer: str, authpair: tuple = Depends(auth)):
    row, _ = authpair
    if alpha_engine.resolve_issuer_local(issuer) is None:
        raise HTTPException(404, detail={"error": "unknown_issuer", "message": "Ticker or CIK not found in SEC directory."})
    try:
        data = await asyncio.to_thread(alpha_engine.compute_ticker_verdict, issuer, public_mode=False)
    except Exception:
        raise HTTPException(503, detail={"error": "sec_unavailable"}) from None
    request.state.mig_key = row
    return ok(data)


@app.get("/v1/alpha/financials-diff/{issuer}")
async def v1_alpha_financials_diff(request: Request, issuer: str, authpair: tuple = Depends(auth)):
    row, _ = authpair
    resolved = alpha_engine.resolve_issuer_local(issuer)
    if resolved is None:
        raise HTTPException(404, detail={"error": "unknown_issuer", "message": "Ticker or CIK not found in SEC directory."})
    try:
        sub = await asyncio.to_thread(alpha_engine._sec_get_json, f"https://data.sec.gov/submissions/CIK{resolved['cik']}.json", cache_ttl=900)
        sic = str(sub.get("sic") or "")
        data = await asyncio.to_thread(alpha_engine.compute_xbrl_forensics, resolved["cik"], sic=sic)
        data["ticker"] = resolved.get("ticker")
        data["disclaimer"] = alpha_engine.DISCLAIMER
    except Exception:
        raise HTTPException(503, detail={"error": "sec_unavailable"}) from None
    request.state.mig_key = row
    return ok(data)


class AlphaCompanyResolveRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    lei: str | None = Field(default=None, min_length=20, max_length=20)
    legal_name: str | None = Field(default=None, min_length=2, max_length=120)
    jurisdiction: str | None = Field(default=None, min_length=2, max_length=8)
    include_parents: bool = True


@app.post("/v1/alpha/company-resolve")
async def v1_alpha_company_resolve(request: Request, body: AlphaCompanyResolveRequest, authpair: tuple = Depends(auth)):
    row, _ = authpair
    if not body.lei and not body.legal_name:
        raise HTTPException(422, detail={"error": "provide_lei_or_legal_name"})
    try:
        if body.lei:
            entity = await lei_lookup.lookup(body.lei)
            out = {"mode": "exact_lei", "entity": entity}
            if body.include_parents:
                try:
                    out["parents"] = await lei_parents.lookup(body.lei)
                except Exception:
                    out["parents"] = None
        else:
            out = {"mode": "candidates", "results": await lei_candidates.search(body.legal_name, body.jurisdiction)}
    except ValueError as e:
        raise HTTPException(400, detail=str(e)) from None
    except Exception:
        raise HTTPException(503, detail={"error": "gleif_unavailable"}) from None
    request.state.mig_key = row
    return ok(out)


class AlphaMacroRevisionsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mode: str = Field(default="yield_curve", pattern="^(series|yield_curve|gdp_revisions)$")
    series_id: str = Field(default="GDP", min_length=1, max_length=24)
    earlier_as_of: str | None = None
    later_as_of: str | None = None
    observation_start: str | None = None
    observation_end: str | None = None


@app.post("/v1/alpha/macro-revisions")
async def v1_alpha_macro_revisions(request: Request, body: AlphaMacroRevisionsRequest, authpair: tuple = Depends(auth)):
    row, _ = authpair
    tier_row = TIERS[row["tier"]]
    ttl = tier_row["max_freshness_min"] * 60
    if body.mode == "yield_curve":
        data = await pd.yield_curve("US", ttl_seconds=ttl)
    elif body.mode == "series":
        req_id = body.series_id.strip().upper()
        dataset = next((name for name, series in pd.FRED_SERIES.items() if series == req_id), req_id)
        if dataset not in pd.FRED_SERIES:
            raise HTTPException(422, detail={"error": "unsupported_series", "supported": list(pd.FRED_SERIES)})
        limit = 24 if row["tier"] == "free" else 240
        data = await pd.macro_series(dataset, limit, ttl_seconds=86400 if row["tier"] == "free" else ttl)
    else:
        if not (body.earlier_as_of and body.later_as_of and body.observation_start and body.observation_end):
            raise HTTPException(422, detail={"error": "gdp_revisions_requires_dates"})
        try:
            data = await fred_revision.compare(
                body.earlier_as_of, body.later_as_of, body.observation_start, body.observation_end, series_id="GDP",
            )
        except ValueError as e:
            raise HTTPException(400, detail=str(e)) from None
        except Exception:
            raise HTTPException(503, detail={"error": "alfred_unavailable"}) from None
    request.state.mig_key = row
    return ok(data)


class AlphaWatchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: str = Field(pattern="^(register|check|replay|delete)$")
    issuers: list[str] | None = None
    watch_id: str | None = None
    cursor: int | None = None
    limit: int = Field(default=20, ge=1, le=50)


@app.post("/v1/alpha/watch")
async def v1_alpha_watch(request: Request, body: AlphaWatchRequest, authpair: tuple = Depends(auth)):
    row, _ = authpair
    owner = row["key_hash"]
    try:
        if body.action == "register":
            if not body.issuers:
                raise HTTPException(422, detail={"error": "issuers_required"})
            res = await _sec_watches.register(owner, body.issuers)
        elif body.action == "check":
            if not body.watch_id:
                raise HTTPException(422, detail={"error": "watch_id_required"})
            res = await _sec_watches.check(owner, body.watch_id, _edgar)
        elif body.action == "replay":
            if not body.watch_id:
                raise HTTPException(422, detail={"error": "watch_id_required"})
            res = _sec_watches.replay(owner, body.watch_id, cursor=body.cursor, limit=body.limit)
        else:
            if not body.watch_id:
                raise HTTPException(422, detail={"error": "watch_id_required"})
            res = _sec_watches.delete(owner, body.watch_id)
    except ValueError as e:
        raise HTTPException(400, detail=str(e)) from None
    except KeyError:
        raise HTTPException(404, detail={"error": "watch_not_found"}) from None
    except Exception:
        raise HTTPException(503, detail={"error": "watch_unavailable"}) from None
    request.state.mig_key = row
    return ok(res)


openapi_polish.polish_openapi(app, server_url="https://market-insight-global.com", title="Market Insight Global Data API", version="2.0.0")
