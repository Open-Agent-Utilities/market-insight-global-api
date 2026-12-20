const form = document.querySelector("form");
const tickerInput = document.getElementById("ticker");
const filingSelect = document.getElementById("filing");
const submitBtn = form.querySelector('button[type="submit"]');
const errorEl = document.getElementById("ticker-error");
const resultBox = document.getElementById("result");
const companyEl = document.getElementById("company");
const verdictBox = document.getElementById("live-verdict");
const feedEl = document.getElementById("feed");
const copyBtn = document.getElementById("copy");
const downloadBtn = document.getElementById("download");
const statusEl = document.getElementById("action-status");

let lookup = new Map();
let currentMeta = null;

function esc(s) {
  return String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}

function fmtUsd(n) {
  if (n === null || n === undefined) return "N/A";
  const a = Math.abs(n);
  if (a >= 1e9) return (n < 0 ? "-" : "") + "$" + (a / 1e9).toFixed(2) + "B";
  if (a >= 1e6) return (n < 0 ? "-" : "") + "$" + (a / 1e6).toFixed(1) + "M";
  if (a >= 1e3) return (n < 0 ? "-" : "") + "$" + (a / 1e3).toFixed(0) + "k";
  return "$" + Number(n).toLocaleString();
}

async function initDirectory() {
  submitBtn.textContent = "Loading tickers...";
  try {
    const [m1, m2] = await Promise.all([
      import("/tools/sec-tickers.js"),
      import("/tools/sec-tickers-m-z.js"),
    ]);
    const rows = [
      ...(m1.default || m1.TICKERS || []),
      ...(m2.default || m2.TICKERS || []),
    ];
    for (const row of rows) {
      if (Array.isArray(row) && row.length >= 3) {
        lookup.set(String(row[0]).toUpperCase(), { ticker: String(row[0]).toUpperCase(), cik: String(row[1]).padStart(10, "0"), name: String(row[2]) });
      } else if (row && row.t) {
        lookup.set(String(row.t).toUpperCase(), { ticker: String(row.t).toUpperCase(), cik: String(row.c).padStart(10, "0"), name: String(row.n) });
      }
    }
  } catch (_) {
    // Live backend resolves all 10,331 tickers even if static bundle fails.
  } finally {
    submitBtn.disabled = false;
    submitBtn.textContent = "Check & Build Feed";
  }
}

function buildFeedUrl(cik, formType) {
  const params = new URLSearchParams({ action: "getcompany", CIK: cik, owner: "include", count: "40", output: "atom" });
  if (formType) params.set("type", formType);
  return "https://www.sec.gov/cgi-bin/browse-edgar?" + params.toString();
}

function renderVerdict(v) {
  const badgeMap = {
    BULLISH_CATALYST: ["pill-green", "BULLISH CATALYST"],
    RED_FLAG_ALERT: ["pill-red", "RED FLAG ALERT"],
    MIXED_SIGNALS: ["pill-amber", "MIXED SIGNALS"],
    WATCH_CLOSELY: ["pill-amber", "WATCH CLOSELY"],
    NEUTRAL: ["pill-slate", "NEUTRAL"],
  };
  const [cls, lbl] = badgeMap[v.verdict] || ["pill-slate", v.verdict];
  const ins = v.insider_summary_90d || {};
  const xf = v.xbrl_forensics || {};
  const rev = xf.revenue;
  const flags = [];
  (v.red_flags_8k_90d || []).forEach((f) => flags.push("8-K (" + esc(f.filed_date) + "): " + esc(f.headline) + ' (<a href="' + esc(f.filing_url) + '" target="_blank" rel="noopener">filing</a>)'));
  (xf.flags || []).forEach((f) => flags.push("XBRL (" + esc(f.flag) + "): " + esc(f.detail)));
  (ins.top_buys || []).forEach((b) => flags.push("Form 4 Buy (" + esc(b.tx_date) + "): " + esc(b.owner_role) + " " + esc(fmtUsd(b.usd_value))));
  verdictBox.innerHTML =
    '<div class="alpha-top"><strong>Live SEC Catalyst Verdict</strong><span class="pill ' + cls + '">' + esc(lbl) + "</span></div>" +
    '<div class="alpha-grid">' +
      '<div class="alpha-stat"><div class="alpha-stat-lbl">90d Open-Market Buys</div><div class="alpha-stat-val">' + esc(fmtUsd(ins.open_market_buys_usd || 0)) + "</div></div>" +
      '<div class="alpha-stat"><div class="alpha-stat-lbl">Red Flags</div><div class="alpha-stat-val">' + esc(v.red_flag_count) + "</div></div>" +
      '<div class="alpha-stat"><div class="alpha-stat-lbl">Revenue YoY</div><div class="alpha-stat-val">' + esc(rev && rev.yoy_pct !== null ? (rev.yoy_pct >= 0 ? "+" : "") + rev.yoy_pct + "%" : "N/A") + "</div></div>" +
    "</div>" +
    (flags.length ? '<ul class="verdict-flags">' + flags.map((x) => "<li>" + x + "</li>").join("") + "</ul>" : '<p class="verdict-note">No material 8-K red flags or XBRL divergences detected in the latest filing window.</p>');
}

form.addEventListener("submit", async (e) => {
  e.preventDefault();
  errorEl.textContent = "";
  statusEl.textContent = "";
  const raw = tickerInput.value.trim().toUpperCase();
  if (!raw) {
    errorEl.textContent = "Enter a US stock ticker such as NVDA or AAPL.";
    tickerInput.focus();
    return;
  }
  submitBtn.disabled = true;
  submitBtn.textContent = "Checking SEC EDGAR...";
  verdictBox.innerHTML = '<div class="verdict-loading">Querying live Form 4, 8-K, and XBRL data for <strong>' + esc(raw) + "</strong>...</div>";
  resultBox.hidden = false;
  try {
    const resp = await fetch("/public/ticker-verdict?issuer=" + encodeURIComponent(raw));
    const json = await resp.json();
    if (!resp.ok) {
      resultBox.hidden = true;
      errorEl.textContent = (json.detail && json.detail.message) || "Ticker not found in SEC directory.";
      return;
    }
    const v = json.data;
    const hit = lookup.get(raw);
    const cik = v.cik || (hit && hit.cik);
    const name = v.company_name || (hit && hit.name) || raw;
    currentMeta = { ticker: v.ticker || raw, cik, name, formType: filingSelect.value };
    companyEl.textContent = `${currentMeta.name} (${currentMeta.ticker}, CIK ${cik})`;
    renderVerdict(v);
    feedEl.value = buildFeedUrl(cik, filingSelect.value);
  } catch (_) {
    const hit = lookup.get(raw);
    if (hit) {
      currentMeta = { ticker: hit.ticker, cik: hit.cik, name: hit.name, formType: filingSelect.value };
      companyEl.textContent = `${hit.name} (${hit.ticker}, CIK ${hit.cik})`;
      verdictBox.innerHTML = '<div class="verdict-warn">Live SEC verdict is momentarily busy; your EDGAR Atom feed link is ready below.</div>';
      feedEl.value = buildFeedUrl(hit.cik, filingSelect.value);
    } else {
      resultBox.hidden = true;
      errorEl.textContent = "Could not reach SEC data right now. Retry shortly.";
    }
  } finally {
    submitBtn.disabled = false;
    submitBtn.textContent = "Check & Build Feed";
  }
});

copyBtn.addEventListener("click", async () => {
  if (!feedEl.value) return;
  try {
    await navigator.clipboard.writeText(feedEl.value);
    statusEl.textContent = "Copied EDGAR Atom feed URL.";
  } catch (_) {
    feedEl.select();
    statusEl.textContent = "Selected feed URL. Press Ctrl+C or Cmd+C to copy.";
  }
});

downloadBtn.addEventListener("click", () => {
  if (!currentMeta || !feedEl.value) return;
  const title = `${currentMeta.ticker} SEC ${currentMeta.formType || "All"} Filings`;
  const opml = `<?xml version="1.0" encoding="UTF-8"?>\n<opml version="2.0"><head><title>${esc(title)}</title></head><body><outline type="rss" text="${esc(title)}" title="${esc(title)}" xmlUrl="${esc(feedEl.value)}"/></body></opml>\n`;
  const blob = new Blob([opml], { type: "text/xml" });
  const a = document.createElement("a");
  a.href = URL.createObjectURL(blob);
  a.download = `${currentMeta.ticker.toLowerCase()}-sec-alerts.opml`;
  a.click();
  URL.revokeObjectURL(a.href);
  statusEl.textContent = "Downloaded OPML file.";
});

initDirectory();
