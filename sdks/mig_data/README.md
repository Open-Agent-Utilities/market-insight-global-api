# mig-data

Python client for [Market Insight Global](https://market-insight-global.com) financial data APIs.

```python
pip install mig-data
```

## Free key (no card)

```python
from mig_data import request_free_key
key = request_free_key("you@example.com")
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
