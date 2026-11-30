#!/usr/bin/env python3
"""Weekly MIG business report -> writes to vault; surfaced to owner on chat ping."""
import json, sqlite3, urllib.request, datetime, time
from pathlib import Path

VAULT = Path.home() / ".hermes/pbn-vault/mig-saas/reports"
VAULT.mkdir(parents=True, exist_ok=True)

db = sqlite3.connect("/home/hermes/apps/mig/data/metering.db")
db.row_factory = sqlite3.Row

def row(sql):
    return db.execute(sql).fetchone()

paid = row("SELECT COUNT(*) c FROM invoices WHERE source='stripe'")["c"]
free_keys = row("SELECT COUNT(*) c FROM api_keys WHERE active=1 AND tier='free'")["c"]
builder_keys = row("SELECT COUNT(*) c FROM api_keys WHERE active=1 AND tier='builder'")["c"]
month_calls = row("SELECT COALESCE(SUM(calls),0) c FROM usage_month WHERE month=strftime('%Y-%m','now')")["c"]
all_calls = row("SELECT COALESCE(SUM(calls),0) c FROM usage_month")["c"]
new_emails_week = db.execute(
    "SELECT COUNT(DISTINCT email) c FROM invoices WHERE created_utc >= datetime('now','-7 days')"
).fetchone()["c"]
by_label = db.execute(
    "SELECT ak.tier, ak.label, SUM(um.calls) calls FROM api_keys ak "
    "JOIN usage_month um ON ak.key_hash=um.key_hash GROUP BY ak.key_hash ORDER BY calls DESC LIMIT 8"
).fetchall()
db.close()

stamp = datetime.datetime.utcnow().strftime("%Y-%m-%d")
line = "-" * 50
rep = f"""MIG WEEKLY REPORT — {stamp}
{line}
Paid conversions : {paid}  (threshold 3 by 2027-01-29)
Active keys      : {free_keys} free / {builder_keys} builder
Calls this month : {month_calls:,}   (all-time {all_calls:,})
New emails (7d)  : {new_emails_week}

Most active keys:
"""
for r in by_label:
    rep += f"  {r['tier']:8s} calls={r['calls'] or 0:>5}  {r['label'][:46]}\n"

# trend arrow vs last week's file
files = sorted(VAULT.glob("week-*.json"))
if files:
    try:
        prev = json.loads(files[-1].read_text())
        dpaid = paid - prev.get("paid", 0)
        dcalls = month_calls - prev.get("month_calls", 0)
        rep += f"\nΔ vs last week: paid {dpaid:+d}, calls {dcalls:+d}\n"
    except Exception:
        pass
(VAULT / f"week-{stamp}.json").write_text(json.dumps({"paid": paid, "month_calls": month_calls}))
(VAULT / "LATEST_REPORT.txt").write_text(rep)
print(rep)
