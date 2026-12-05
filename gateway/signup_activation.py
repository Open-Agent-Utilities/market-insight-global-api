"""Welcome mail and minimal, untrusted signup attribution."""

from contextlib import closing
from email.message import EmailMessage
import json
import re
import smtplib
import ssl
import sqlite3
from urllib.parse import parse_qs, urlsplit


SENDER = "access@verify.market-insight-global.com"
# Rolling 31 UTC day caps. Together with code budgets this limits signup mail to 2,976 attempts.
PRODUCTS = {
    "mig": ("Market Insight Global", "market-insight-global.com", "mig_snapshot", {}, 155),
    "dropradar": ("DropRadar", "consensus-protocol-v4.org", "drop_cl_deletions", {}, 31),
    "breachwatch": ("BreachWatch", "identity-breach-response.org", "bw_audit",
                    {"domain": "identity-breach-response.org"}, 93),
    "edgescope": ("EdgeScope", "edge-compliance-node.org", "esc_subdomains",
                  {"domain": "edge-compliance-node.org"}, 62),
    "onchainwatch": ("OnChain Watch", "digital-asset-mart.org", "ocw_prices", {}, 93),
    "registrylens": ("RegistryLens", "global-transit-authority.org", "rl_lookup",
                     {"domain": "market-insight-global.com"}, 62),
}
UTM_FIELDS = ("utm_source", "utm_medium", "utm_campaign")
LANDING_PATHS = {"/", "/docs", "/docs-page"}
# Slugs only. Reject URLs, addresses, opaque long tokens, and known key prefixes.
UTM_SLUG = re.compile(r"[A-Za-z][A-Za-z0-9]{0,15}(?:[._-][A-Za-z0-9]{1,15})*")
KEY_PREFIX = re.compile(r"(?:mig|dr|drop|bw|esc|es|ocw|rl|stats|sk|pk|bearer)[_-]", re.IGNORECASE)


def attribution(product, body, query, referer):
    fields = {}
    values = {}
    if referer and len(referer) <= 2048:
        try:
            source = urlsplit(referer)
            if (source.scheme == "https" and source.netloc == PRODUCTS[product][1]
                    and source.path in LANDING_PATHS):
                fields["landing_page"] = source.path
                values = parse_qs(source.query, max_num_fields=24)
        except ValueError:
            pass
    for name in UTM_FIELDS:
        value = body.get(name, query.get(name, values.get(name, [None])[-1]))
        if (isinstance(value, str) and len(value) <= 40 and UTM_SLUG.fullmatch(value)
                and not KEY_PREFIX.match(value)):
            fields[name] = value
    return fields


def email_copy(product, key=None):
    name, domain, tool, arguments, _ = PRODUCTS[product]
    url = f"https://{domain}/mcp"
    if key is None:
        key = "YOUR_EXISTING_KEY"
        subject = f"Connect to {name} with your free key"
        opening = (f"You already have a free {name} key. Use the key you saved when "
                   "you got access. Replace YOUR_EXISTING_KEY below with that key.")
    else:
        subject = f"Your {name} free key is ready"
        opening = f"Your free {name} key is ready. Save it somewhere private.\n\nYour key: {key}"
    header = {"Authorization": f"Bearer {key}"}
    cursor = {"mcpServers": {product: {"url": url, "headers": header}}}
    vscode = {"servers": {product: {"type": "http", "url": url, "headers": header}}}
    desktop = {"mcpServers": {product: {
        "command": "npx",
        "args": ["-y", "mcp-remote", url, "--header", "Authorization:${OA_AUTH_HEADER}", "--silent"],
        "env": {"OA_AUTH_HEADER": header["Authorization"]},
    }}}
    call = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": tool, "arguments": arguments}}
    body = (
        f"Hi,\n\n{opening}\n\n"
        f"MCP URL: {url}\nSetup guide: https://{domain}/docs#get-access\n\n"
        "Pick your client and keep the config private. If you already have servers "
        "in a config file, add the new entry alongside them.\n\n"
        f"Cursor (.cursor/mcp.json):\n{json.dumps(cursor, indent=2)}\n\n"
        f"VS Code (.vscode/mcp.json):\n{json.dumps(vscode, indent=2)}\n\n"
        "Claude Desktop (claude_desktop_config.json, with Node.js installed):\n"
        f"{json.dumps(desktop, indent=2)}\n\n"
        "Claude Code (run in your terminal):\n"
        f'claude mcp add --transport http {product} {url} --header "Authorization: Bearer {key}"\n\n'
        f"Once connected, ask your client to run {tool}. The MCP request is:\n"
        f"{json.dumps(call, separators=(',', ':'))}\n\n"
        f"The {name} team\n"
    )
    return subject, body


def send_message(token, name, recipient, subject, body):
    message = EmailMessage()
    message["From"] = f"{name} <{SENDER}>"
    message["To"] = recipient
    message["Subject"] = subject
    message.set_content(body)
    with smtplib.SMTP_SSL("smtp.mx.cloudflare.net", 465, timeout=8, context=ssl.create_default_context()) as smtp:
        smtp.login("api_token", token)
        if smtp.send_message(message):
            raise OSError("Mail recipient refused")


def reserve_welcome_slot(path, limit, now):
    """Count a welcome attempt before SMTP without using verification capacity."""
    with closing(sqlite3.connect(path, timeout=8)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        return reserve_activation_slot(db, limit, now)


def reserve_activation_slot(db, limit, now):
    """Count one welcome or quota email attempt inside the caller's write transaction."""
    day = int(now) // 86400
    db.execute("DELETE FROM oa_welcome_mail_days WHERE utc_day < ?", (day - 30,))
    reserved = db.execute("""INSERT INTO oa_welcome_mail_days
        SELECT ?, 1 WHERE (SELECT coalesce(sum(attempts), 0) FROM oa_welcome_mail_days) < ?
        ON CONFLICT(utc_day) DO UPDATE SET attempts=attempts+1""", (day, limit))
    return reserved.rowcount == 1
