"""Incremental Form 4 accession receipts and a two-filing 13F comparison."""
from datetime import date, datetime, timezone
import re
from xml.etree import ElementTree

import httpx

from . import sec_insiders as sec

UPDATES_DESCRIPTION = "List new SEC Form 4 and 4/A filings after a saved accession cursor for one issuer."
UPDATES_LIMIT = 20
EMPTY_CURSOR = "observed-empty"
UPDATES_CURSOR_PATTERN = f"^(?:{sec.ACCESSION.pattern}|{EMPTY_CURSOR})$"
HOLDINGS_DESCRIPTION = "Compare holdings reported in the two latest original SEC Form 13F-HR periods for one manager CIK."
UPDATES_SCHEMA = {
    "type":"object","required":["issuer"],"additionalProperties":False,
    "properties":{"issuer":{"type":"string","minLength":1,"maxLength":16},
                  "cursor":{"type":"string","pattern":UPDATES_CURSOR_PATTERN},
                  "limit":{"type":"integer","minimum":1,"maximum":UPDATES_LIMIT,"default":10}},
}
HOLDINGS_SCHEMA = {
    "type":"object","required":["cik"],"additionalProperties":False,
    "properties":{"cik":{"type":"string","pattern":"^[0-9]{1,10}$"}},
}
FORM_13F = {"13F-HR","13F-HR/A"}
DIGITS = re.compile(r"[0-9]{1,25}")
CUSIP = re.compile(r"[0-9A-Z*@#]{9}")
MAX_CHANGES = 100


def _accession(value):
    return isinstance(value,str) and sec.ACCESSION.fullmatch(value)


def _date(value):
    if not isinstance(value,str) or not sec.DATE.fullmatch(value):
        raise ValueError
    return date.fromisoformat(value)


def _acceptance(value):
    if not isinstance(value,str) or len(value)>40:
        raise ValueError
    parsed = datetime.fromisoformat(value.removesuffix("Z")+"+00:00" if value.endswith("Z") else value)
    if parsed.tzinfo is None:
        raise ValueError
    return parsed.astimezone(timezone.utc)


def _directory(cik,accession):
    return f"{sec.SEC_FILES}/Archives/edgar/data/{int(cik)}/{accession.replace('-','')}"


def _issuer_name(payload, cik):
    try:
        if str(payload["cik"]).zfill(10) != cik or not isinstance(payload["name"], str):
            raise ValueError
        return payload["name"]
    except (ValueError, KeyError, TypeError):
        raise sec.SourceUnavailable from None


def _issuer_rows(payload,cik,forms):
    name = _issuer_name(payload, cik)
    try:
        recent=payload["filings"]["recent"]
        columns=[recent[key] for key in ("form","accessionNumber","filingDate","reportDate","acceptanceDateTime","primaryDocument")]
        if not all(isinstance(column,list) for column in columns) or len({len(column) for column in columns})!=1:
            raise ValueError
        rows={}
        unusable=0
        for form,accession,filing,period,accepted,path in zip(*columns):
            if not isinstance(form,str):
                raise ValueError
            if form not in forms:
                continue
            try:
                if not _accession(accession):
                    raise ValueError
                parsed_period=_date(period).isoformat() if form in FORM_13F else None
                submitted=_acceptance(accepted)
                filename=path.rsplit("/",1)[-1] if isinstance(path,str) else ""
                base=_directory(cik,accession)
                row={"form":form,"accession":accession,"filing_date":_date(filing).isoformat(),
                     "accepted_utc":submitted.isoformat(),"report_period":parsed_period,
                     "filing_url":f"{base}/{accession}-index.html",
                     "document_url":f"{base}/{filename}" if sec.DOCUMENT.fullmatch(filename) else None,
                     "is_amendment":form.endswith("/A")}
                if accession in rows and rows[accession]!=row:
                    raise ValueError
            except (ValueError,TypeError,OverflowError):
                unusable+=1
                continue
            rows[accession]=row
        return name,sorted(rows.values(),key=lambda row:(row["accepted_utc"],row["accession"])),unusable
    except (ValueError,KeyError,TypeError,OverflowError):
        raise sec.SourceUnavailable from None


def update_page(rows,cursor,limit, *, after_empty=False):
    if cursor == EMPTY_CURSOR:
        after_empty, cursor = True, None
    if not rows:
        return {"status":"cursor_outside_coverage" if cursor else "no_recent_filings",
                "filings":[],"next_cursor":None,"has_more":None if cursor else False}
    newest=rows[-1]["accession"]
    if cursor is None:
        if not after_empty:
            return {"status":"initialized","filings":[],"next_cursor":newest,"has_more":False}
        after=rows
    else:
        known={row["accession"]:index for index,row in enumerate(rows)}
        if cursor not in known:
            return {"status":"cursor_outside_coverage","filings":[],"next_cursor":None,"has_more":None}
        after=rows[known[cursor]+1:]
    batch=after[:limit]
    return {"status":"updates" if batch else "no_later_indexed_filings","filings":batch,
            "next_cursor":batch[-1]["accession"] if batch else cursor,"has_more":len(after)>limit}


def form4_page(payload, cik, cursor, limit, *, after_empty=False):
    name, rows, unusable = _issuer_rows(payload, cik, sec.FORMS)
    if unusable:
        return name, {"status": "index_incomplete", "filings": [], "next_cursor": cursor,
                      "has_more": None, "unusable_index_rows": unusable}
    return name, update_page(rows, cursor, limit, after_empty=after_empty)


def external_checkpoint(page):
    if page["status"] == "no_recent_filings":
        return {**page, "next_cursor": EMPTY_CURSOR}
    return page


async def updates(edgar,issuer,cursor,limit):
    if cursor not in (None, EMPTY_CURSOR) and not _accession(cursor):
        raise ValueError("Send a SEC accession or observed-empty cursor.")
    async with httpx.AsyncClient(headers={"User-Agent":sec.USER_AGENT},timeout=6,follow_redirects=False) as client:
        cik=await edgar.cik(client,issuer)
        source=f"{sec.SEC_DATA}/submissions/CIK{cik}.json"
        name, page = form4_page(await edgar.json(client, source), cik, cursor, limit)
    return {"issuer":{"cik":cik,"name":name},"source_url":source,"coverage":"recent_index_by_acceptance_time",
            "observed_utc":datetime.now(timezone.utc).isoformat(timespec="seconds"),**external_checkpoint(page)}


def _xml(raw):
    text=raw.decode("utf-8-sig")
    uppercase=text.upper()
    if "<!DOCTYPE" in uppercase or "<!ENTITY" in uppercase:
        raise ValueError
    root=ElementTree.fromstring(text)
    for node in root.iter():
        node.tag=node.tag.rsplit("}",1)[-1]
    return root


def _integer(raw):
    if not DIGITS.fullmatch(raw or ""):
        raise ValueError
    return int(raw)


def parse_holdings(raw,expected_rows):
    root=_xml(raw)
    if root.tag!="informationTable":
        raise ValueError
    rows=root.findall("infoTable")
    if len(rows)!=expected_rows or len(rows)>25000:
        raise ValueError
    positions={}
    for row in rows:
        cusip, name, security_class=(sec._text(row,k) for k in ("cusip","nameOfIssuer","titleOfClass"))
        units=sec._text(row,"shrsOrPrnAmt/sshPrnamtType")
        holding=(sec._text(row,"putCall") or "").upper() or None
        if not CUSIP.fullmatch(cusip or "") or not name or not security_class or units not in {"SH","PRN"} or holding not in {None,"PUT","CALL"}:
            raise ValueError
        shares=_integer(sec._text(row,"shrsOrPrnAmt/sshPrnamt"))
        usd=_integer(sec._text(row,"value"))
        key=(cusip,units,holding or "")
        position=positions.setdefault(key,{"cusip":cusip,"share_type":units,"put_call":holding,
                                           "issuer_name":name,"security_class":security_class,
                                           "reported_shares_or_principal":0,"reported_value_usd":0})
        position["reported_shares_or_principal"]+=shares
        position["reported_value_usd"]+=usd
    return positions


def comparison(older,newer):
    changes=[]
    counts={"added":0,"removed":0,"changed":0}
    for key in sorted(older.keys()|newer.keys()):
        before,after=older.get(key),newer.get(key)
        measures=("reported_shares_or_principal","reported_value_usd")
        if before is None:
            status="added"
        elif after is None:
            status="removed"
        elif any(before[field]!=after[field] for field in measures):
            status="changed"
        else:
            continue
        counts[status]+=1
        if len(changes)<MAX_CHANGES:
            changes.append({"status":status,"before":before,"after":after})
    return {"counts":counts,"changes":changes,"truncated":sum(counts.values())>len(changes)}


def filing_pair(rows):
    by_period={}
    for item in reversed(rows):
        if item["form"]=="13F-HR" and item["report_period"]:
            by_period.setdefault(item["report_period"],item)
    periods=sorted(by_period,reverse=True)[:2]
    selected=[]
    for period in reversed(periods):
        filing=by_period[period]
        amendments=[{"accession":row["accession"],"filing_url":row["filing_url"]}
                    for row in rows if row["is_amendment"] and row["report_period"]==period]
        selected.append({**filing,"visible_amendments":amendments})
    return selected


async def _positions(edgar,client,cik,filing):
    if not filing["document_url"]:
        raise ValueError
    cover=_xml(await edgar.get(client,filing["document_url"]))
    manager=sec._text(cover,".//filer/credentials/cik") or sec._text(cover,".//filer/cik")
    period=sec._text(cover,".//periodOfReport")
    if (cover.tag!="edgarSubmission" or not manager or manager.zfill(10)!=cik
            or not period or datetime.strptime(period,"%m-%d-%Y").date().isoformat()!=filing["report_period"]):
        raise ValueError
    expected=_integer(sec._text(cover,".//tableEntryTotal"))
    confidential=(sec._text(cover,".//isConfidentialOmitted") or "").lower()
    if confidential not in {"true","false","1","0",""}:
        raise ValueError
    directory=_directory(cik,filing["accession"])
    listing=await edgar.json(client,directory+"/index.json")
    files=[item["name"] for item in listing["directory"]["item"]
           if isinstance(item.get("name"),str) and sec.DOCUMENT.fullmatch(item["name"])
           and item["name"]!=filing["document_url"].rsplit("/",1)[-1]]
    preferred=[name for name in files if re.search(r"info.?table",name,re.IGNORECASE)]
    names=preferred or files
    if len(names)!=1:
        raise ValueError
    source=directory+"/"+names[0]
    positions=parse_holdings(await edgar.get(client,source),expected)
    metadata={"holdings_source_url":source,"reported_line_count":expected,
              "confidential_holdings_omitted":None if not confidential else confidential in {"true","1"}}
    return positions,metadata


async def holdings(edgar,cik):
    source=f"{sec.SEC_DATA}/submissions/CIK{cik}.json"
    async with httpx.AsyncClient(headers={"User-Agent":sec.USER_AGENT},timeout=6,follow_redirects=False) as client:
        name,rows,unusable=_issuer_rows(await edgar.json(client,source),cik,FORM_13F)
        selected=filing_pair(rows)
        report={"manager":{"cik":cik,"name":name},"source_url":source,
                "observed_utc":datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "basis":"original_public_holdings_filings","amendments_applied":False,"filings":selected}
        if unusable:
            return {**report,"status":"index_incomplete","unusable_index_rows":unusable,"comparison":None}
        if len(selected)<2:
            return {**report,"status":"insufficient_recent_periods","comparison":None}
        if selected[0]["report_period"]<"2023-03-31":
            return {**report,"status":"period_not_supported","comparison":None}
        try:
            (older,older_meta),(newer,newer_meta)=[await _positions(edgar,client,cik,filing) for filing in selected]
        except (sec.SourceUnavailable,sec.IssuerNotFound):
            return {**report,"status":"holdings_unavailable","comparison":None}
        except (ValueError,KeyError,TypeError,AttributeError,ElementTree.ParseError):
            return {**report,"status":"holdings_unusable","comparison":None}
        return {**report,"status":"compared","filings":[{**selected[0],**older_meta},{**selected[1],**newer_meta}],
                "comparison":comparison(older,newer)}
