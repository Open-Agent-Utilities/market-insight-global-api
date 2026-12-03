# mig-financial-data

Macro & market data API for agents: FRED time series, live index/FX snapshots, yield-curve analytics, news sentiment.

**Live instance:** https://market-insight-global.com (free tier: email-verified free key, no card)

## Quick start
```bash
# Request a one-time email code and save data.challenge_id.
curl -X POST https://market-insight-global.com/keys/self-serve -H 'Content-Type: application/json' -d '{"email":"you@example.com"}'
# Confirm with the returned challenge ID and the code from your mailbox.
curl -X POST https://market-insight-global.com/keys/self-serve/confirm -H 'Content-Type: application/json' \
  -d '{"challenge_id":"CHALLENGE_ID","code":"EMAIL_CODE"}'

# MCP endpoint (streamable-HTTP JSON-RPC: initialize / tools/list / tools/call)
curl -X POST https://market-insight-global.com/mcp -H 'Content-Type: application/json' \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list"}'
```

## Install an MCP client connection

[Setup for Codex, VS Code, and GitHub Copilot](docs/mcp-install.md).

Request a free product key using both signup steps above. Set the environment variable `MIG_FINANCIAL_DATA_MCP_API_KEY` to the returned `data.api_key` value.

For Claude Code, merge this entry into your project's `.mcp.json` and launch the client from that environment.

```json
{
  "mcpServers": {
    "mig-financial-data": {
      "type": "http",
      "url": "https://market-insight-global.com/mcp",
      "headers": {
        "Authorization": "Bearer ${MIG_FINANCIAL_DATA_MCP_API_KEY}"
      }
    }
  }
}
```

Other MCP clients can use the same URL with Streamable HTTP and the `Authorization: Bearer YOUR_API_KEY` header. Supply the key through your client's secret input when available. `initialize` and `tools/list` are public. Tool calls require a product key.

## Deployment shape
- FastAPI gateway (systemd user service) on the VPS, fronted by a Cloudflare Tunnel
- SQLite (WAL) for keys, metering, watches, invoices; Stripe (LIVE) subscriptions for paid tiers
- Port 8801; per-product data dir `/home/hermes/apps/mig/data/`
- Shared MCP transport: `gateway/../_shared/mcp_transport.py` (mirrored here)

## Operations
- `GET /health` — liveness
- `GET /.well-known/mcp-manifest.json` — tool discovery document
- `POST /mcp` — MCP streamable-HTTP transport (protocol 2025-03-26)
- `GET /docs` — OpenAPI docs; `GET /openapi.json` — raw schema

## Status
Live in production since 2026-11-30. All endpoints verified with real upstream data
(FRED, CoinGecko, DefiLlama, crt.sh, RDAP, Internet Archive, public RPCs).

Operated by Open Agents · contact: 6neonedge9@gmail.com

## SEC Form 4 insider transactions

Call `mig_insider_transactions` over MCP or send `{"issuer":"AAPL","limit":3}` to
`POST /v1/sec/insider-transactions` with your MIG key. The issuer may be a ticker
or a SEC CIK. The optional limit is 1–5.

The SEC recent issuer index supplies Form 4 and 4/A filings and original links.
The results include reported derivative and non-derivative transactions and the
original submission date of an amendment when the filing supplies it.
Unparsed documents and source errors remain visible in the filing results.

## Entity and SEC workflows

- `mig_lei_lookup` / `POST /v1/entities/lei` validates an exact LEI and returns
  separate entity and registration status from GLEIF.
- `mig_lei_candidates` / `POST /v1/entities/lei/candidates` finds up to five
  unconfirmed GLEIF candidates for a legal name, optionally within one exact
  legal jurisdiction. Compare the results, then send one chosen LEI to the
  exact lookup. See the [candidate search contract](https://market-insight-global.com/docs-page#lei-candidates).
- `mig_insider_updates` / `POST /v1/sec/insider-transactions/updates` initializes
  an issuer's Form 4 cursor on the first call. Send the cursor on later calls
  and follow `has_more`. Output covers filing metadata from the recent index,
  with amendments as separate records. The cursor follows acceptance time.
  It can miss older filings added later to the recent index.
- `mig_8k_updates` / `POST /v1/sec/8k/updates` initializes and resumes a recent
  8-K/8-K/A cursor for one issuer. It returns SEC acceptance time, reported
  item codes, and filing index links. See the [8-K receipt contract](https://market-insight-global.com/docs-page#8k-updates).
- `mig_sec_updates` / `POST /v1/sec/updates` reads one recent submissions
  index and returns separate Form 4 and 8-K pages. Save each page's cursor
  independently. [Combined poll](https://market-insight-global.com/docs-page#sec-updates)
- `mig_13f_compare` / `POST /v1/sec/13f/compare` compares the latest two original
  holdings filings for one manager CIK. It names visible amendments separately.
  The comparison describes public as-filed positions and values.

## Compare a reported SEC quarterly fact

Call MCP tool `mig_sec_fact_compare` or send the same JSON with your bearer
key to `POST /v1/sec/facts/compare`.

```json
{
  "issuer": "AAPL",
  "concept": "NetIncomeLoss",
  "comparison": "qoq",
  "period_end": "2025-06-28",
  "unit": "USD"
}
```

`qoq` compares consecutive fiscal quarters. `yoy` compares the same
fiscal quarter a year earlier and is the default. Omit `period_end` to
anchor on the latest indexed periodic reporting date. Besides
`NetIncomeLoss`, supported US GAAP concepts are `Revenues` and
`RevenueFromContractWithCustomerExcludingAssessedTax`. The two revenue
tags stay separate. Use the same exact currency for both sides.

A `comparable` receipt includes both exact quarter windows, fiscal labels,
amounts and SEC links under `current.latest` and `previous.latest`.
`original` captures the original fact when present. A later same-period
10-Q/A or 10-K/A can supply `latest`. The two selected filing links
identify the amounts actually used in `change`. The receipt also links
same-period amendments that omit the fact. Monetary amounts and
percentage changes are decimal strings. Percentage change is available
when the prior amount is positive.

The comparison uses the recent SEC submissions index and entity-wide
Company Concept facts. Each source can be cached for up to five minutes.
Transition periods, conflicting contexts, missing directly reported
quarters, and gaps outside the recent index yield `inconclusive` with
typed reasons. The tool keeps the requested anchor, including when a
10-K gives annual rather than stand-alone fourth-quarter data.
