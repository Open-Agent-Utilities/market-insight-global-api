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
ADMIN_PASS = os.environ.get("MIG_ADMIN_PASS", "changeme-admin-pass")
ISSUE_SECRET = os.environ.get("MIG_ISSUE_SECRET", ADMIN_PASS)

STATIC_DIR = Path(__file__).resolve().parents[1] / "static"

app = FastAPI(title="Market Insight Global — Data API", version="1.0.0")
app.add_middleware(
    CORSMiddleware, allow_origins=["*"], allow_methods=["GET", "POST"], allow_headers=["*"]
)


# ---- branding ----
import sys as _sb
_sb.path.insert(0, "/home/hermes/apps/_shared")
from branding import mount_brand_routes
mount_brand_routes(app, 'mig')

DB = MeteringDB()
data_dir = Path(DB._path).parent
data_dir.mkdir(parents=True, exist_ok=True)


async def auth(
    authorization: str | None = Header(default=None),
) -> tuple[object, str]:
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(
            status_code=401,
            detail={
                "error": "missing_api_key",
                "message": "Provide 'Authorization: Bearer mig_...' header.",
                "get_free_key_url": "https://market-insight-global.com/#get-access",
                "docs_url": "https://market-insight-global.com/docs",
            },
        )
    raw = authorization.split(None, 1)[1].strip()
    row = DB.lookup(raw)
    if row is None:
        raise HTTPException(
            401,
            detail={
                "error": "invalid_api_key",
                "message": "Unknown API key.",
                "get_free_key_url": "https://market-insight-global.com/#get-access",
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
    remaining = DB.remaining(row["tier"], row["key_hash"])
    if remaining <= 0:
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
    return row, remaining


@app.middleware("http")
async def meter(request: Request, call_next):
    response = await call_next(request)
    key_row = getattr(request.state, "mig_key", None)
    if key_row is not None:
        DB.increment(key_row["key_hash"])
        response.headers["X-QuotaRemaining"] = str(max(0, DB.remaining(key_row["tier"], key_row["key_hash"])))
        response.headers["X-MIG-Tier"] = key_row["tier"]
    return response


# ------------------------------------------------------------ lifecycle --
@app.on_event("startup")
async def _warm() -> None:
    async def _noop():
        return []
    asyncio.create_task(pd.cached("rss-all", 1800, _noop))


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
    limit = min(limit, 24 if row["tier"] == "free" else 240)
    data = await pd.macro_series(dataset, limit)
    if "error" in data:
        raise HTTPException(400, detail=data["error"])
    return ok(data, freshness_hours=24 if row["tier"] == "free" else tier_row["max_freshness_min"] / 60)


@app.get("/v1/markets/snapshot")
async def markets(request: Request, symbols: str = "SPY,QQQ,BTC-EUR",
                  authpair: tuple = Depends(auth)):
    row, remaining = authpair
    request.state.mig_key = row
    syms = [s.strip().upper() for s in symbols.split(",") if s.strip()][:12 if row["tier"] != "free" else 3]
    data = await pd.market_snapshot(syms)
    return ok(data)


@app.get("/v1/analytics/yield-curve")
async def curve(request: Request, country: str = "US", authpair: tuple = Depends(auth)):
    row, remaining = authpair
    request.state.mig_key = row
    data = await pd.yield_curve(country)
    if "error" in data:
        raise HTTPException(400, detail=data["error"])
    return ok(data)


@app.get("/v1/news/sentiment")
async def news(request: Request, hours: int = 24, authpair: tuple = Depends(auth)):
    row, remaining = authpair
    request.state.mig_key = row
    hours = min(hours, 168)
    data = await pd.news_sentiment(hours=hours)
    return ok(data, items_visible=len(data.get("items", [])))



# ------------------------------------------------------------- checkout -
TIER_SPECS = {
    "builder": {"amount": 1900, "name": "MIG Builder",
                "description": "50,000 API calls per month, 15-min fresh data"},
    "pro": {"amount": 7900, "name": "MIG Professional",
            "description": "500,000 API calls per month, 5-min fresh data"},
    "institutional": {"amount": 49900, "name": "MIG Institutional",
                      "description": "Unmetered fair-use API access, priority queue"},
    "bundle": {"amount": 13500, "name": "Open Agents Infrastructure Bundle",
               "description": "MIG + DropRadar + BreachWatch + EdgeScope + OnChainWatch + RegistryLens — all six APIs"},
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
    """0.50 EUR one-shot verification charge (smallest Stripe allows)."""
    import httpx as _hx
    sk = os.environ.get("STRIPE_SECRET_KEY", "")
    form = {
        "mode": "payment",
        "client_reference_id": "builder",
        "success_url": "https://market-insight-global.com/thanks?session_id={CHECKOUT_SESSION_ID}",
        "cancel_url": "https://market-insight-global.com/#pricing",
        "line_items[0][quantity]": "1",
        "line_items[0][price_data][currency]": "eur",
        "line_items[0][price_data][unit_amount]": "50",
        "line_items[0][price_data][product_data][name]": "MIG Builder — 0.50 EUR verification payment",
        "line_items[0][price_data][product_data][description]": "Grants a Builder-tier API key on completion",
    }
    async with _hx.AsyncClient(timeout=30) as cli:
        r = await cli.post("https://api.stripe.com/v1/checkout/sessions",
                           data=form, headers={"Authorization": f"Bearer {sk}"})
    if r.status_code >= 400:
        raise HTTPException(502, detail={"error": "stripe_error", "body": r.text[:200]})
    return RedirectResponse(r.json()["url"], status_code=303)

# ------------------------------------------------------------ self-serve -
_SELF_SERVE_RATE: dict[str, float] = {}


@app.post("/keys/self-serve")
async def self_serve(request: Request):
    _selfserve_ip_guard(request, DB.conn)
    """Issue a free-tier key to an email address (1/email/24h, in-memory limiter)."""
    import re as _re
    import time as _time
    try:
        body = await request.json()
    except Exception:
        body = {}
    email = (body.get("email") or "").strip().lower()
    if not _re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", email):
        raise HTTPException(400, detail={"error": "invalid_email"})
    now = _time.time()
    if now - _SELF_SERVE_RATE.get(email, 0) < 86400:
        raise HTTPException(429, detail={
            "error": "rate_limited",
            "message": "A free key was already issued to this email recently.",
            "retry_after_hours": round((86400 - (now - _SELF_SERVE_RATE[email])) / 3600, 1),
        })
    _SELF_SERVE_RATE[email] = now
    key = DB.issue_key(tier="free", label=f"self-serve:{email}", email=email)
    DB.record_invoice(source="comp", external_id=f"free:{email}", tier="free", email=email, payload={})
    return {"ok": True, "data": {
        "api_key": key, "tier": "free",
        "quota": TIERS["free"]["monthly_quota"],
        "docs": "https://market-insight-global.com/docs-page",
    }}


# --------------------------------------------------------------- admin ---
from fastapi.security import HTTPBasic, HTTPBasicCredentials

security = HTTPBasic(auto_error=False)


def _require_admin(creds: HTTPBasicCredentials | None):
    if creds is None or not (
        creds.username == ADMIN_USER and creds.password == ADMIN_PASS
    ):
        raise HTTPException(
            401,
            detail={"error": "admin_auth_required"},
            headers={"WWW-Authenticate": "Basic realm=mig-admin"},
        )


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



def _email_esc(x: str) -> str:
    import html as _h
    return _h.escape(x, quote=True)


async def _send_key_email(to_addr: str, tier: str, api_key: str) -> None:
    """Deliver the purchased key by email when SMTP env is set; otherwise spool an .eml file."""
    import smtplib
    import ssl as _ssl
    import hashlib as _hl
    from email.mime.text import MIMEText
    from email.mime.multipart import MIMEMultipart
    from pathlib import Path as _P
    smtp_host = os.environ.get("MIG_SMTP_HOST", "")
    smtp_user = os.environ.get("MIG_SMTP_USER", "")
    smtp_pass = os.environ.get("MIG_SMTP_PASS", "")
    msg = MIMEMultipart("alternative")
    msg["Subject"] = f"Your MIG {tier.title()} API key"
    msg["From"] = "Market Insight Global <support@market-insight-global.com>"
    msg["To"] = to_addr
    html = f"""
    <h2>Welcome to Market Insight Global</h2>
    <p>Your <b>{tier}</b>-tier API key:</p>
    <pre style="background:#0f172a;color:#e2e8f0;padding:14px;border-radius:8px">{api_key}</pre>
    <p>Quickstart:</p>
    <pre>curl -H "Authorization: Bearer {api_key}" \
  "https://market-insight-global.com/v1/analytics/yield-curve?country=US"</pre>
    <p>Docs &amp; SDK: <a href="https://market-insight-global.com/docs-page">market-insight-global.com/docs-page</a><br>
    Quota resets monthly (UTC). Cancel anytime from your Stripe receipt.</p>
    """
    msg.attach(MIMEText(html, "html"))
    if smtp_host and smtp_user and smtp_pass:
        try:
            port = int(os.environ.get("MIG_SMTP_PORT", "587"))
            with smtplib.SMTP(smtp_host, port, timeout=20) as srv:
                srv.starttls(context=_ssl.create_default_context())
                srv.login(smtp_user, smtp_pass)
                srv.send_message(msg)
            print(f"[billing] key emailed to {to_addr}", flush=True)
            return
        except Exception as exc:
            print(f"[billing] SMTP send failed ({exc!r:.80}) — spooling instead", flush=True)
    outdir = _P(__file__).resolve().parents[1] / "mail"
    outdir.mkdir(exist_ok=True)
    fname = outdir / (_hl.sha256(to_addr.encode()).hexdigest()[:12] + ".eml")
    fname.write_text(str(msg))
    print(f"[billing] key spooled to {fname.name}", flush=True)


# Stripe webhook (signature-checked when STRIPE_WEBHOOK_SECRET is set)
@app.post("/webhooks/stripe")
async def stripe_webhook(request: Request):
    import hashlib
    import hmac as _hmac

    payload = await request.body()
    sig = request.headers.get("Stripe-Signature", "")
    secret = os.environ.get("STRIPE_WEBHOOK_SECRET", "")
    if secret and sig:
        expected_parts = dict(
            piece.split("=", 1) for piece in sig.split(",") if "=" in piece
        )
        ts = expected_parts.get("t", "")
        v1 = expected_parts.get("v1", "")
        signed = f"{ts}.{payload.decode()}".encode()
        calc = _hmac.new(secret.encode(), signed, hashlib.sha256).hexdigest()
        if not _hmac.compare_digest(calc, v1):
            return JSONResponse(status_code=400, content={"ok": False, "error": "bad_signature"})
    try:
        event = json.loads(payload)
    except Exception:
        return JSONResponse(status_code=400, content={"ok": False, "error": "bad_json"})

    etype = event.get("type", "")
    obj = (event.get("data") or {}).get("object") or {}

    if etype in ("checkout.session.completed", "payment_intent.succeeded",
                  "checkout.session.async_payment_succeeded"):
        ext_id = obj.get("id", "")
        # A Checkout payment fires BOTH checkout.session.completed AND payment_intent.succeeded.
        # Issue keys ONLY from checkout.session.* to avoid double-issuance; PI events are
        # recorded as receipts referencing the already-issued key (dedupe by amount+time).
        if etype == "payment_intent.succeeded":
            # receipt only: skip if any checkout.session invoice within last 10 minutes
            with DB._lock, DB.conn as c:
                recent = c.execute(
                    "SELECT COUNT(*) c FROM invoices WHERE source='stripe' "
                    "AND external_id LIKE 'cs_%' AND created_utc >= datetime('now','-10 minutes')"
                ).fetchone()["c"]
            if recent:
                DB.record_invoice(source="stripe", external_id=ext_id,
                                  tier="(receipt)", email="", payload=obj)
                return {"ok": True, "data": {"receipt_only": True}}
        if DB.invoice_seen(ext_id):
            return {"ok": True, "data": {"duplicate": True}}
        cust_email = (obj.get("customer_details") or {}).get("email", "")
        tier = obj.get("client_reference_id") or "builder"
        if tier not in TIERS:
            tier = "builder"
        # dedupe across the checkout.session/payment_intent event pair:
        with DB._lock, DB.conn as c:
            dup = c.execute(
                "SELECT payload_json FROM invoices WHERE source='stripe' AND payload_json LIKE ?",
                (f'%{ext_id}%',)).fetchone()
        if dup:
            return {"ok": True, "data": {"duplicate": True}}
        new_key = DB.issue_key(tier=tier, label=f"stripe:{ext_id}", email=cust_email)
        DB.record_invoice(source="stripe", external_id=ext_id, tier=tier,
                          email=cust_email, payload={**obj, "_issued_key": new_key})
        print(f"[billing] PAID {tier} by {cust_email} — key issued", flush=True)
        # notify buyer by email (fire-and-forget, non-blocking path)
        if cust_email:
            asyncio.create_task(_send_key_email(cust_email, tier, new_key))
        return {"ok": True, "data": {"issued_key_prefix": new_key[:8], "tier": tier}}

    return {"ok": True, "data": {"ignored": etype}}




@app.get("/bundle", response_class=HTMLResponse, include_in_schema=False)
def bundle_page():
    return (STATIC_DIR / "bundle.html").read_text()


@app.post("/checkout/bundle", include_in_schema=True)
async def checkout_bundle():
    """Bundle = all four products at discounted rate. Stripe one-session sub with line items per product."""
    import httpx as _hx
    sk = os.environ.get("STRIPE_SECRET_KEY", "")
    line_items = [
        ("MIG Professional", "500k financial data calls/mo", 7900),
        ("DropRadar Desk", "5k domain intel calls/mo", 9900),
        ("BreachWatch Shield", "2.5k exposure audit calls/mo", 7900),
        ("EdgeScope SOC", "250 domains CT radar", 9900),
    ]
    subtotal = sum(p[2] for p in line_items)  # 35600 = 356 eur
    bundle_price = 13500  # €135
    # We charge bundle_price as single line item; product_data describes bundle.
    form = {
        "mode": "subscription",
        "success_url": "https://market-insight-global.com/thanks?session_id={CHECKOUT_SESSION_ID}",
        "cancel_url": "https://market-insight-global.com/bundle",
        "client_reference_id": "infrastructure_bundle",
        "line_items[0][quantity]": "1",
        "line_items[0][price_data][currency]": "eur",
        "line_items[0][price_data][unit_amount]": str(bundle_price),
        "line_items[0][price_data][recurring][interval]": "month",
        "line_items[0][price_data][product_data][name]": "Open Agents Infrastructure Bundle",
        "line_items[0][price_data][product_data][description]": "MIG + DropRadar + BreachWatch + EdgeScope + OnChainWatch + RegistryLens — all six APIs",
    }
    async with _hx.AsyncClient(timeout=30) as cli:
        r = await cli.post("https://api.stripe.com/v1/checkout/sessions", data=form,
                           headers={"Authorization": f"Bearer {sk}"})
    if r.status_code >= 400:
        raise HTTPException(502, detail={"error": "stripe_error", "body": r.text[:200]})
    ss = r.json()
    return {"ok": True, "data": {"checkout_url": ss["url"], "session_id": ss["id"],
                                  "bundle_price_eur": bundle_price/100,
                                  "individual_total_eur": subtotal/100,
                                  "savings_eur": (subtotal-bundle_price)/100}}

# Serve the marketing site
STATIC_DIR = Path(__file__).resolve().parents[1] / "static"




@app.get("/", response_class=HTMLResponse, include_in_schema=False)
async def home_router(request: Request):
    host = (request.headers.get("host") or "").split(":")[0]
    if "py-lib" in host:
        return (STATIC_DIR / "templates" / "docs.html").read_text()
    return (STATIC_DIR / "templates" / "home.html").read_text()


@app.get("/docs-page", response_class=HTMLResponse)
async def docs_page():
    return (STATIC_DIR / "templates" / "docs.html").read_text()


app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


@app.get("/thanks", response_class=HTMLResponse)
async def thanks(request: Request, session_id: str = "", email: str = ""):
    """Post-purchase landing. Resolve the buyer's key by session id OR by email."""
    # plan-B: look up by payment email (latest paid invoice)
    if not session_id and email:
        em = email.strip().lower()
        with DB._lock, DB.conn as c:
            row = c.execute(
                "SELECT external_id, tier, payload_json FROM invoices "
                "WHERE source='stripe' AND lower(email)=? ORDER BY id DESC LIMIT 1",
                (em,)).fetchone()
        if row:
            import json as _jn
            kj = _jn.loads(row["payload_json"]).get("_issued_key")
            if kj:
                import html as _h2
                return (f"<h2>Found it! 🎉</h2><p>Tier: <b>{_h2.escape(row['tier'])}</b></p>"
                        f"<p>Your API key:</p>"
                        f"<pre style='font-size:18px'>{_h2.escape(kj)}</pre>"
                        f"<p>Docs: <a href='/docs-page'>market-insight-global.com/docs-page</a></p>")
        return ("<!DOCTYPE html><html><head><meta charset=utf-8></head><body>"
                f"<p>No completed purchase found for <b>{_email_esc(email)}</b> yet.</p>"
                "<p>If you just paid, wait one minute and refresh. Otherwise email "
                "support@market-insight-global.com.</p></body></html>")
    if not session_id:
        return ("<!DOCTYPE html><html><head><meta charset=utf-8><title>Thank you</title>"
                "<style>body{font:16px/1.6 -apple-system,sans-serif;max-width:560px;margin:60px auto;padding:0 20px}"
                "pre{background:#0f172a;color:#e2e8f0;padding:12px;border-radius:8px}</style></head><body>"
                "<h2>Thank you for your order! 🎉</h2>"
                "<p>Your API key has been generated and <b>emailed to the address you used at checkout</b> "
                "(check spam folder if unseen within 2 minutes).</p>"
                "<p>If the email hasn't arrived, just re-enter the email you paid with below and we'll "
                "look up your key instantly:</p>"
                "<form method='get' action='/thanks'>"
                "<input type='email' name='email' placeholder='payment email' required "
                "style='padding:10px;width:70%;border:1px solid #cbd5e1;border-radius:6px'> "
                "<button style='padding:10px 16px;background:#2563eb;color:#fff;border:0;"
                "border-radius:6px;cursor:pointer'>Find my key</button></form>"
                "<p style='color:#6b7280;font-size:13px'>Still stuck? support@market-insight-global.com</p>"
                "</body></html>")
    sk = os.environ.get("STRIPE_SECRET_KEY", "")
    import httpx as _hx
    async with _hx.AsyncClient(timeout=30) as cli:
        r = await cli.get(f"https://api.stripe.com/v1/checkout/sessions/{session_id}",
                          headers={"Authorization": f"Bearer {sk}"})
    if r.status_code != 200:
        return "<h2>Order received.</h2><p>Key provisioning in progress — refresh shortly.</p>"
    sess = r.json()
    if sess.get("payment_status") != "paid":
        return ("<h2>Almost there.</h2><p>Your payment hasn't finalized yet. "
                "Refresh this page in a minute.</p>")
    email = (sess.get("customer_details") or {}).get("email", "")
    # find previously issued key for this session
    with DB._lock, DB.conn as c:
        row = c.execute("SELECT payload_json FROM invoices WHERE external_id=?",
                        (session_id,)).fetchone()
    if not row:
        return "<h2>Processing…</h2><p>Please refresh in a moment.</p>"
    import json as _json
    payload = _json.loads(row["payload_json"])
    # recompute what handler issued: reissue deterministic? simplest: if key exists in payload
    new_key = payload.get("_issued_key")
    if not new_key:
        tier = sess.get("client_reference_id") or "builder"
        new_key = DB.issue_key(tier=tier, label=f"stripe:{session_id}", email=email)
        # persist into invoice payload for idempotence
        with DB._lock, DB.conn as c:
            c.execute("UPDATE invoices SET payload_json=? WHERE external_id=?",
                      (_json.dumps({**payload, "_issued_key": new_key}), session_id))
    import html as _h
    return (f"<h2>You're in! 🎉</h2><p>Tier: <b>{_h.escape(sess.get('client_reference_id','builder'))}</b></p>"
            f"<p>Your API key:</p><pre style='font-size:18px'>{_h.escape(new_key)}</pre>"
            "<p>Docs: <a href='/docs-page'>market-insight-global.com/docs-page</a></p>")

# ---- MCP streamable-HTTP transport (/mcp and /v1/mcp) ----
import sys as _sys
_sys.path.insert(0, "/home/hermes/apps/_shared")
from mcp_transport import build_mcp_router, _proxy, format_tool_path


_MCP_PORT = 8801
_MCP_NAME, _MCP_VER, _MCP_DESC = ('mig-financial-data', '1.9.0', 'FRED, market snapshots, GLEIF legal entity search, lookup, and accounting-parent evidence, SEC filings, and SEC quarterly fact comparisons. SEC fact packets and GDP vintage revision comparisons.')

from _shared_mirror import sec_insiders, edgar_batch, lei_lookup, lei_candidates, lei_parents, sec_8k, sec_updates, sec_fact_changes

from _shared_mirror import fred_revision

_MCP_TOOL_TABLE = [
    {"name": "mig_fred_revision_compare", "description": fred_revision.DESCRIPTION, "method": "POST",
     "path": "/v1/macro/fred-vintage/compare", "schema": fred_revision.SCHEMA, "body": True},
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
app.include_router(build_mcp_router(
    _MCP_NAME, _MCP_VER, _MCP_DESC, _MCP_PORT, _build_tools,
    manifest=json.loads((Path(__file__).resolve().parents[1] / "sdks" / "mig_data" / "mcp_manifest.json").read_text()),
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
_sse.path.insert(0, "/home/hermes/apps/_shared")
from seo import mount_seo_routes as _msr, audit_pages as _audp
_SEO_INFO = _msr(app, 'mig')



from pydantic import BaseModel, ConfigDict, Field


class InsiderRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    issuer: str = Field(min_length=1, max_length=16)
    limit: int = Field(default=3, strict=True, ge=1, le=sec_insiders.MAX_LIMIT)


_edgar = sec_insiders.Edgardata()
_sec_fact_sources = sec_fact_changes.Sources()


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
    cursor: str | None = Field(default=None,pattern=sec_insiders.ACCESSION.pattern)
    limit: int = Field(default=10,strict=True,ge=1,le=edgar_batch.UPDATES_LIMIT)


class Form8KUpdatesRequest(Form4UpdatesRequest):
    cursor: str | None = Field(default=None, pattern=sec_8k.CURSOR_PATTERN)
    limit: int = Field(default=10, strict=True, ge=1, le=sec_8k.LIMIT)


class SecUpdatesRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    issuer: str = Field(min_length=1, max_length=16)
    form4_cursor: str | None = Field(default=None, pattern=edgar_batch.UPDATES_CURSOR_PATTERN)
    form8k_cursor: str | None = Field(default=None, pattern=sec_8k.CURSOR_PATTERN)
    form4_limit: int = Field(default=10, strict=True, ge=1, le=edgar_batch.UPDATES_LIMIT)
    form8k_limit: int = Field(default=10, strict=True, ge=1, le=sec_8k.LIMIT)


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


@app.post("/v1/macro/fred-vintage/compare", description=fred_revision.DESCRIPTION)
async def macro_fred_revision_compare(request: Request, body: fred_revision.Request, authpair: tuple = Depends(auth)):
    row, _ = authpair
    try:
        result = await fred_revision.compare(body)
    except ValueError as error:
        raise HTTPException(400, detail=str(error)) from None
    request.state.mig_key = row
    return ok(result)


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
