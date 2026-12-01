"""Form 4 and 8-K cursor pages from one SEC submissions index read."""
from datetime import datetime, timezone

import httpx

from . import edgar_batch, sec_8k, sec_insiders as sec

DESCRIPTION = "Poll SEC Form 4 and 8-K filings for one issuer with independent accession cursors."
SCHEMA = {
    "type": "object",
    "required": ["issuer"],
    "additionalProperties": False,
    "properties": {
        "issuer": sec_8k.SCHEMA["properties"]["issuer"],
        "form4_cursor": {"anyOf": [edgar_batch.UPDATES_SCHEMA["properties"]["cursor"], {"type": "null"}]},
        "form8k_cursor": sec_8k.SCHEMA["properties"]["cursor"],
        "form4_limit": edgar_batch.UPDATES_SCHEMA["properties"]["limit"],
        "form8k_limit": sec_8k.SCHEMA["properties"]["limit"],
    },
}


async def updates(edgar, issuer, *, form4_cursor, form8k_cursor, form4_limit, form8k_limit):
    async with httpx.AsyncClient(headers={"User-Agent": sec.USER_AGENT}, timeout=6, follow_redirects=False) as client:
        cik = await edgar.cik(client, issuer)
        source = f"{sec.SEC_DATA}/submissions/CIK{cik}.json"
        payload = await edgar.json(client, source)
        name = edgar_batch._issuer_name(payload, cik)
        try:
            _, form4 = edgar_batch.form4_page(payload, cik, form4_cursor, form4_limit)
        except sec.SourceUnavailable:
            # The issuer identity passed validation. A broken Form 4 index projection
            # can still leave enough data for the independent 8-K page.
            form4 = {"status": "index_incomplete", "filings": [], "next_cursor": form4_cursor,
                     "has_more": None, "unusable_index_rows": None}
        # The 8-K reader reports broken index columns in its own page and handles
        # optional archive failures without losing the filings it indexed.
        _, form8k = await sec_8k.page_from_index(edgar, client, payload, cik, form8k_cursor, form8k_limit)
    return {
        "issuer": {"cik": cik, "name": name},
        "source_url": source,
        "coverage": "recent_index_by_acceptance_time",
        "observed_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "form4": form4,
        "form8k": form8k,
    }
