"""FastAPI gateway — Metered Market & Macro Data API.

Envelope: every response is {"ok": bool, "data": ..., "meta": {...}}.
Auth: Authorization: Bearer mig_xxx. Quotas per calendar month, per tier.
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import Response, HTMLResponse, JSONResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles

from adapters import public_data as pd
from metering import TIERS, MeteringDB

ADMIN_USER = os.environ.get("MIG_ADMIN_USER", "migadmin")
ADMIN_PASS = os.environ.get("MIG_ADMIN_PASS", "")

STATIC_DIR = Path(__file__).resolve().parents[1] / "static"

app = FastAPI(title="Market Insight Global — Data API", version="1.0.0")
app.add_middleware(
    CORSMiddleware, allow_origins=["*"], allow_methods=["GET", "POST"], allow_headers=["*"]
)


# ---- branding ----
import sys as _sb
_RUNTIME = Path(__file__).resolve().parents[2] / "_shared"
if not _RUNTIME.is_dir():
    _RUNTIME = Path(__file__).resolve().parent / "_runtime"
_sb.path.insert(0, str(_RUNTIME))
from branding import mount_brand_routes
import quota_admission, stripe_checkout
from gateway_guard import require_admin
import paid_recovery
from metering import _conn
mount_brand_routes(app, 'mig')

DB = MeteringDB()

def _shared_db():
    return _conn(DB._path)

with DB.conn as _runtime_db:
    quota_admission.initialize(_runtime_db)
    stripe_checkout.initialize(_runtime_db)
    paid_recovery.initialize(_runtime_db)
data_dir = Path(DB._path).parent
data_dir.mkdir(parents=True, exist_ok=True)


async def auth(
    request: Request, authorization: str | None = Header(default=None),
) -> tuple[object, str]:
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(
            status_code=401,
            detail={
                "error": "missing_api_key",
                "message": "Provide 'Authorization: Bearer mig_...' header. " + _KEY_SIGNUP_HELP["free_key"],
                **_KEY_SIGNUP_HELP,
                "get_free_key_url": "https://market-insight-global.com/docs-page#get-access",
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
                "get_free_key_url": "https://market-insight-global.com/docs-page#get-access",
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
    hold = quota_admission.admit(_shared_db, row["key_hash"], TIERS[row["tier"]]["monthly_quota"])
    if hold is None:
        tier_meta = TIERS[row["tier"]]
        upgrade = {
            "error": "quota_exceeded",
            "message": f"Monthly quota exhausted for tier '{row['tier']}'",
            "used": DB.usage(row["key_hash"]),
            "quota": tier_meta["monthly_quota"],
            "upgrade_options": [
                {"tier": t, "price_eur": m["price_eur"], "quota": m["monthly_quota"],
                 "checkout_url": f"https://buy.stripe.com/test_{t}"}
                for t, m in TIERS.items() if m["price_eur"] > 0
            ],
            "resets_on": "1st of next month (UTC)",
        }
        raise HTTPException(429, detail=upgrade)
    request.state.quota_hold = hold
    return row, hold.prior_remaining


@app.middleware("http")
async def meter(request: Request, call_next):
    response = await quota_admission.metered(request, call_next, _shared_db, "mig_key", tier_header="X-MIG-Tier")
    if request.url.path.startswith("/v1/sec/watch/"):
        response.headers["Cache-Control"] = "private, no-store"
    return response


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
    ttl = min(21600, tier_row["max_freshness_min"] * 60)
    data = await pd.macro_series(dataset, limit, ttl_seconds=ttl)
    if "error" in data:
        raise HTTPException(400, detail=data["error"])
    return ok(data, freshness_hours=24 if row["tier"] == "free" else tier_row["max_freshness_min"] / 60)


@app.get("/v1/markets/snapshot")
async def markets(request: Request, symbols: str = "SPY,QQQ,BTC-EUR",
                  authpair: tuple = Depends(auth)):
    row, remaining = authpair
    request.state.mig_key = row
    syms = [s.strip().upper() for s in symbols.split(",") if s.strip()][:12 if row["tier"] != "free" else 3]
    ttl_seconds = min(900, TIERS[row["tier"]]["max_freshness_min"] * 60)
    data = await pd.market_snapshot(syms, ttl_seconds=ttl_seconds)
    return ok(data, max_quote_cache_age_seconds=ttl_seconds)


@app.get("/v1/analytics/yield-curve")
async def curve(request: Request, country: str = "US", authpair: tuple = Depends(auth)):
    row, remaining = authpair
    request.state.mig_key = row
    data = await pd.yield_curve(country, ttl_seconds=min(900, TIERS[row["tier"]]["max_freshness_min"] * 60))
    if "error" in data:
        raise HTTPException(400, detail=data["error"])
    return ok(data)


@app.get("/v1/news/sentiment")
async def news(request: Request, hours: int = 24, authpair: tuple = Depends(auth)):
    row, remaining = authpair
    request.state.mig_key = row
    hours = max(1, min(hours, 168))
    data = await pd.news_sentiment(hours=hours, ttl_seconds=min(1800, TIERS[row["tier"]]["max_freshness_min"] * 60))
    return ok(data, items_visible=len(data.get("items", [])))



# ------------------------------------------------------------- checkout -
TIER_SPECS = {
    "builder": {"amount": 1900, "name": "MIG Builder",
                "description": "50,000 API calls per month, 15-min fresh data"},
    "pro": {"amount": 7900, "name": "MIG Professional",
            "description": "500,000 API calls per month, 5-min fresh data"},
}


@app.post("/checkout/{tier}")
async def checkout(tier: str):
    """Create a Stripe Checkout subscription session. Machine-readable reply."""
    import httpx as _hx
    spec = TIER_SPECS.get(tier)
    if not spec:
        raise HTTPException(404, detail={"error": "unknown_tier",
                                          "valid_tiers": list(TIER_SPECS)})
    sk = os.environ.get("STRIPE_SECRET_KEY", "")
    if not sk:
        raise HTTPException(503, detail={"error": "billing_unconfigured"})
    form = {
        "mode": "subscription",
        "success_url": "https://market-insight-global.com/thanks?session_id={CHECKOUT_SESSION_ID}",
        "cancel_url": "https://market-insight-global.com/#pricing",
        "client_reference_id": tier,
        "metadata[oa_product]": "mig",
        "line_items[0][quantity]": "1",
        "line_items[0][price_data][currency]": "eur",
        "line_items[0][price_data][unit_amount]": str(spec["amount"]),
        "line_items[0][price_data][recurring][interval]": "month",
        "line_items[0][price_data][product_data][name]": spec["name"],
        "line_items[0][price_data][product_data][description]": spec["description"],
    }
    async with _hx.AsyncClient(timeout=30) as cli:
        r = await cli.post("https://api.stripe.com/v1/checkout/sessions",
                           data=form, headers={"Authorization": f"Bearer {sk}"})
    if r.status_code >= 400:
        raise HTTPException(502, detail={"error": "stripe_error", "body": r.text[:200]})
    sess = r.json()
    return {"ok": True, "data": {"session_id": sess["id"], "checkout_url": sess["url"],
                                  "tier": tier, "price_eur": spec["amount"]/100}}







from fastapi.responses import RedirectResponse

@app.get("/pay/{tier}")
async def pay_redirect(tier: str):
    """Stable short link: creates a fresh Checkout session and 302s to Stripe."""
    import httpx as _hx
    spec = TIER_SPECS.get(tier)
    if not spec:
        raise HTTPException(404, detail={"error": "unknown_tier"})
    sk = os.environ.get("STRIPE_SECRET_KEY", "")
    if not sk:
        raise HTTPException(503, detail={"error": "billing_unconfigured"})
    form = {
        "mode": "subscription",
        "success_url": "https://market-insight-global.com/thanks?session_id={CHECKOUT_SESSION_ID}",
        "cancel_url": "https://market-insight-global.com/#pricing",
        "client_reference_id": tier,
        "metadata[oa_product]": "mig",
        "line_items[0][quantity]": "1",
        "line_items[0][price_data][currency]": "eur",
        "line_items[0][price_data][unit_amount]": str(spec["amount"]),
        "line_items[0][price_data][recurring][interval]": "month",
        "line_items[0][price_data][product_data][name]": spec["name"],
        "line_items[0][price_data][product_data][description]": spec["description"],
    }
    async with _hx.AsyncClient(timeout=30) as cli:
        r = await cli.post("https://api.stripe.com/v1/checkout/sessions",
                           data=form, headers={"Authorization": f"Bearer {sk}"})
    if r.status_code >= 400:
        raise HTTPException(502, detail={"error": "stripe_error"})
    return RedirectResponse(r.json()["url"], status_code=303)


@app.get("/pay-test", include_in_schema=False)
async def pay_test_redirect():
    raise HTTPException(410, detail={"error": "checkout_retired"})

# ------------------------------------------------------------ self-serve -
_SELF_SERVE_RATE: dict[str, float] = {}


from verified_signup_routes import signup_router
app.include_router(signup_router(DB.verified_keys, "mig"))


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


@app.get("/admin/stats", include_in_schema=False)
async def admin_stats(creds: HTTPBasicCredentials | None = Depends(security)):
    _require_admin(creds)
    return {"ok": True, "data": DB.stats()}









# Stripe webhook (signature-checked when STRIPE_WEBHOOK_SECRET is set)
@app.post("/webhooks/stripe")
async def stripe_webhook(request: Request):
    event = await stripe_checkout.read_event(request, os.environ.get("STRIPE_WEBHOOK_SECRET", ""))
    return await asyncio.to_thread(stripe_checkout.webhook_reply, event, _shared_db, "mig", _CHECKOUT_AMOUNTS)




@app.get("/bundle", response_class=HTMLResponse, include_in_schema=False)
def bundle_page():
    return (STATIC_DIR / "bundle.html").read_text()


# Serve the marketing site
STATIC_DIR = Path(__file__).resolve().parents[1] / "static"




@app.get("/", response_class=HTMLResponse, include_in_schema=False)
async def home_router(request: Request):
    host = (request.headers.get("host") or "").split(":")[0]
    if "py-lib" in host:
        return (STATIC_DIR / "templates" / "docs.html").read_text()
    return (STATIC_DIR / "templates" / "home.html").read_text()


@app.get("/terms", response_class=HTMLResponse)
def service_terms():
    return (STATIC_DIR / "templates" / "terms.html").read_text()


@app.get("/privacy", response_class=HTMLResponse)
def service_privacy():
    return (STATIC_DIR / "templates" / "privacy.html").read_text()


@app.get("/docs-page", response_class=HTMLResponse)
async def docs_page():
    return (STATIC_DIR / "templates" / "docs.html").read_text()


app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


_CHECKOUT_AMOUNTS = {tier: TIERS[tier]["price_eur"] * 100 for tier in ("builder", "pro")}

app.include_router(paid_recovery.router(DB._path, _CHECKOUT_AMOUNTS))

@app.get("/thanks", response_class=HTMLResponse)
async def thanks(session_id: str = ""):
    return await stripe_checkout.thank_you(_shared_db, "mig", _CHECKOUT_AMOUNTS, "mig_",
        "stripe_customer", session_id, os.environ.get("STRIPE_SECRET_KEY", ""),
        '<p>For a previously issued MIG paid key, confirm a code sent to your billing mailbox using paid key recovery.</p>\n<p>Contact support@market-insight-global.com if your order needs assistance.</p>')

# ---- MCP streamable-HTTP transport (/mcp and /v1/mcp) ----
import sys as _sys
_sys.path.insert(0, str(_RUNTIME))
from mcp_transport import build_mcp_router, _proxy, email_signup_help, format_tool_path
from _shared_mirror import monthly_quota


_MCP_PORT = 8801
_MCP_NAME, _MCP_VER, _MCP_DESC = ('mig-financial-data', '1.13.3', 'FRED, market snapshots, GLEIF legal entity search, lookup, and accounting-parent evidence, SEC filings, and SEC quarterly fact comparisons. SEC fact packets, saved issuer watches, and GDP vintage revision comparisons.')

from _shared_mirror import sec_insiders, edgar_batch, lei_lookup, lei_candidates, lei_parents, sec_8k, sec_updates, sec_fact_changes
from _shared_mirror import sec_earnings

from _shared_mirror import fred_revision, fred_vintage, sec_watch

_MCP_TOOL_TABLE = [
    {"name": "mig_sec_watch_register", "description": sec_watch.REGISTER, "method": "POST",
     "path": "/v1/sec/watch/register", "schema": sec_watch.schema(sec_watch.RegisterRequest), "body": True},
    {"name": "mig_sec_watch_check", "description": sec_watch.CHECK, "method": "POST",
     "path": "/v1/sec/watch/check", "schema": sec_watch.schema(sec_watch.WatchRequest), "body": True},
    {"name": "mig_sec_watch_replay", "description": sec_watch.REPLAY, "method": "POST",
     "path": "/v1/sec/watch/replay", "schema": sec_watch.schema(sec_watch.ReplayRequest), "body": True},
    {"name": "mig_sec_watch_delete", "description": sec_watch.DELETE, "method": "POST",
     "path": "/v1/sec/watch/delete", "schema": sec_watch.schema(sec_watch.WatchRequest), "body": True},
    {"name": "mig_fred_vintage", "description": fred_vintage.DESCRIPTION, "method": "POST",
     "path": "/v1/macro/fred-vintage", "schema": fred_vintage.SCHEMA, "body": True},
    {"name": "mig_fred_revision_compare", "description": fred_revision.DESCRIPTION, "method": "POST",
     "path": "/v1/macro/fred-vintage/compare", "schema": fred_revision.SCHEMA, "body": True},
    {"name": "mig_sec_earnings_compare", "description": sec_earnings.DESCRIPTION, "method": "POST",
     "path": "/v1/sec/earnings/compare", "schema": sec_earnings.SCHEMA, "body": True},
    {"name": "mig_sec_fact_packet", "description": sec_fact_changes.PACKET_DESCRIPTION, "method": "POST",
     "path": "/v1/sec/facts/packet", "schema": sec_fact_changes.PACKET_SCHEMA, "body": True},
    {"name": 'mig_fred', "description": 'FRED macro time series (e.g. GDP, UNRATE, FEDFUNDS)', "method": 'GET', "path": '/v1/macro/series?dataset={dataset}',
     "schema": {'type': 'object', 'properties': {'series_id': {'type': 'string', 'default': 'GDP'}}}, "body": None},
    {"name": 'mig_snapshot', "description": 'Market snapshot: major indices and FX', "method": 'GET', "path": '/v1/markets/snapshot',
     "schema": {'type': 'object'}, "body": None},
    {"name": "mig_insider_transactions", "description": sec_insiders.DESCRIPTION, "method": "POST",
     "path": "/v1/sec/insider-transactions", "schema": sec_insiders.SCHEMA, "body": True},
    {"name":"mig_lei_lookup","description":lei_lookup.DESCRIPTION,"method":"POST",
     "path":"/v1/entities/lei","schema":lei_lookup.SCHEMA,"body":True},
    {"name":"mig_lei_parents","description":lei_parents.DESCRIPTION,"method":"POST",
     "path":"/v1/entities/lei/parents","schema":lei_parents.SCHEMA,"body":True},
    {"name":"mig_lei_candidates","description":lei_candidates.DESCRIPTION,"method":"POST",
     "path":"/v1/entities/lei/candidates","schema":lei_candidates.SCHEMA,"body":True},
    {"name":"mig_insider_updates","description":edgar_batch.UPDATES_DESCRIPTION,"method":"POST",
     "path":"/v1/sec/insider-transactions/updates","schema":edgar_batch.UPDATES_SCHEMA,"body":True},
    {"name":"mig_8k_updates","description":sec_8k.DESCRIPTION,"method":"POST",
     "path":"/v1/sec/8k/updates","schema":sec_8k.SCHEMA,"body":True},
    {"name":"mig_sec_updates","description":sec_updates.DESCRIPTION,"method":"POST",
     "path":"/v1/sec/updates","schema":sec_updates.SCHEMA,"body":True},
    {"name":"mig_sec_fact_compare","description":sec_fact_changes.DESCRIPTION,"method":"POST",
     "path":"/v1/sec/facts/compare","schema":sec_fact_changes.SCHEMA,"body":True},
    {"name":"mig_13f_compare","description":edgar_batch.HOLDINGS_DESCRIPTION,"method":"POST",
     "path":"/v1/sec/13f/compare","schema":edgar_batch.HOLDINGS_SCHEMA,"body":True},
]

def _mcp_handler(tool, args, caller_key):
    props = (tool.get("schema") or {}).get("properties", {})
    filled = {k: v for k, v in args.items()}
    for k, spec_ in props.items():
        if k not in filled and isinstance(spec_, dict) and "default" in spec_:
            filled[k] = spec_["default"]
    if tool["name"] == "mig_fred":
        value = filled.get("series_id")
        if not isinstance(value, str):
            raise ValueError("series_id must be a string")
        requested = value.strip().upper()
        dataset = next((name for name, series in pd.FRED_SERIES.items() if series == requested), requested)
        if dataset not in pd.FRED_SERIES:
            raise ValueError("unsupported series_id. Use GDP, UNRATE, FEDFUNDS, or CPIAUCSL")
        filled["dataset"] = dataset
    path = format_tool_path(tool["path"], filled)
    out = _proxy(f"http://127.0.0.1:{_MCP_PORT}", path, token=caller_key,
                 payload=filled if tool["body"] else None)
    return out.get("data", out) if isinstance(out, dict) else out

_build_tools = [{"name": t["name"], "description": t["description"], "inputSchema": t["schema"],
                 "caller_bound": True, "handler": (lambda arguments, caller_key, t=t: _mcp_handler(t, arguments, caller_key))} for t in _MCP_TOOL_TABLE]
_build_tools.append({
    "name": "mig_quota_status", "description": monthly_quota.DESCRIPTION, "inputSchema": monthly_quota.SCHEMA,
    "caller_bound": True,
    "handler": lambda arguments, caller_key: monthly_quota.receipt(
        arguments, caller_key, DB.verified_keys, TIERS,
    ),
})
_MCP_MANIFEST = json.loads((Path(__file__).resolve().parents[1] / "sdks" / "mig_data" / "mcp_manifest.json").read_text())
_KEY_SIGNUP_HELP = email_signup_help(_MCP_MANIFEST["server"]["auth"]["free_key_signup"])
app.include_router(build_mcp_router(
    _MCP_NAME, _MCP_VER, _MCP_DESC, _MCP_PORT, _build_tools,
    manifest=_MCP_MANIFEST, signup_help=_KEY_SIGNUP_HELP,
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
from seo import mount_seo_routes as _msr, audit_pages as _audp
_SEO_INFO = _msr(app, 'mig')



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
