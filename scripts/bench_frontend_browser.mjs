// Optional Playwright browser benchmark for the session workspace.
// Usage: node bench_frontend_browser.mjs --url http://localhost:3001/... --output out.json
import { writeFile } from "node:fs/promises";
import { chromium } from "playwright";

const args = Object.fromEntries(
  process.argv.slice(2).reduce((acc, item, index, all) => {
    if (item.startsWith("--")) acc.push([item.slice(2), all[index + 1]]);
    return acc;
  }, [])
);

const url = args.url;
const output = args.output;
if (!url || !output) {
  console.error("bench_frontend_browser: --url and --output are required");
  process.exit(2);
}

const browser = await chromium.launch({ headless: true });
try {
  const page = await browser.newPage();
  const started = Date.now();
  await page.goto(url, { waitUntil: "domcontentloaded", timeout: 60_000 });
  const lcpMs = await page.evaluate(async () => {
    const entry = await new Promise((resolve) => {
      let value = 0;
      const observer = new PerformanceObserver((list) => {
        for (const item of list.getEntries()) value = Math.max(value, item.startTime);
      });
      try {
        observer.observe({ type: "largest-contentful-paint", buffered: true });
      } catch {
        resolve(0);
        return;
      }
      setTimeout(() => {
        observer.disconnect();
        resolve(value);
      }, 1000);
    });
    return Math.round(Number(entry) || 0);
  });

  const iframe = page.locator("iframe").first();
  let iframeLoadMs = null;
  if ((await iframe.count()) > 0) {
    const iframeStarted = Date.now();
    try {
      await iframe.waitFor({ state: "attached", timeout: 30_000 });
      await page.waitForFunction(
        () => {
          const frame = document.querySelector("iframe");
          return Boolean(frame && frame.contentWindow && frame.contentDocument);
        },
        { timeout: 30_000 }
      );
      iframeLoadMs = Date.now() - iframeStarted;
    } catch {
      iframeLoadMs = null;
    }
  }

  const navigation = await page.evaluate(() => {
    const [entry] = performance.getEntriesByType("navigation");
    return entry ? { domContentLoaded: entry.domContentLoadedEventEnd, load: entry.loadEventEnd } : {};
  });

  await writeFile(
    output,
    JSON.stringify({
      status: "ok",
      url,
      total_ms: Date.now() - started,
      lcp_ms: lcpMs,
      iframe_load_ms: iframeLoadMs,
      navigation,
    })
  );
} finally {
  await browser.close();
}
