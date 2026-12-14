import { initTool } from "./tool-shell.js";

export function resolveTicker(input, rows) {
  const symbol = input.trim().toUpperCase().replaceAll(".", "-");
  if (!symbol) return { error: "Enter a stock ticker, such as AAPL." };

  const matches = rows.filter(([ticker]) => ticker === symbol);
  if (!matches.length) {
    return { error: "Ticker not found. Check the symbol and include the share class if it has one." };
  }
  const [, cik, name] = matches[0];
  if (matches.some(row => row[1] !== cik)) {
    return { error: "This ticker matches multiple companies. Try another ticker for the company." };
  }
  return { symbol, name, cik: String(cik).padStart(10, "0") };
}

export function feedUrl(cik, form) {
  const params = new URLSearchParams({ action: "getcompany", CIK: cik });
  if (form) params.set("type", form);
  params.set("owner", form === "4" ? "only" : "include");
  params.set("count", "40");
  params.set("output", "atom");
  return "https://www.sec.gov/cgi-bin/browse-edgar?" + params;
}

function xml(value) {
  return value.replaceAll("&", "&amp;").replaceAll('"', "&quot;")
    .replaceAll("<", "&lt;").replaceAll(">", "&gt;");
}

export function subscriptionFile(title, url) {
  return `<?xml version="1.0" encoding="UTF-8"?>
<opml version="2.0">
  <head><title>${xml(title)}</title></head>
  <body><outline type="rss" text="${xml(title)}" xmlUrl="${xml(url)}"/></body>
</opml>`;
}

async function setup(slot) {
  const form = slot.querySelector("form");
  const ticker = slot.querySelector("#ticker");
  const filing = slot.querySelector("#filing");
  const error = slot.querySelector("#ticker-error");
  const result = slot.querySelector("#result");
  const company = slot.querySelector("#company");
  const feed = slot.querySelector("#feed");
  const status = slot.querySelector("#action-status");
  let issuer;
  let rows;

  function clear() {
    issuer = null;
    ticker.removeAttribute("aria-invalid");
    error.textContent = "";
    result.hidden = true;
    company.textContent = feed.value = status.textContent = "";
  }

  function showFeed() {
    status.textContent = "";
    company.textContent = `${issuer.name} (${issuer.symbol}) · ${filing.selectedOptions[0].text}`;
    feed.value = feedUrl(issuer.cik, filing.value);
    result.hidden = false;
  }

  form.addEventListener("submit", event => {
    event.preventDefault();
    if (!rows) return;
    clear();
    const match = resolveTicker(ticker.value, rows);
    if (match.error) {
      ticker.setAttribute("aria-invalid", "true");
      error.textContent = match.error;
      ticker.focus();
      return;
    }
    issuer = match;
    showFeed();
    feed.focus();
    feed.select();
  });

  ticker.addEventListener("input", clear);
  filing.addEventListener("change", () => {
    if (issuer) showFeed();
  });

  slot.querySelector("#copy").addEventListener("click", async () => {
    const link = feed.value;
    status.textContent = "";
    try {
      await navigator.clipboard.writeText(link);
      if (feed.value === link) status.textContent = "Feed link copied.";
    } catch {
      if (feed.value !== link) return;
      feed.focus();
      feed.select();
      status.textContent = "Copy the selected link using your device’s Copy command.";
    }
  });

  slot.querySelector("#download").addEventListener("click", () => {
    status.textContent = "";
    const file = new Blob([subscriptionFile(company.textContent, feed.value)], { type: "text/x-opml;charset=utf-8" });
    const link = document.createElement("a");
    link.href = URL.createObjectURL(file);
    link.download = `${issuer.symbol}-${filing.value || "all"}-filings.opml`;
    link.click();
    setTimeout(() => URL.revokeObjectURL(link.href), 1000);
  });

  const submit = form.querySelector('[type="submit"]');
  submit.textContent = "Loading tickers…";
  try {
    rows = (await import("./sec-tickers.js")).default;
    submit.disabled = false;
  } catch {
    error.textContent = "The ticker directory could not load. Reload the page to try again.";
    ticker.disabled = filing.disabled = true;
  }
  submit.textContent = "Create feed";
}

if (typeof document !== "undefined") initTool(setup);
