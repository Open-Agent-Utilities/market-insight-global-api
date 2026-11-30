#!/usr/bin/env python3
"""MIG sentinel: checks gateway health + new paid conversions; alerts via Telegram & logs."""
import json, os, sqlite3, time, urllib.request
from pathlib import Path

TG_TOKEN = os.environ.get("MIG_TG_TOKEN", "")
TG_CHAT = os.environ.get("MIG_TG_CHAT", "8359456196")   # Vyy telegram
STATE = Path.home() / ".hermes/pbn-vault/mig-saas/sentinel_state.json"

def notify(text):
    print(text, flush=True)
    if TG_TOKEN:
        try:
            data = urllib.parse.urlencode({"chat_id": TG_CHAT, "text": text}).encode()
            urllib.request.urlopen(
                f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage", data=data, timeout=15)
        except Exception as e:
            print("tg fail:", e, flush=True)

def main():
    problems = []
    # gateway health (pin CF edge IPs; local resolver unreliable for these zones)
    try:
        import socket as _s
        _orig = _s.getaddrinfo
        try:
            _dj = json.load(urllib.request.urlopen(
                "https://dns.google/resolve?name=market-insight-global.com&type=A", timeout=15))
            _ip = [a["data"] for a in _dj["Answer"] if a["type"] == 1][0]
            _s.getaddrinfo = lambda h, *a, **k: (
                [(2, 1, 6, "", (_ip, a[1] if a else 443))]
                if h == "market-insight-global.com" else _orig(h, *a, **k))
        except Exception:
            pass
        r = urllib.request.urlopen("http://127.0.0.1:8801/health", timeout=15)
        j = json.loads(r.read())
        if not j.get("ok"):
            problems.append("health endpoint returned not-ok")
    except Exception as e:
        # distinguish "local process down" vs "public unreachable" for actionable alerts
        try:
            import urllib.request as _u2
            _u2.urlopen("http://127.0.0.1:8801/health", timeout=8)
            problems.append("LOCAL ok but PUBLIC unreachable (tunnel/CF issue)")
        except Exception:
            problems.append(f"gateway process DOWN: {e!r:.80}")

    db = sqlite3.connect("/home/hermes/apps/mig/data/metering.db")
    db.row_factory = sqlite3.Row
    paid = db.execute("SELECT COUNT(*) c FROM invoices WHERE source='stripe'").fetchone()["c"]
    keys = db.execute("SELECT COUNT(*) c FROM api_keys WHERE active=1").fetchone()["c"]
    month_calls = db.execute(
        "SELECT COALESCE(SUM(calls),0) c FROM usage_month WHERE month=strftime('%Y-%m','now')"
    ).fetchone()["c"]
    db.close()

    prev = json.loads(STATE.read_text()) if STATE.exists() else {"paid": 0, "keys": 0}
    if paid != prev.get("paid"):
        verb = "NEW PAID CONVERSION" if paid > prev.get("paid", 0) else "refund/removal?"
        problems.append(f"💰 {verb}: paid count {prev.get('paid')} -> {paid} (total EUR approx {(paid-1)*19})")
    if keys != prev.get("keys"):
        problems.append(f"key count changed: {prev.get('keys')} -> {keys}")
    STATE.write_text(json.dumps({"paid": paid, "keys": keys}))

    hourly_note = f"[MIG hourly] paid={paid} active_keys={keys} calls_this_month={month_calls}"
    if problems:
        notify("🚨 " + " | ".join(problems))
    else:
        # heartbeat once a day at hour 14 utc to confirm aliveness
        import datetime
        if datetime.datetime.utcnow().hour == 14 and datetime.datetime.utcnow().minute < 5:
            notify("✅ " + hourly_note)

main()
