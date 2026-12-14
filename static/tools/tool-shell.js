// The heading, controls, optional FAQ and related cards live in the page HTML.
export function initTool(setup) {
  const article = document.querySelector(".tools article");
  const slot = article.querySelector(".tool-slot");
  slot.insertAdjacentHTML("afterend", `
    <aside class="product" aria-label="About Market Insight Global">
      <div>
        <h2>Financial data APIs</h2>
        <p>Get SEC filings, macro series and market snapshots through REST or MCP.</p>
        <a class="cta" href="/">See Market Insight Global</a>
      </div>
      <pre><code>curl -H "Authorization: Bearer mig_YOUR_KEY" \\
  "https://market-insight-global.com/v1/analytics/yield-curve?country=US"</code></pre>
    </aside>`);
  article.insertAdjacentHTML("beforeend", `
    <nav aria-label="More tools">
      <a class="cta secondary" href="/tools/index">All free tools</a>
    </nav>`);
  setup(slot);
}
