"""Owner-scoped recent SEC filing watches and durable replay."""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import json
from secrets import token_hex
from typing import Annotated
from xml.etree import ElementTree

from fastapi import HTTPException
import httpx
from pydantic import BaseModel, ConfigDict, Field

from . import sec_insiders as sec, sec_updates

MAX_ISSUERS = 5
MAX_WATCHES = 5
PAGE_SIZE = 5
REPLAY_RETENTION = 250
STREAMS = ("form4", "form8k")
WATCH_ID = "^[a-f0-9]{32}$"
REPLAY_CURSOR = r"^[a-f0-9]{32}\.[0-9]{1,15}$"
ADVANCES = {"initialized", "no_recent_filings", "updates", "no_later_indexed_filings"}

REGISTER = "Save up to five SEC issuers in an owned Form 4 and 8-K watch. The first successful check establishes each baseline."
CHECK = "Check one owned SEC watch for new Form 4 and 8-K filings and save the events for replay."
REPLAY = "Replay saved, source-linked SEC filing events for one owned watch without reading EDGAR."
DELETE = "Delete one owned SEC watch and its saved filing events."


class RegisterRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    issuers: list[Annotated[str, Field(min_length=1, max_length=16)]] = Field(min_length=1, max_length=MAX_ISSUERS)


class WatchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    watch_id: str = Field(pattern=WATCH_ID)


class ReplayRequest(WatchRequest):
    cursor: str | None = Field(default=None, pattern=REPLAY_CURSOR)
    limit: int = Field(default=25, strict=True, ge=1, le=50)


def schema(model):
    return {k: v for k, v in model.model_json_schema().items() if k != "title"}


def utc_now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _cursor(watch_id, sequence):
    return f"{watch_id}.{sequence}"


def _not_found():
    return HTTPException(404, detail="SEC watch not found.")


class Watchlists:
    def __init__(self, connect):
        self.connect = connect
        self.connect().executescript("""
            CREATE TABLE IF NOT EXISTS sec_watches (
                watch_id TEXT PRIMARY KEY, owner_key_hash TEXT NOT NULL, issuers TEXT NOT NULL,
                created_utc TEXT NOT NULL, checkpoints TEXT NOT NULL DEFAULT '{}',
                generation INTEGER NOT NULL DEFAULT 0, last_seq INTEGER NOT NULL DEFAULT 0,
                UNIQUE (owner_key_hash, issuers)
            );
            CREATE TABLE IF NOT EXISTS sec_watch_events (
                watch_id TEXT NOT NULL, seq INTEGER NOT NULL, event_id TEXT NOT NULL, event TEXT NOT NULL,
                PRIMARY KEY (watch_id, seq), UNIQUE (watch_id, event_id)
            );
        """)

    @staticmethod
    def _active(db, actor):
        row = db.execute("""
            SELECT k.active, COALESCE(a.credential_hash, p.credential_hash, k.key_hash) AS credential_hash
            FROM api_keys k LEFT JOIN verified_free_accounts a ON a.principal_hash=k.key_hash
            LEFT JOIN paid_key_credentials p ON p.principal_hash=k.key_hash
            WHERE k.key_hash=?
        """, (actor["key_hash"],)).fetchone()
        if row is None or row["credential_hash"] != actor["credential_hash"]:
            raise HTTPException(401, detail="Unknown API key.")
        if not row["active"]:
            raise HTTPException(403, detail="Key disabled.")

    @staticmethod
    def _owned(db, actor, watch_id):
        row = db.execute("SELECT * FROM sec_watches WHERE watch_id=? AND owner_key_hash=?",
                         (watch_id, actor["key_hash"])).fetchone()
        if row is None:
            raise _not_found()
        return row

    def register(self, actor, ciks):
        issuers = json.dumps(ciks, separators=(",", ":"))
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            self._active(db, actor)
            row = db.execute("SELECT * FROM sec_watches WHERE owner_key_hash=? AND issuers=?",
                             (actor["key_hash"], issuers)).fetchone()
            if row is None:
                count = db.execute("SELECT COUNT(*) FROM sec_watches WHERE owner_key_hash=?",
                                   (actor["key_hash"],)).fetchone()[0]
                if count >= MAX_WATCHES:
                    return {"status": "watch_limit_reached", "watch_limit": MAX_WATCHES}
                watch_id, created = token_hex(16), utc_now()
                db.execute("INSERT INTO sec_watches(watch_id,owner_key_hash,issuers,created_utc) VALUES (?,?,?,?)",
                           (watch_id, actor["key_hash"], issuers, created))
                status = "registered"
            else:
                watch_id, created = row["watch_id"], row["created_utc"]
                status = "existing"
        return {"status": status, "watch_id": watch_id, "issuers": ciks, "created_utc": created,
                "initial_cursor": _cursor(watch_id, 0)}

    def snapshot(self, actor, watch_id):
        with self.connect() as db:
            db.execute("BEGIN")
            self._active(db, actor)
            return self._owned(db, actor, watch_id)

    def commit(self, actor, watch_id, snapshot, checkpoints, events):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            self._active(db, actor)
            current = self._owned(db, actor, watch_id)
            if current["generation"] != snapshot["generation"]:
                return None
            sequence = current["last_seq"]
            inserted = []
            for event in events:
                sequence_candidate = sequence + 1
                record = {**event, "cursor": _cursor(watch_id, sequence_candidate)}
                result = db.execute("""
                    INSERT INTO sec_watch_events(watch_id,seq,event_id,event) VALUES (?,?,?,?)
                    ON CONFLICT(watch_id,event_id) DO NOTHING
                """, (watch_id, sequence_candidate, event["event_id"], json.dumps(record, separators=(",", ":"))))
                if result.rowcount:
                    sequence = sequence_candidate
                    inserted.append(record)
            db.execute("""UPDATE sec_watches SET generation=generation+1, checkpoints=?, last_seq=?
                          WHERE watch_id=? AND owner_key_hash=?""",
                       (json.dumps(checkpoints, separators=(",", ":")), sequence, watch_id, actor["key_hash"]))
            db.execute("DELETE FROM sec_watch_events WHERE watch_id=? AND seq<=?",
                       (watch_id, sequence-REPLAY_RETENTION))
        return inserted

    def replay(self, actor, watch_id, cursor, limit):
        with self.connect() as db:
            db.execute("BEGIN")
            self._active(db, actor)
            watch = self._owned(db, actor, watch_id)
            if cursor is not None and (not cursor.startswith(watch_id+".")
                                       or int(cursor.partition(".")[2]) > watch["last_seq"]):
                raise HTTPException(400, detail="Replay cursor does not belong to this watch or is ahead of its events.")
            floor = max(0, watch["last_seq"]-REPLAY_RETENTION)
            sequence = int(cursor.partition(".")[2]) if cursor is not None else floor
            if sequence < floor:
                return {"status": "cursor_expired", "watch_id": watch_id, "resume_cursor": _cursor(watch_id, floor),
                        "events": [], "has_more": True}
            rows = db.execute("""SELECT seq,event FROM sec_watch_events WHERE watch_id=? AND seq>? ORDER BY seq LIMIT ?""",
                              (watch_id, sequence, limit+1)).fetchall()
        page = rows[:limit]
        return {"status": "ok", "watch_id": watch_id, "events": [json.loads(row["event"]) for row in page],
                "has_more": len(rows)>limit, "next_cursor": _cursor(watch_id, page[-1]["seq"] if page else sequence)}

    def delete(self, actor, watch_id):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            self._active(db, actor)
            self._owned(db, actor, watch_id)
            db.execute("DELETE FROM sec_watch_events WHERE watch_id=?", (watch_id,))
            db.execute("DELETE FROM sec_watches WHERE watch_id=? AND owner_key_hash=?", (watch_id, actor["key_hash"]))
        return {"status": "deleted", "watch_id": watch_id}


async def resolve(edgar, values):
    normalized = sorted({sec.issuer_value(value) for value in values})
    async with httpx.AsyncClient(headers={"User-Agent": sec.USER_AGENT}, timeout=5, follow_redirects=False) as client:
        try:
            async with asyncio.timeout(6):
                return sorted({await edgar.cik(client, value) for value in normalized})
        except TimeoutError:
            raise sec.SourceUnavailable from None


async def _form4_detail(edgar, client, cik, filing):
    try:
        async with asyncio.timeout(2):
            raw = await edgar.get(client, filing["document_url"])
        if len(raw) > 256 * 1024:
            return {"status": "unavailable", "reason": "document_over_budget"}
        result = sec.xml_filing(raw, cik, filing["form"])
    except (TimeoutError, sec.IssuerNotFound, sec.SourceUnavailable):
        return {"status": "unavailable", "reason": "document_unavailable"}
    except (ValueError, UnicodeError, ElementTree.ParseError):
        return {"status": "unavailable", "reason": "document_unparsed"}
    result["transactions_truncated"] = result["transaction_count"] > 20
    result["transactions"] = result["transactions"][:20]
    result["reporting_owners_truncated"] = len(result["reporting_owners"]) > 10
    result["reporting_owners"] = result["reporting_owners"][:10]
    return result


async def _read(edgar, client, cik, cursors):
    source = f"{sec.SEC_DATA}/submissions/CIK{cik}.json"
    try:
        async with asyncio.timeout(4):
            payload = await edgar.json(client, source)
        name, form4, form8k = await sec_updates.pages_from_index(
            edgar, client, payload, cik, cursors=cursors, limits=dict.fromkeys(STREAMS, PAGE_SIZE),
            observed_empty={stream for stream in cursors if cursors[stream] is None}, link_amendments=False,
        )
    except (TimeoutError, sec.IssuerNotFound, sec.SourceUnavailable) as error:
        status = "issuer_not_found" if isinstance(error, sec.IssuerNotFound) else "source_unavailable"
        pages = {stream: {"status": status, "has_more": None, "filings": []} for stream in STREAMS}
        return None, source, pages
    detail_available = True
    for filing in form4["filings"]:
        if not filing["document_url"]:
            filing["detail"] = {"status": "unavailable", "reason": "primary_document_missing"}
        elif detail_available:
            filing["detail"] = await _form4_detail(edgar, client, cik, filing)
            detail_available = False
        else:
            filing["detail"] = {"status": "unavailable", "reason": "detail_budget_exhausted"}
    return name, source, {"form4": form4, "form8k": form8k}


async def poll(edgar, snapshot):
    checkpoints = json.loads(snapshot["checkpoints"])
    receipts, events = [], []
    async with httpx.AsyncClient(headers={"User-Agent": sec.USER_AGENT}, timeout=5, follow_redirects=False) as client:
        for cik in json.loads(snapshot["issuers"]):
            cursors = checkpoints.setdefault(cik, {})
            name, source, pages = await _read(edgar, client, cik, cursors)
            result = {"issuer": {"cik": cik, "name": name}, "source_url": source, "observed_utc": utc_now()}
            for stream, page in pages.items():
                if page["status"] in ADVANCES:
                    cursors[stream] = page["next_cursor"]
                result[stream] = {"status": page["status"], "checkpoint": cursors.get(stream),
                                  "baseline_initialized": stream in cursors, "has_more": page["has_more"]}
                for filing in page["filings"]:
                    events.append({"event_id": f"{cik}:{stream}:{filing['accession']}", "issuer": result["issuer"],
                                   "stream": stream, "source_url": source, "observed_utc": result["observed_utc"],
                                   "filing": filing})
            receipts.append(result)
    return checkpoints, receipts, events
