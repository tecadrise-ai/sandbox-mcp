const fs = require("fs");
const path = require("path");
const { chromium } = require("playwright-core");

function readStdin() {
  return new Promise((resolve, reject) => {
    const chunks = [];
    process.stdin.on("data", (c) => chunks.push(c));
    process.stdin.on("end", () => resolve(Buffer.concat(chunks).toString("utf8")));
    process.stdin.on("error", reject);
  });
}

async function pageOf(browser) {
  const ctx = browser.contexts()[0] || (await browser.newContext());
  const page = ctx.pages()[0] || (await ctx.newPage());
  return page;
}

async function main() {
  const req = JSON.parse((await readStdin()) || "{}");
  const action = req.browser_action || req.action || "snapshot";
  const browser = await chromium.connectOverCDP("http://127.0.0.1:9222", { timeout: 45000 });
  const page = await pageOf(browser);
  let result = {};
  if (action === "open") {
    await page.goto(req.url || "about:blank", { waitUntil: "domcontentloaded", timeout: 30000 });
    result = { url: page.url(), title: await page.title() };
  } else if (action === "click") {
    await page.click(req.selector, { timeout: 15000 });
    result = { url: page.url(), title: await page.title() };
  } else if (action === "type") {
    await page.fill(req.selector, req.text || "", { timeout: 15000 });
    result = { url: page.url(), title: await page.title() };
  } else if (action === "snapshot") {
    const text = (await page.innerText("body").catch(() => "")) || "";
    result = {
      url: page.url(),
      title: await page.title(),
      text: text.slice(0, 8 * 1024),
    };
  } else if (action === "screenshot") {
    const png = await page.screenshot({ type: "png", fullPage: false });
    const dir = "/workspace/.sbx/screens";
    fs.mkdirSync(dir, { recursive: true });
    const stamp = new Date().toISOString().replace(/[:.]/g, "-");
    const file = path.join(dir, stamp + ".png");
    fs.writeFileSync(file, png);
    result = {
      url: page.url(),
      title: await page.title(),
      path: file,
      png_b64: png.toString("base64"),
    };
  } else {
    throw new Error("unknown browser action " + action);
  }
  console.log(JSON.stringify(result));
  process.exit(0);
}

main().catch((e) => {
  console.error(e && e.message ? e.message : String(e));
  process.exit(1);
});
