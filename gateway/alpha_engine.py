"""Live SEC Catalyst & Red-Flag Alpha Engine for Market Insight Global (MIG).

Ingests official SEC EDGAR Form 4 XML, Form 8-K submissions, and XBRL companyfacts
with strict anti-noise filtering (10b5-1 negation-safe detection, 4/A deduplication,
distinct-insider cluster scoring, America/New_York Friday-after-close detection,
Item 5.02 departure disambiguation, and SIC-aware XBRL forensic checks).

Informational SEC data and computed signals only, not investment advice.
"""
from __future__ import annotations

import asyncio
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
import json
import math
from pathlib import Path
import re
import sqlite3
import threading
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from zoneinfo import ZoneInfo

SEC_UA = "MarketInsightGlobal/2.0 (support@market-insight-global.com)"
ET_TZ = ZoneInfo("America/New_York")
DISCLAIMER = "Informational SEC data and computed signals only, not investment advice."
DEFAULT_ALPHA_DB = Path(__file__).resolve().parents[1] / "data" / "alpha_tape.db"
TICKER_CACHE_PATH = Path(__file__).resolve().parents[1] / "data" / "sec_company_tickers.json"

_SEC_LOCK = threading.Lock()
_LAST_SEC_CALL = 0.0
_MIN_SEC_INTERVAL = 0.16  # <= 6.2 req/s globally (comfortably under SEC 10 req/s cap)

_MEM_CACHE_LOCK = threading.Lock()
_MEM_CACHE: dict[str, tuple[float, object]] = {}

_PUBLIC_FETCH_LOCK = threading.Lock()
_PUBLIC_FETCH_TIMES: list[float] = []
MAX_PUBLIC_FRESH_FETCHES_PER_MIN = 18

_TICKER_MAP_LOCK = threading.Lock()
_TICKER_MAP: dict[str, dict] = {}
_CIK_MAP: dict[str, dict] = {}
_TICKER_MAP_LOADED_AT = 0.0

# Negation-safe 10b5-1 detection: ignore explicit negations like "not made pursuant to a Rule 10b5-1 plan"
_RE_10B5_MENTION = re.compile(r"\b10b5-?1\b", re.I)
_RE_10B5_NEGATED = re.compile(r"\b(?:not|never|no|non)\s+(?:made\s+|effected\s+|executed\s+)?(?:pursuant\s+to|under)\s+(?:a\s+|any\s+)?(?:rule\s+)?10b5-?1\b", re.I)
_RE_AUTO_NOISE = re.compile(r"\b(?:tax\s+withhold|withholding\s+of\s+shares|rsu\s+vest|restricted\s+stock\s+unit\s+vest|dividend\s+reinvest)\b", re.I)

# 8-K Item classification
CRITICAL_8K_ITEMS = {
    "4.01": ("auditor_change", "Auditor resignation or dismissal", "high"),
    "4.02": ("financial_restatement", "Non-reliance on previously issued financial statements", "high"),
    "1.03": ("bankruptcy", "Bankruptcy or receivership", "high"),
}
WARNING_8K_ITEMS = {
    "5.02": ("executive_change", "Officer or director departure/appointment", "medium"),
    "1.02": ("contract_terminated", "Termination of a material definitive agreement", "medium"),
    "2.05": ("restructuring", "Costs associated with exit or disposal activities", "medium"),
    "2.06": ("material_impairment", "Material impairments", "medium"),
    "3.01": ("delisting_notice", "Notice of delisting or failure to satisfy listing rule", "high"),
}
ALL_FLAGGED_8K_ITEMS = {**CRITICAL_8K_ITEMS, **WARNING_8K_ITEMS}

_RE_502_DEPARTURE = re.compile(
    r"\b(?:resign(?:ed|ation)?|terminat(?:ed|ion)|step(?:ped|ping)\s+down|depart(?:ed|ure|ing)|separat(?:ed|ion)|retir(?:ed|ing|ement)|removed|dismissed)\b",
    re.I,
)
_RE_502_CSO = re.compile(
    r"\b(?:chief\s+executive|ceo|chief\s+financial|cfo|chief\s+accounting|cao|chief\s+operating|coo|president|chairman)\b",
    re.I,
)
_RE_502_ROUTINE = re.compile(
    r"\b(?:elected\s+to\s+the\s+board|appointed\s+as\s+(?:a\s+)?director|compensation\s+plan|bonus\s+plan|incentive\s+plan|employment\s+agreement)\b",
    re.I,
)

REVENUE_TAGS = (
    "RevenueFromContractWithCustomerExcludingAssessedTax",
    "Revenues",
    "RevenueFromContractWithCustomerIncludingAssessedTax",
    "SalesRevenueNet",
    "SalesRevenueGoodsNet",
)
NI_TAGS = ("NetIncomeLoss", "ProfitLoss")
OCF_TAGS = (
    "NetCashProvidedByUsedInOperatingActivities",
    "NetCashProvidedByUsedInOperatingActivitiesContinuingOperations",
)
AR_TAGS = (
    "AccountsReceivableNetCurrent",
    "ReceivablesNetCurrent",
    "AccountsNotesAndLoansReceivableNetCurrent",
)
INV_TAGS = ("InventoryNet", "InventoryFinishedGoodsNetOfReserves")


def _sec_get(url: str, *, timeout: int = 12) -> bytes:
    global _LAST_SEC_CALL
    with _SEC_LOCK:
        wait = _MIN_SEC_INTERVAL - (time.monotonic() - _LAST_SEC_CALL)
        if wait > 0:
            time.sleep(wait)
        _LAST_SEC_CALL = time.monotonic()
    req = urllib.request.Request(url, headers={"User-Agent": SEC_UA, "Accept-Encoding": "identity"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def _sec_get_json(url: str, *, cache_ttl: int = 900, timeout: int = 12) -> dict:
    now = time.monotonic()
    with _MEM_CACHE_LOCK:
        hit = _MEM_CACHE.get(url)
        if hit and hit[0] > now:
            return hit[1]  # type: ignore[return-value]
    data = json.loads(_sec_get(url, timeout=timeout).decode("utf-8", "replace"))
    with _MEM_CACHE_LOCK:
        if len(_MEM_CACHE) > 256:
            expired = [k for k, (exp, _) in _MEM_CACHE.items() if exp <= now]
            for k in expired:
                _MEM_CACHE.pop(k, None)
        _MEM_CACHE[url] = (now + cache_ttl, data)
    return data


def _load_ticker_map(force: bool = False) -> tuple[dict[str, dict], dict[str, dict]]:
    global _TICKER_MAP, _CIK_MAP, _TICKER_MAP_LOADED_AT
    now = time.time()
    if not force and _TICKER_MAP and (now - _TICKER_MAP_LOADED_AT) < 43200:
        return _TICKER_MAP, _CIK_MAP
    with _TICKER_MAP_LOCK:
        if not force and _TICKER_MAP and (now - _TICKER_MAP_LOADED_AT) < 43200:
            return _TICKER_MAP, _CIK_MAP
        raw = None
        if not force and TICKER_CACHE_PATH.is_file():
            age = now - TICKER_CACHE_PATH.stat().st_mtime
            if age < 86400:
                raw = json.loads(TICKER_CACHE_PATH.read_text(encoding="utf-8"))
        if raw is None:
            try:
                body = _sec_get("https://www.sec.gov/files/company_tickers.json", timeout=15)
                TICKER_CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
                TICKER_CACHE_PATH.write_bytes(body)
                raw = json.loads(body.decode("utf-8", "replace"))
            except Exception:
                if TICKER_CACHE_PATH.is_file():
                    raw = json.loads(TICKER_CACHE_PATH.read_text(encoding="utf-8"))
                else:
                    return _TICKER_MAP, _CIK_MAP
        tmap: dict[str, dict] = {}
        cmap: dict[str, dict] = {}
        for item in raw.values():
            tk = str(item.get("ticker", "")).strip().upper()
            cik_num = int(item.get("cik_str", 0))
            if not tk or cik_num <= 0:
                continue
            cik10 = f"{cik_num:010d}"
            rec = {"ticker": tk, "cik": cik10, "title": str(item.get("title", "")).strip()}
            tmap[tk] = rec
            if cik10 not in cmap:
                cmap[cik10] = rec
        _TICKER_MAP = tmap
        _CIK_MAP = cmap
        _TICKER_MAP_LOADED_AT = now
        return _TICKER_MAP, _CIK_MAP


def resolve_issuer_local(issuer: str) -> dict | None:
    """Resolve US ticker or 1-10 digit CIK strictly against local SEC ticker directory (zero EDGAR calls on unknown inputs)."""
    val = (issuer or "").strip().upper()
    if not val or len(val) > 15:
        return None
    tmap, cmap = _load_ticker_map()
    if val in tmap:
        return tmap[val]
    digits = val[3:] if val.startswith("CIK") else val
    if digits.isdigit() and 1 <= len(digits) <= 10:
        cik10 = digits.zfill(10)
        if cik10 in cmap:
            return cmap[cik10]
        return {"ticker": None, "cik": cik10, "title": f"CIK {cik10}"}
    return None


def _db_conn(db_path: Path | str = DEFAULT_ALPHA_DB) -> sqlite3.Connection:
    p = Path(db_path)
    p.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(p), timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    return conn


def init_alpha_db(db_path: Path | str = DEFAULT_ALPHA_DB) -> None:
    with closing(_db_conn(db_path)) as db, db:
        db.executescript(
            """
            CREATE TABLE IF NOT EXISTS seen_accessions (
                accession TEXT PRIMARY KEY,
                form TEXT NOT NULL,
                seen_utc TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS alpha_signals (
                id TEXT PRIMARY KEY,
                signal_type TEXT NOT NULL,
                ticker TEXT,
                cik TEXT NOT NULL,
                company_name TEXT NOT NULL,
                accession TEXT NOT NULL,
                form TEXT NOT NULL,
                filed_date TEXT NOT NULL,
                accepted_utc TEXT NOT NULL,
                friday_after_close INTEGER NOT NULL DEFAULT 0,
                severity TEXT NOT NULL,
                score INTEGER NOT NULL,
                headline TEXT NOT NULL,
                details_json TEXT NOT NULL,
                filing_url TEXT NOT NULL,
                created_utc TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_alpha_signals_time ON alpha_signals(accepted_utc DESC);
            CREATE INDEX IF NOT EXISTS idx_alpha_signals_type ON alpha_signals(signal_type, accepted_utc DESC);
            CREATE INDEX IF NOT EXISTS idx_alpha_signals_cik ON alpha_signals(cik, accepted_utc DESC);
            CREATE TABLE IF NOT EXISTS alpha_form4_trades (
                trade_key TEXT PRIMARY KEY,
                cik TEXT NOT NULL,
                ticker TEXT,
                company_name TEXT NOT NULL,
                accession TEXT NOT NULL,
                is_amendment INTEGER NOT NULL DEFAULT 0,
                owner_cik TEXT NOT NULL,
                owner_name TEXT NOT NULL,
                owner_role TEXT NOT NULL,
                tx_date TEXT NOT NULL,
                accepted_utc TEXT NOT NULL,
                tx_code TEXT NOT NULL,
                ad_code TEXT NOT NULL,
                shares REAL NOT NULL,
                price REAL NOT NULL,
                usd_value REAL NOT NULL,
                post_shares REAL NOT NULL,
                stake_bump_pct REAL,
                is_10b5_1 INTEGER NOT NULL DEFAULT 0,
                filing_url TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_f4_cik_date ON alpha_form4_trades(cik, tx_date DESC);
            CREATE TABLE IF NOT EXISTS alpha_meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS verdict_cache (
                cik TEXT PRIMARY KEY,
                computed_utc INTEGER NOT NULL,
                payload_json TEXT NOT NULL
            );
            """
        )


def _is_friday_after_close(accepted_iso: str) -> bool:
    """Strictly convert EDGAR acceptanceDateTime to America/New_York and flag Friday >= 16:00 ET or weekend."""
    if not accepted_iso:
        return False
    try:
        s = accepted_iso.strip()
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        et = dt.astimezone(ET_TZ)
        if et.weekday() == 4 and et.hour >= 16:
            return True
        if et.weekday() in (5, 6):
            return True
        return False
    except Exception:
        return False


def _xml_text(el, path: str) -> str:
    found = el.find(path) if el is not None else None
    if found is None or found.text is None:
        return ""
    return found.text.strip()


def _parse_float(raw: str) -> float:
    try:
        v = float(raw.replace(",", "").strip())
        return v if math.isfinite(v) else 0.0
    except Exception:
        return 0.0


def _detect_10b5_1(root: ET.Element, tx_el: ET.Element) -> bool:
    """Check <aff10b5One> strictly as 1/true and scan referenced footnotes with negation guard."""
    aff = _xml_text(root, "aff10b5One").lower()
    if aff in ("1", "true"):
        return True
    fn_map: dict[str, str] = {}
    for fn in root.findall("./footnotes/footnote"):
        fid = fn.attrib.get("id", "")
        txt = "".join(fn.itertext()).strip()
        if fid and txt:
            fn_map[fid] = txt
    # Collect footnotes referenced inside this transaction or document-wide
    ref_ids = {f.attrib.get("id", "") for f in tx_el.findall(".//footnoteId") if f.attrib.get("id")}
    texts = [fn_map[fid] for fid in ref_ids if fid in fn_map] or list(fn_map.values())
    for txt in texts:
        if _RE_10B5_MENTION.search(txt) and not _RE_10B5_NEGATED.search(txt):
            return True
    return False


def _role_weight(is_officer: bool, is_director: bool, is_ten_pct: bool, title: str) -> tuple[str, int]:
    t = title.lower()
    if any(k in t for k in ("chief executive", "ceo")):
        return (title or "CEO"), 30
    if any(k in t for k in ("chief financial", "cfo")):
        return (title or "CFO"), 30
    if any(k in t for k in ("president", "chairman", "chief operating", "coo")):
        return (title or "Executive"), 24
    if is_ten_pct:
        return (title or "10% Owner"), 20
    if is_director:
        return (title or "Director"), 18
    if is_officer:
        return (title or "Officer"), 14
    return (title or "Insider"), 10


def _score_buy_conviction(role_wt: int, usd_value: float, stake_bump_pct: float | None, cluster_insiders_14d: int) -> int:
    # Log-scaled cash outlay: $25k -> 8, $100k -> 15, $500k -> 23, $2M+ -> 30
    cash_pts = 0
    if usd_value >= 10_000:
        cash_pts = min(30, max(4, int(round((math.log10(usd_value) - 3.8) * 12))))
    bump_pts = 0
    if stake_bump_pct is not None and stake_bump_pct > 0:
        if stake_bump_pct >= 50:
            bump_pts = 20
        elif stake_bump_pct >= 20:
            bump_pts = 14
        elif stake_bump_pct >= 5:
            bump_pts = 8
        else:
            bump_pts = 4
    cluster_pts = 0
    if cluster_insiders_14d >= 3:
        cluster_pts = 30
    elif cluster_insiders_14d == 2:
        cluster_pts = 20
    return max(10, min(100, role_wt + cash_pts + bump_pts + cluster_pts))


def _filing_url(cik: str, accession: str, primary_doc: str = "") -> str:
    cik_int = str(int(cik)) if cik.isdigit() else cik
    acc_nodash = accession.replace("-", "")
    if primary_doc:
        clean_doc = primary_doc.split("/")[-1]
        return f"https://www.sec.gov/Archives/edgar/data/{cik_int}/{acc_nodash}/{clean_doc}"
    return f"https://www.sec.gov/Archives/edgar/data/{cik_int}/{acc_nodash}/{accession}-index.htm"


def parse_form4_xml(raw_xml: bytes, *, accession: str, is_amendment: bool, accepted_utc: str, fallback_url: str) -> list[dict]:
    """Parse Form 4 XML with Carbon's anti-noise rules (10b5-1 guard, Code P + A + price>0, distinct owner CIK)."""
    try:
        root = ET.fromstring(raw_xml)
    except ET.ParseError:
        return []
    issuer_cik_raw = _xml_text(root, "./issuer/issuerCik")
    if not issuer_cik_raw.isdigit():
        return []
    cik = issuer_cik_raw.zfill(10)
    ticker = _xml_text(root, "./issuer/issuerTradingSymbol").upper()
    if ticker in ("NONE", "N/A", "NA", ""):
        _, cmap = _load_ticker_map()
        ticker = (cmap.get(cik) or {}).get("ticker") or ""
    company_name = _xml_text(root, "./issuer/issuerName") or ticker or f"CIK {cik}"

    owners = root.findall("./reportingOwner")
    if not owners:
        return []
    owner = owners[0]
    owner_cik = _xml_text(owner, "./reportingOwnerId/rptOwnerCik").zfill(10) if _xml_text(owner, "./reportingOwnerId/rptOwnerCik").isdigit() else _xml_text(owner, "./reportingOwnerId/rptOwnerName")
    owner_name = _xml_text(owner, "./reportingOwnerId/rptOwnerName") or "Reporting Owner"
    rel = owner.find("./reportingOwnerRelationship")
    is_dir = _xml_text(rel, "isDirector").lower() in ("1", "true")
    is_off = _xml_text(rel, "isOfficer").lower() in ("1", "true")
    is_ten = _xml_text(rel, "isTenPercentOwner").lower() in ("1", "true")
    title = _xml_text(rel, "officerTitle")
    role_label, _ = _role_weight(is_off, is_dir, is_ten, title)

    trades: list[dict] = []
    for idx, tx in enumerate(root.findall("./nonDerivativeTable/nonDerivativeTransaction")):
        tx_code = _xml_text(tx, "./transactionCoding/transactionCode").upper()
        # Keep ONLY open-market purchases (P) and open-market sales (S); strip F/M/A/G/J/C/etc.
        if tx_code not in ("P", "S"):
            continue
        ad_code = _xml_text(tx, "./transactionAmounts/transactionAcquiredDisposedCode/value").upper()
        shares = _parse_float(_xml_text(tx, "./transactionAmounts/transactionShares/value"))
        price = _parse_float(_xml_text(tx, "./transactionAmounts/transactionPricePerShare/value"))
        if shares <= 0 or price <= 0:
            continue
        if tx_code == "P" and ad_code != "A":
            continue
        if tx_code == "S" and ad_code != "D":
            continue
        tx_date = _xml_text(tx, "./transactionDate/value")
        post_shares = _parse_float(_xml_text(tx, "./postTransactionAmounts/sharesOwnedFollowingTransaction/value"))
        ownership_nature = _xml_text(tx, "./ownershipNature/directOrIndirectOwnership/value").upper()
        is_10b5 = _detect_10b5_1(root, tx)

        # Safe stake bump calculation (only when direct or valid positive pre_shares)
        stake_bump = None
        if tx_code == "P" and ownership_nature != "I" and post_shares > shares:
            pre_shares = post_shares - shares
            if pre_shares >= 100:
                stake_bump = round((shares / pre_shares) * 100.0, 2)

        usd_value = round(shares * price, 2)
        # Deduplication key: same issuer + owner + date + code + shares + price deduplicates 4/A amendments
        trade_key = f"{cik}:{owner_cik}:{tx_date}:{tx_code}:{int(round(shares))}:{round(price, 2)}"
        trades.append({
            "trade_key": trade_key,
            "cik": cik,
            "ticker": ticker or None,
            "company_name": company_name,
            "accession": accession,
            "is_amendment": 1 if is_amendment else 0,
            "owner_cik": owner_cik,
            "owner_name": owner_name,
            "owner_role": role_label,
            "tx_date": tx_date,
            "accepted_utc": accepted_utc,
            "tx_code": tx_code,
            "ad_code": ad_code,
            "shares": shares,
            "price": price,
            "usd_value": usd_value,
            "post_shares": post_shares,
            "stake_bump_pct": stake_bump,
            "is_10b5_1": 1 if is_10b5 else 0,
            "filing_url": fallback_url,
        })
    return trades


def _fetch_form4_xml_for_filing(cik: str, accession: str) -> tuple[bytes | None, str]:
    """Fetch primary raw Form 4 XML file from filing index JSON."""
    cik_int = str(int(cik))
    acc_nodash = accession.replace("-", "")
    idx_url = f"https://www.sec.gov/Archives/edgar/data/{cik_int}/{acc_nodash}/index.json"
    idx = _sec_get_json(idx_url, cache_ttl=3600, timeout=10)
    items = idx.get("directory", {}).get("item", [])
    xml_name = None
    for it in items:
        nm = str(it.get("name", ""))
        if nm.lower().endswith(".xml") and "xsl" not in nm.lower() and not nm.lower().startswith("r") and nm.lower() != "filingsummary.xml":
            xml_name = nm
            break
    if not xml_name:
        return None, _filing_url(cik, accession)
    doc_url = f"https://www.sec.gov/Archives/edgar/data/{cik_int}/{acc_nodash}/{xml_name}"
    return _sec_get(doc_url, timeout=10), _filing_url(cik, accession, xml_name)


def _fetch_atom_entries(form_type: str, pages: int = 1, count: int = 80) -> list[dict]:
    """Paginate SEC EDGAR getcurrent Atom feed cleanly."""
    ns = {"a": "http://www.w3.org/2005/Atom"}
    entries: list[dict] = []
    for page in range(pages):
        start = page * count
        owner_param = "&owner=only" if form_type == "4" else ""
        url = f"https://www.sec.gov/cgi-bin/browse-edgar?action=getcurrent&type={form_type}{owner_param}&start={start}&count={count}&output=atom"
        raw = _sec_get(url, timeout=12)
        root = ET.fromstring(raw)
        for entry in root.findall("a:entry", ns):
            title = entry.findtext("a:title", "", ns).strip()
            link_el = entry.find("a:link", ns)
            href = link_el.attrib.get("href", "") if link_el is not None else ""
            updated = entry.findtext("a:updated", "", ns).strip()
            summary = entry.findtext("a:summary", "", ns).strip()
            acc_match = re.search(r"(\d{10}-\d{2}-\d{6})", href + " " + entry.findtext("a:id", "", ns))
            cik_match = re.search(r"/data/(\d+)/", href)
            if not acc_match or not cik_match:
                continue
            form = title.split(" - ", 1)[0].strip() if " - " in title else form_type
            entries.append({
                "form": form,
                "title": title,
                "cik": cik_match.group(1).zfill(10),
                "accession": acc_match.group(1),
                "updated": updated,
                "summary": summary,
                "href": href,
            })
    return entries


def _classify_8k_items(items: list[str], summary_text: str, friday_after_close: bool) -> tuple[str, int, str, list[dict]] | None:
    """Return (severity, score, headline, matched_items) if 8-K contains material red-flag items."""
    matched: list[dict] = []
    max_sev = "low"
    score = 0
    for code in items:
        code = code.strip()
        if code not in ALL_FLAGGED_8K_ITEMS:
            continue
        tag, label, sev = ALL_FLAGGED_8K_ITEMS[code]
        if code == "5.02":
            # Strip SEC Item 5.02 boilerplate heading and SIGNATURES block so the form title "Departure of Directors..." never false-positives!
            clean_502 = re.sub(
                r"departure\s+of\s+directors\s+or\s+(?:certain\s+|principal\s+)?officers(?:\s*;\s*election\s+of\s+directors)?(?:\s*;\s*appointment\s+of\s+certain\s+officers)?(?:\s*;\s*compensatory\s+arrangements\s+of\s+certain\s+officers)?",
                " ",
                summary_text or "",
                flags=re.I,
            )
            clean_502 = re.split(r"\bSIGNATURES\b", clean_502, maxsplit=1)[0]
            has_dep = bool(_RE_502_DEPARTURE.search(clean_502))
            has_cso = bool(_RE_502_CSO.search(clean_502))
            has_routine = bool(_RE_502_ROUTINE.search(clean_502))
            if has_routine and not has_dep:
                continue
            if has_dep and has_cso:
                label = "C-suite departure or resignation (Item 5.02)"
                sev = "high"
                score += 42
            elif has_dep:
                label = "Officer/director departure (Item 5.02)"
                sev = "medium"
                score += 28
            else:
                # Item 5.02 without confirmed departure wording: low-severity governance note only
                label = "Executive/director governance notice (Item 5.02)"
                sev = "low"
                score += 18
        elif code in ("4.01", "4.02", "1.03", "3.01"):
            score += 55
        else:
            score += 32
        matched.append({"item": code, "tag": tag, "label": label, "severity": sev})
        if sev == "high":
            max_sev = "high"
        elif sev == "medium" and max_sev != "high":
            max_sev = "medium"
    if not matched:
        return None
    if friday_after_close:
        score += 18
    score = min(100, score)
    top_labels = ", ".join(m["label"] for m in matched[:2])
    if friday_after_close:
        top_labels += " [Friday after-close]"
    return max_sev, score, top_labels, matched


def _extract_8k_items_from_summary(summary: str) -> list[str]:
    # Atom 8-K summaries include e.g. "Item 5.02: Departure of Directors..." or "Items: 5.02, 9.01"
    return sorted(set(re.findall(r"\b([1-9]\.\d{2})\b", summary or "")))


def refresh_alpha_tape(db_path: Path | str = DEFAULT_ALPHA_DB, *, max_form4_scan: int = 35, max_8k_scan: int = 60) -> dict:
    """Ingest fresh Form 4 & 8-K filings from official SEC EDGAR into SQLite alpha_tape.db."""
    init_alpha_db(db_path)
    tmap, cmap = _load_ticker_map()
    now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
    stats = {"form4_scanned": 0, "form4_trades_saved": 0, "form8k_scanned": 0, "red_flags_saved": 0, "cluster_buys_saved": 0}

    with closing(_db_conn(db_path)) as db:
        seen = {r[0] for r in db.execute("SELECT accession FROM seen_accessions").fetchall()}

    # 1. Scan recent Form 8-K filings (fast: items are right in the Atom summary!)
    try:
        entries_8k = _fetch_atom_entries("8-K", pages=1, count=max_8k_scan)
    except Exception:
        entries_8k = []

    new_seen: list[tuple[str, str, str]] = []
    new_signals: list[tuple] = []
    for e in entries_8k:
        acc = e["accession"]
        if acc in seen:
            continue
        stats["form8k_scanned"] += 1
        new_seen.append((acc, e["form"], now_iso))
        items = _extract_8k_items_from_summary(e["summary"])
        fri = _is_friday_after_close(e["updated"])
        classified = _classify_8k_items(items, e["summary"], fri)
        if not classified:
            continue
        sev, score, headline, matched = classified
        rec = cmap.get(e["cik"])
        ticker = rec["ticker"] if rec else None
        company = rec["title"] if rec else (e["title"].split(" - ", 1)[1].split("(", 1)[0].strip() if " - " in e["title"] else e["cik"])
        filed_day = e["updated"][:10] if e["updated"] else now_iso[:10]
        details = {
            "items": matched,
            "all_items": items,
            "friday_after_close": fri,
            "summary_excerpt": re.sub(r"<[^>]+>", " ", e["summary"]).strip()[:280],
        }
        new_signals.append((
            f"8k:{acc}", "red_flag_8k", ticker, e["cik"], company, acc, e["form"],
            filed_day, e["updated"] or now_iso, 1 if fri else 0, sev, score, headline,
            json.dumps(details), e["href"] or _filing_url(e["cik"], acc), now_iso,
        ))
        stats["red_flags_saved"] += 1

    # 2. Scan recent Form 4 filings (fetch XML for unseen accessions, bounded by max_form4_scan)
    try:
        entries_4 = _fetch_atom_entries("4", pages=3, count=100)
    except Exception:
        entries_4 = []

    parsed_trades: list[dict] = []
    scanned_4 = 0
    for e in entries_4:
        acc = e["accession"]
        if acc in seen:
            continue
        # Only parse issuer filings (skip duplicate reporting-owner entries if we already parsed same accession)
        if any(a == acc for a, _, _ in new_seen):
            continue
        if scanned_4 >= max_form4_scan:
            break
        scanned_4 += 1
        stats["form4_scanned"] += 1
        new_seen.append((acc, e["form"], now_iso))
        try:
            raw_xml, doc_url = _fetch_form4_xml_for_filing(e["cik"], acc)
            if not raw_xml:
                continue
            trades = parse_form4_xml(
                raw_xml, accession=acc, is_amendment=("/A" in e["form"].upper()),
                accepted_utc=e["updated"] or now_iso, fallback_url=doc_url,
            )
            parsed_trades.extend(trades)
        except Exception:
            continue

    # Persist trades & compute cluster conviction signals
    with closing(_db_conn(db_path)) as db, db:
        if new_seen:
            db.executemany("INSERT OR IGNORE INTO seen_accessions VALUES (?, ?, ?)", new_seen)
        for tr in parsed_trades:
            db.execute(
                """INSERT INTO alpha_form4_trades(
                    trade_key, cik, ticker, company_name, accession, is_amendment, owner_cik, owner_name,
                    owner_role, tx_date, accepted_utc, tx_code, ad_code, shares, price, usd_value,
                    post_shares, stake_bump_pct, is_10b5_1, filing_url
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(trade_key) DO UPDATE SET
                    accession=CASE WHEN excluded.is_amendment>=alpha_form4_trades.is_amendment THEN excluded.accession ELSE alpha_form4_trades.accession END,
                    is_amendment=MAX(alpha_form4_trades.is_amendment, excluded.is_amendment),
                    is_10b5_1=MAX(alpha_form4_trades.is_10b5_1, excluded.is_10b5_1)""",
                (
                    tr["trade_key"], tr["cik"], tr["ticker"], tr["company_name"], tr["accession"],
                    tr["is_amendment"], tr["owner_cik"], tr["owner_name"], tr["owner_role"],
                    tr["tx_date"], tr["accepted_utc"], tr["tx_code"], tr["ad_code"], tr["shares"],
                    tr["price"], tr["usd_value"], tr["post_shares"], tr["stake_bump_pct"],
                    tr["is_10b5_1"], tr["filing_url"],
                ),
            )
            stats["form4_trades_saved"] += 1

        # Rebuild Form 4 open-market buy signals (non-10b5-1, >= $10,000) with 14-day distinct-insider cluster count
        cutoff_14d = (date.today() - timedelta(days=14)).isoformat()
        buy_rows = db.execute(
            """SELECT * FROM alpha_form4_trades
               WHERE tx_code='P' AND ad_code='A' AND is_10b5_1=0 AND usd_value>=10000
               ORDER BY accepted_utc DESC LIMIT 200"""
        ).fetchall()
        for row in buy_rows:
            cluster_cnt = db.execute(
                """SELECT COUNT(DISTINCT owner_cik) FROM alpha_form4_trades
                   WHERE cik=? AND tx_code='P' AND ad_code='A' AND is_10b5_1=0 AND tx_date>=?""",
                (row["cik"], cutoff_14d),
            ).fetchone()[0]
            _, role_wt = _role_weight(
                "officer" in row["owner_role"].lower(),
                "director" in row["owner_role"].lower(),
                "10%" in row["owner_role"].lower(),
                row["owner_role"],
            )
            score = _score_buy_conviction(role_wt, row["usd_value"], row["stake_bump_pct"], cluster_cnt)
            sig_type = "cluster_buy" if cluster_cnt >= 2 else "insider_buy"
            sev = "high" if (cluster_cnt >= 2 or row["usd_value"] >= 250_000) else "medium"
            headline = (
                f"{row['owner_name']} ({row['owner_role']}) bought ${row['usd_value']:,.0f} open-market"
                + (f" ({cluster_cnt} insiders in 14d)" if cluster_cnt >= 2 else "")
            )
            details = {
                "owner_name": row["owner_name"],
                "owner_role": row["owner_role"],
                "shares": row["shares"],
                "price": row["price"],
                "usd_value": row["usd_value"],
                "stake_bump_pct": row["stake_bump_pct"],
                "cluster_insiders_14d": cluster_cnt,
                "is_10b5_1": False,
                "tx_date": row["tx_date"],
            }
            new_signals.append((
                f"f4:{row['trade_key']}", sig_type, row["ticker"], row["cik"], row["company_name"],
                row["accession"], "4/A" if row["is_amendment"] else "4",
                row["tx_date"] or row["accepted_utc"][:10], row["accepted_utc"],
                0,
                sev, score, headline, json.dumps(details), row["filing_url"], now_iso,
            ))
            stats["cluster_buys_saved"] += 1

        if new_signals:
            db.executemany(
                """INSERT OR REPLACE INTO alpha_signals VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                new_signals,
            )
        # Prune old rows > 45 days
        cutoff_45 = (datetime.now(timezone.utc) - timedelta(days=45)).isoformat(timespec="seconds")
        db.execute("DELETE FROM alpha_signals WHERE created_utc < ?", (cutoff_45,))
        db.execute("INSERT OR REPLACE INTO alpha_meta VALUES ('last_refresh_utc', ?)", (now_iso,))
    return stats


def _compute_cohort_base_rates(db: sqlite3.Connection) -> dict:
    """Honest observed cohort statistics from our own tracked EDGAR archive (zero fabricated numbers)."""
    total_8k = db.execute("SELECT COUNT(*) FROM alpha_signals WHERE signal_type='red_flag_8k'").fetchone()[0]
    fri_8k = db.execute("SELECT COUNT(*) FROM alpha_signals WHERE signal_type='red_flag_8k' AND friday_after_close=1").fetchone()[0]
    total_buys = db.execute("SELECT COUNT(*) FROM alpha_signals WHERE signal_type IN ('cluster_buy','insider_buy')").fetchone()[0]
    cluster_buys = db.execute("SELECT COUNT(*) FROM alpha_signals WHERE signal_type='cluster_buy'").fetchone()[0]
    return {
        "tracked_red_flag_8k_count": total_8k,
        "friday_after_close_8k_count": fri_8k,
        "tracked_open_market_buys": total_buys,
        "multi_insider_cluster_buys": cluster_buys,
        "note": "Observed counts in MIG tracked EDGAR archive (non-10b5-1 filtered).",
    }


def get_alpha_tape(db_path: Path | str = DEFAULT_ALPHA_DB, *, signal_type: str = "all", min_score: int = 0, limit: int = 25) -> dict:
    init_alpha_db(db_path)
    limit = max(1, min(int(limit), 100))
    min_score = max(0, min(int(min_score), 100))
    with closing(_db_conn(db_path)) as db:
        meta_row = db.execute("SELECT value FROM alpha_meta WHERE key='last_refresh_utc'").fetchone()
        cohort = _compute_cohort_base_rates(db)

        def _dedup_cik(raw_rows, cap):
            out, seen_ciks = [], set()
            for r in raw_rows:
                if r["cik"] in seen_ciks:
                    continue
                seen_ciks.add(r["cik"])
                out.append(r)
                if len(out) >= cap:
                    break
            return out

        if signal_type == "all":
            buys = _dedup_cik(db.execute(
                "SELECT * FROM alpha_signals WHERE score >= ? AND signal_type IN ('cluster_buy','insider_buy') ORDER BY score DESC, accepted_utc DESC LIMIT 80",
                (min_score,),
            ).fetchall(), max(1, (limit + 1) // 2))
            flags = _dedup_cik(db.execute(
                "SELECT * FROM alpha_signals WHERE score >= ? AND signal_type = 'red_flag_8k' ORDER BY score DESC, accepted_utc DESC LIMIT 80",
                (min_score,),
            ).fetchall(), limit)
            rows = []
            seen_ciks = set()
            # Interleave top 8-K red flags and top open-market insider buys for instant balanced visibility
            bi = fi = 0
            while len(rows) < limit and (bi < len(buys) or fi < len(flags)):
                if fi < len(flags):
                    if flags[fi]["cik"] not in seen_ciks:
                        seen_ciks.add(flags[fi]["cik"])
                        rows.append(flags[fi])
                    fi += 1
                if len(rows) < limit and bi < len(buys):
                    if buys[bi]["cik"] not in seen_ciks:
                        seen_ciks.add(buys[bi]["cik"])
                        rows.append(buys[bi])
                    bi += 1
        elif signal_type == "cluster_buy":
            raw = db.execute(
                "SELECT * FROM alpha_signals WHERE score >= ? AND signal_type IN ('cluster_buy', 'insider_buy') ORDER BY score DESC, accepted_utc DESC LIMIT 120",
                (min_score,),
            ).fetchall()
            rows = _dedup_cik(raw, limit)
        else:
            raw = db.execute(
                "SELECT * FROM alpha_signals WHERE score >= ? AND signal_type = 'red_flag_8k' ORDER BY score DESC, accepted_utc DESC LIMIT 120",
                (min_score,),
            ).fetchall()
            rows = _dedup_cik(raw, limit)
    items = []
    for r in rows:
        items.append({
            "id": r["id"],
            "signal_type": r["signal_type"],
            "ticker": r["ticker"],
            "cik": r["cik"],
            "company_name": r["company_name"],
            "form": r["form"],
            "filed_date": r["filed_date"],
            "accepted_utc": r["accepted_utc"],
            "friday_after_close": bool(r["friday_after_close"]),
            "severity": r["severity"],
            "score": r["score"],
            "headline": r["headline"],
            "details": json.loads(r["details_json"]),
            "filing_url": r["filing_url"],
        })
    return {
        "as_of_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "last_refresh_utc": meta_row[0] if meta_row else None,
        "signal_type_filter": signal_type,
        "count": len(items),
        "cohort_stats": cohort,
        "signals": items,
        "disclaimer": DISCLAIMER,
    }


def _extract_comparable_periods(gaap: dict, tags: tuple[str, ...], *, instant: bool = False) -> tuple[str | None, list[dict]]:
    """Evaluate ALL candidate tags and select the one with the newest current_end date
    (breaking same-date ties by tag tuple priority), picking the latest filed revision per period."""
    best_tag: str | None = None
    best_rows: list[dict] = []
    best_end = ""
    for tag in tags:
        node = gaap.get(tag)
        if not node:
            continue
        usd_rows = node.get("units", {}).get("USD", [])
        if not usd_rows:
            continue
        by_end: dict[str, dict] = {}
        for row in usd_rows:
            form = str(row.get("form", ""))
            if not form.startswith("10-"):
                continue
            val = row.get("val")
            end = str(row.get("end", ""))
            filed = str(row.get("filed", ""))
            if val is None or not end or not filed:
                continue
            if instant:
                key = end
                dur = 0
            else:
                start = str(row.get("start", ""))
                if not start:
                    continue
                try:
                    days = (date.fromisoformat(end) - date.fromisoformat(start)).days
                except ValueError:
                    continue
                if 75 <= days <= 105:
                    kind = "Q"
                elif 345 <= days <= 380:
                    kind = "FY"
                else:
                    continue
                key = f"{kind}:{end}"
                dur = days
            prev = by_end.get(key)
            if prev is None or filed > prev["filed"]:
                by_end[key] = {
                    "end": end,
                    "start": row.get("start"),
                    "val": float(val),
                    "form": form,
                    "filed": filed,
                    "accn": row.get("accn"),
                    "kind": "I" if instant else key.split(":", 1)[0],
                    "days": dur,
                }
        candidate: list[dict] = []
        if instant:
            ordered = sorted(by_end.values(), key=lambda x: x["end"], reverse=True)
            if len(ordered) >= 2:
                candidate = ordered
        else:
            fy_rows = sorted((v for v in by_end.values() if v["kind"] == "FY"), key=lambda x: x["end"], reverse=True)
            if len(fy_rows) >= 2:
                candidate = fy_rows
            else:
                q_rows = sorted((v for v in by_end.values() if v["kind"] == "Q"), key=lambda x: x["end"], reverse=True)
                if len(q_rows) >= 2:
                    candidate = q_rows
        if candidate and candidate[0]["end"] > best_end:
            best_end = candidate[0]["end"]
            best_tag = tag
            best_rows = candidate
    return best_tag, best_rows


def _yoy_pair(rows: list[dict]) -> tuple[dict, dict, float | None] | None:
    if len(rows) < 2:
        return None
    cur = rows[0]
    cur_end = date.fromisoformat(cur["end"])
    # Find the prior period roughly 1 year earlier (330 to 400 days)
    for cand in rows[1:]:
        gap = (cur_end - date.fromisoformat(cand["end"])).days
        if 330 <= gap <= 400:
            pct = round(((cur["val"] - cand["val"]) / abs(cand["val"])) * 100.0, 2) if cand["val"] != 0 else None
            return cur, cand, pct
    # Fallback to immediately prior period if FY
    prev = rows[1]
    pct = round(((cur["val"] - prev["val"]) / abs(prev["val"])) * 100.0, 2) if prev["val"] != 0 else None
    return cur, prev, pct


def compute_xbrl_forensics(cik: str, *, sic: str = "") -> dict:
    """Universal XBRL YoY financials & forensic accounting flags for ANY US public SEC filer."""
    cik10 = cik.zfill(10)
    facts_url = f"https://data.sec.gov/api/xbrl/companyfacts/CIK{cik10}.json"
    facts = _sec_get_json(facts_url, cache_ttl=21600, timeout=15)
    gaap = facts.get("facts", {}).get("us-gaap", {})

    sic_num = int(sic) if str(sic).isdigit() else 0
    is_financial_sector = 6000 <= sic_num <= 6799

    rev_tag, rev_rows = _extract_comparable_periods(gaap, REVENUE_TAGS)
    ni_tag, ni_rows = _extract_comparable_periods(gaap, NI_TAGS)
    ocf_tag, ocf_rows = _extract_comparable_periods(gaap, OCF_TAGS)
    ar_tag, ar_rows = _extract_comparable_periods(gaap, AR_TAGS, instant=True)
    inv_tag, inv_rows = _extract_comparable_periods(gaap, INV_TAGS, instant=True)

    rev_pair = _yoy_pair(rev_rows)
    ni_pair = _yoy_pair(ni_rows)
    ocf_pair = _yoy_pair(ocf_rows)
    ar_pair = _yoy_pair(ar_rows)
    inv_pair = _yoy_pair(inv_rows)

    def _pack(tag, pair):
        if not pair:
            return None
        cur, prev, pct = pair
        return {
            "tag": tag,
            "period_kind": cur["kind"],
            "current_end": cur["end"],
            "current_usd": cur["val"],
            "prior_end": prev["end"],
            "prior_usd": prev["val"],
            "yoy_pct": pct,
            "filing_url": _filing_url(cik10, cur["accn"]) if cur.get("accn") else None,
        }

    metrics = {
        "revenue": _pack(rev_tag, rev_pair),
        "net_income": _pack(ni_tag, ni_pair),
        "operating_cash_flow": _pack(ocf_tag, ocf_pair),
        "accounts_receivable": None if is_financial_sector else _pack(ar_tag, ar_pair),
        "inventory": None if is_financial_sector else _pack(inv_tag, inv_pair),
    }

    flags: list[dict] = []
    # Flag 1: Cash flow vs Net Income earnings quality divergence (strictly matching same period_end)
    if ni_pair and ocf_pair and ni_pair[0]["end"] == ocf_pair[0]["end"] and ni_pair[0]["kind"] == ocf_pair[0]["kind"]:
        ni_val = ni_pair[0]["val"]
        ocf_val = ocf_pair[0]["val"]
        if ni_val > 0 and ocf_val < 0.7 * ni_val:
            ratio = round(ocf_val / ni_val, 2)
            flags.append({
                "flag": "earnings_quality_warning",
                "severity": "high" if ocf_val < 0 else "medium",
                "detail": f"Operating cash flow (${ocf_val:,.0f}) is {ratio:.2f}x Net Income (${ni_val:,.0f}) for {ni_pair[0]['kind']} ended {ni_pair[0]['end']}.",
            })

    # Flag 2 & 3: Receivables and Inventory growth vs Revenue (strictly matching same period_end; skip SIC 6000-6799)
    if not is_financial_sector and rev_pair and rev_pair[2] is not None:
        rev_end = rev_pair[0]["end"]
        rev_yoy = rev_pair[2]
        if ar_pair and ar_pair[0]["end"] == rev_end and ar_pair[2] is not None and (ar_pair[2] - rev_yoy) > 15.0:
            flags.append({
                "flag": "receivables_bloat_flag",
                "severity": "medium",
                "detail": f"Accounts receivable grew {ar_pair[2]:+.1f}% YoY vs revenue {rev_yoy:+.1f}% YoY for period ended {rev_end} (spread {ar_pair[2] - rev_yoy:+.1f}pp).",
            })
        if inv_pair and inv_pair[0]["end"] == rev_end and inv_pair[2] is not None and inv_pair[0]["val"] > 0 and (inv_pair[2] - rev_yoy) > 20.0:
            flags.append({
                "flag": "inventory_build_flag",
                "severity": "medium",
                "detail": f"Inventory grew {inv_pair[2]:+.1f}% YoY vs revenue {rev_yoy:+.1f}% YoY for period ended {rev_end} (spread {inv_pair[2] - rev_yoy:+.1f}pp).",
            })

    return {
        "cik": cik10,
        "entity_name": facts.get("entityName"),
        "financial_sector_exempt": is_financial_sector,
        "receivables_inventory_status": "not_applicable_financial_sector" if is_financial_sector else ("applicable" if (ar_pair or inv_pair) else "not_applicable"),
        "metrics": metrics,
        "forensic_flags": flags,
        "source_url": facts_url,
    }


def _check_public_fetch_budget() -> bool:
    now = time.monotonic()
    with _PUBLIC_FETCH_LOCK:
        _PUBLIC_FETCH_TIMES[:] = [t for t in _PUBLIC_FETCH_TIMES if now - t < 60.0]
        if len(_PUBLIC_FETCH_TIMES) >= MAX_PUBLIC_FRESH_FETCHES_PER_MIN:
            return False
        _PUBLIC_FETCH_TIMES.append(now)
        return True


def compute_ticker_verdict(issuer: str, *, db_path: Path | str = DEFAULT_ALPHA_DB, public_mode: bool = False) -> dict:
    """Compute a complete sub-800-token SEC Catalyst & Red-Flag Verdict for ANY US ticker or CIK."""
    init_alpha_db(db_path)
    resolved = resolve_issuer_local(issuer)
    if resolved is None:
        raise ValueError("unknown_issuer")
    cik = resolved["cik"]
    now_ts = int(time.time())

    # 1. Check 15-minute SQLite verdict cache first
    with closing(_db_conn(db_path)) as db:
        cached = db.execute("SELECT computed_utc, payload_json FROM verdict_cache WHERE cik=?", (cik,)).fetchone()
        if cached and (now_ts - cached["computed_utc"]) < 900:
            return json.loads(cached["payload_json"])

    if public_mode and not _check_public_fetch_budget():
        if cached:
            return json.loads(cached["payload_json"])
        raise RuntimeError("public_fetch_budget_exceeded")

    # 2. Fetch live SEC submissions JSON (100ms!)
    sub_url = f"https://data.sec.gov/submissions/CIK{cik}.json"
    sub = _sec_get_json(sub_url, cache_ttl=900, timeout=12)
    company_name = sub.get("name") or resolved["title"]
    tickers = sub.get("tickers") or ([resolved["ticker"]] if resolved.get("ticker") else [])
    ticker = tickers[0] if tickers else resolved.get("ticker")
    sic = str(sub.get("sic") or "")
    sic_desc = str(sub.get("sicDescription") or "")

    recent = sub.get("filings", {}).get("recent", {})
    forms = recent.get("form", [])
    accns = recent.get("accessionNumber", [])
    fdates = recent.get("filingDate", [])
    adates = recent.get("acceptanceDateTime", [])
    items_list = recent.get("items", [])
    pdocs = recent.get("primaryDocument", [])

    cutoff_90 = (date.today() - timedelta(days=90)).isoformat()
    cutoff_14 = (date.today() - timedelta(days=14)).isoformat()

    # 3. Extract 90-day 8-K red flags straight from submissions JSON
    red_flags_8k: list[dict] = []
    form4_candidates: list[tuple[str, str, str, bool]] = []
    for i in range(min(len(forms), 120)):
        fm = str(forms[i])
        fd = str(fdates[i]) if i < len(fdates) else ""
        if fd < cutoff_90:
            break
        acc = str(accns[i])
        acc_dt = str(adates[i]) if i < len(adates) else ""
        pdoc = str(pdocs[i]) if i < len(pdocs) else ""
        if fm in ("8-K", "8-K/A"):
            raw_items = items_list[i] if i < len(items_list) else []
            item_codes = raw_items if isinstance(raw_items, list) else re.findall(r"\b[1-9]\.\d{2}\b", str(raw_items))
            fri = _is_friday_after_close(acc_dt)
            excerpt = ""
            if "5.02" in item_codes and pdoc:
                try:
                    u8 = _filing_url(cik, acc, pdoc)
                    raw8 = _sec_get(u8, timeout=10)[:250000].decode("utf-8", "replace")
                    cleaned8 = re.sub(r"(?is)<ix:header\b.*?</ix:header>|<script\b.*?</script>|<style\b.*?</style>", " ", raw8)
                    excerpt = re.sub(r"<[^>]+>", " ", cleaned8)
                    excerpt = re.sub(r"\s+", " ", excerpt).strip()[:40000]
                except Exception:
                    excerpt = ""
            classified = _classify_8k_items(item_codes, excerpt, fri)
            if classified:
                sev, sc, hl, matched = classified
                red_flags_8k.append({
                    "accession": acc,
                    "form": fm,
                    "filed_date": fd,
                    "accepted_utc": acc_dt,
                    "friday_after_close": fri,
                    "severity": sev,
                    "score": sc,
                    "headline": hl,
                    "items": [m["item"] for m in matched],
                    "filing_url": _filing_url(cik, acc, pdoc),
                })
        elif fm in ("4", "4/A") and len(form4_candidates) < 8:
            form4_candidates.append((acc, acc_dt, pdoc, fm == "4/A"))

    # 4. Parse up to 8 most recent Form 4 XML filings for this ticker (strips 10b5-1 & Code F/M)
    seen_tkeys: set[str] = set()
    clean_buys: list[dict] = []
    unscheduled_sales: list[dict] = []
    for acc, acc_dt, pdoc, is_am in form4_candidates:
        try:
            raw_xml, doc_url = _fetch_form4_xml_for_filing(cik, acc)
            if not raw_xml:
                continue
            for tr in parse_form4_xml(raw_xml, accession=acc, is_amendment=is_am, accepted_utc=acc_dt, fallback_url=doc_url):
                if tr["trade_key"] in seen_tkeys:
                    continue
                seen_tkeys.add(tr["trade_key"])
                if tr["tx_code"] == "P" and not tr["is_10b5_1"]:
                    clean_buys.append(tr)
                elif tr["tx_code"] == "S" and not tr["is_10b5_1"] and tr["usd_value"] >= 100_000:
                    unscheduled_sales.append(tr)
        except Exception:
            continue

    cluster_insiders_14d = len({tr["owner_cik"] for tr in clean_buys if tr["tx_date"] >= cutoff_14})
    buy_usd_90d = round(sum(tr["usd_value"] for tr in clean_buys), 2)
    max_buy_score = 0
    for tr in clean_buys:
        _, rwt = _role_weight("officer" in tr["owner_role"].lower(), "director" in tr["owner_role"].lower(), "10%" in tr["owner_role"].lower(), tr["owner_role"])
        max_buy_score = max(max_buy_score, _score_buy_conviction(rwt, tr["usd_value"], tr["stake_bump_pct"], cluster_insiders_14d))

    # 5. Universal XBRL Forensics
    try:
        xbrl = compute_xbrl_forensics(cik, sic=sic)
    except Exception:
        xbrl = {"forensic_flags": [], "metrics": {}, "receivables_inventory_status": "unavailable"}

    # 6. Synthesize Verdict (only confirmed medium/high 8-K flags count as material red flags)
    material_8k = [f for f in red_flags_8k if f["severity"] in ("high", "medium")]
    xbrl_flags = xbrl.get("forensic_flags", [])
    red_flag_count = len(material_8k) + len(xbrl_flags)
    high_red = any(f["severity"] == "high" for f in material_8k) or any(f["severity"] == "high" for f in xbrl_flags)
    has_bullish_catalyst = cluster_insiders_14d >= 2 or buy_usd_90d >= 100_000

    if high_red and has_bullish_catalyst:
        verdict = "MIXED_SIGNALS"
    elif high_red or len(material_8k) >= 2:
        verdict = "RED_FLAG_ALERT"
    elif has_bullish_catalyst and red_flag_count == 0:
        verdict = "BULLISH_CATALYST"
    elif has_bullish_catalyst:
        verdict = "MIXED_SIGNALS"
    elif red_flag_count >= 1:
        verdict = "WATCH_CLOSELY"
    else:
        verdict = "NEUTRAL"

    payload = {
        "ticker": ticker,
        "cik": cik,
        "company_name": company_name,
        "sic": sic,
        "sic_description": sic_desc,
        "as_of_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "verdict": verdict,
        "insider_conviction_score": max_buy_score,
        "red_flag_count": red_flag_count,
        "insider_summary_90d": {
            "open_market_buys_count": len(clean_buys),
            "open_market_buys_usd": buy_usd_90d,
            "distinct_buyers_14d": cluster_insiders_14d,
            "unscheduled_sales_100k_plus_count": len(unscheduled_sales),
            "top_buys": [
                {
                    "owner_name": b["owner_name"],
                    "owner_role": b["owner_role"],
                    "tx_date": b["tx_date"],
                    "usd_value": b["usd_value"],
                    "stake_bump_pct": b["stake_bump_pct"],
                    "filing_url": b["filing_url"],
                }
                for b in sorted(clean_buys, key=lambda x: x["usd_value"], reverse=True)[:3]
            ],
        },
        "red_flags_8k_90d": red_flags_8k[:5],
        "xbrl_forensics": {
            "status": xbrl.get("receivables_inventory_status"),
            "flags": xbrl.get("forensic_flags", []),
            "revenue": xbrl.get("metrics", {}).get("revenue"),
            "net_income": xbrl.get("metrics", {}).get("net_income"),
            "operating_cash_flow": xbrl.get("metrics", {}).get("operating_cash_flow"),
        },
        "source_urls": [sub_url, f"https://data.sec.gov/api/xbrl/companyfacts/CIK{cik}.json"],
        "disclaimer": DISCLAIMER,
    }

    with closing(_db_conn(db_path)) as db, db:
        db.execute("INSERT OR REPLACE INTO verdict_cache VALUES (?, ?, ?)", (cik, now_ts, json.dumps(payload)))
    return payload
