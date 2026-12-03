# mig-data

Python client for [Market Insight Global](https://market-insight-global.com): SEC filings and watches, FRED, GLEIF and market data.

```python
pip install mig-data
```

MCP server (live 1.13.5): https://market-insight-global.com/mcp
Free key by email code, no card: https://market-insight-global.com/docs#get-access

## Free key (no card)

```python
from getpass import getpass
from mig_data import begin_free_key_signup, confirm_free_key_signup

challenge = begin_free_key_signup("you@example.com")
key = confirm_free_key_signup(challenge, getpass("Email verification code: "))
```

## Usage

```python
from mig_data import MIGClient

client = MIGClient(api_key=key)

curve = client.yield_curve()            # US treasuries + inversion flag
cpi = client.macro_series("CPI")        # FRED history
spy = client.market_snapshot(["SPY"])   # live quote + daily change
news = client.news_sentiment(hours=24)  # sentiment gauge
```

Async: `from mig_data import AsyncMIGClient` (same methods, awaited).

Free tier: 500 calls/month, all endpoints, no credit card. Paid tiers from €19/mo
(50k calls, fresher data). Errors: `QuotaExceeded.payload["upgrade_options"]` is
machine-readable when your quota runs dry.
