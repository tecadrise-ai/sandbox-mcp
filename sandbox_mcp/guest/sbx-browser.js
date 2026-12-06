const fs = require("fs");
const net = require("net");
const path = require("path");
const { chromium } = require("playwright-core");

function waitCdp(port, ms) {
  const t0 = Date.now();
  return new Promise((resolve, reject) => {
    const once = () => {
      const s = net.connect({ host: "127.0.0.1", port }, () => {
        s.end();
        resolve();
      });
      s.on("error", () => {
        s.destroy();
        if (Date.now() - t0 > ms) {
          reject(new Error("chromium CDP 127.0.0.1:" + port + " not ready after " + ms + "ms"));
          return;
        }
        setTimeout(once, 100);
      });
    };
    once();
  });
}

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

function flushExit(stream, text, code) {
  const payload = text.endsWith("\n") ? text : text + "\n";
  stream.write(payload, () => {
    process.exit(code);
  });
}

async function closeBrowser(browser) {
  if (!browser) {
    return;
  }
  try {
    await browser.close();
  } catch (e) {}
}

async function main() {
  let browser;
  try {
    const req = JSON.parse((await readStdin()) || "{}");
    const action = req.browser_action || req.action || "snapshot";
    await waitCdp(9222, 30000);
    browser = await chromium.connectOverCDP("http://127.0.0.1:9222", { timeout: 15000 });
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
      let saved = "";
      let warning = "";
      try {
        const dir = "/workspace/.sbx/screens";
        fs.mkdirSync(dir, { recursive: true });
        const stamp = new Date().toISOString().replace(/[:.]/g, "-");
        const file = path.join(dir, stamp + ".png");
        fs.writeFileSync(file, png);
        saved = file;
      } catch (e) {
        warning =
          "could not save screenshot to /workspace/.sbx/screens: " +
          (e && e.message ? e.message : String(e));
      }
      result = {
        url: page.url(),
        title: await page.title(),
        path: saved,
        warning: warning,
        png_b64: png.toString("base64"),
      };
    } else {
      throw new Error("unknown browser action " + action);
    }
    await closeBrowser(browser);
    flushExit(process.stdout, JSON.stringify(result), 0);
  } catch (e) {
    await closeBrowser(browser);
    const msg = e && e.message ? e.message : String(e);
    flushExit(process.stderr, msg, 1);
  }
}

main();
