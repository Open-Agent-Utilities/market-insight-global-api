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
        name, form4, form8k = await pages_from_index(
            edgar, client, payload, cik, cursors={"form4": form4_cursor, "form8k": form8k_cursor},
            limits={"form4": form4_limit, "form8k": form8k_limit},
        )
    return {
        "issuer": {"cik": cik, "name": name},
        "source_url": source,
        "coverage": "recent_index_by_acceptance_time",
        "observed_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "form4": edgar_batch.external_checkpoint(form4),
        "form8k": edgar_batch.external_checkpoint(form8k),
    }



async def pages_from_index(edgar, client, payload, cik, *, cursors, limits,
                           observed_empty=(), link_amendments=True):
    name = edgar_batch._issuer_name(payload, cik)
    try:
        _, form4 = edgar_batch.form4_page(payload, cik, cursors.get("form4"), limits["form4"],
                                         after_empty="form4" in observed_empty)
    except sec.SourceUnavailable:
        # A broken Form 4 projection can leave enough data for an independent 8-K page.
        form4 = {"status": "index_incomplete", "filings": [], "next_cursor": cursors.get("form4"),
                 "has_more": None, "unusable_index_rows": None}
    _, form8k = await sec_8k.page_from_index(
        edgar, client, payload, cik, cursors.get("form8k"), limits["form8k"],
        after_empty="form8k" in observed_empty, link_amendments=link_amendments,
    )
    return name, form4, form8k
