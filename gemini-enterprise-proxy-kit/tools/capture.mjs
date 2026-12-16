// Opens the dedicated Chrome profile on Gemini Enterprise, waits for login,
// sends one probe message through the real UI, and records every API call.
import { chromium } from "playwright-core";
import { HOME_URL } from "../src/gemini-enterprise.mjs";
import fs from "node:fs";
import path from "node:path";

const ROOT = path.resolve(import.meta.dirname, "..");
const PROFILE = path.join(ROOT, ".profile");
const OUT = path.join(ROOT, "capture");

const PROBE = process.argv[2] || "Reply with exactly: pong";

fs.mkdirSync(OUT, { recursive: true });
const log = fs.createWriteStream(path.join(OUT, "requests.jsonl"), { flags: "a" });

const ctx = await chromium.launchPersistentContext(PROFILE, {
  channel: "chrome",
  headless: false,
  viewport: null,
  ignoreDefaultArgs: ["--enable-automation"],
  args: ["--disable-blink-features=AutomationControlled"],
});
const page = ctx.pages()[0] ?? (await ctx.newPage());

const interesting = (u) =>
  !/fonts\.(googleapis|gstatic)\.com|\.(js|css|png|jpe?g|gif|webp|svg|woff2?|ico)(\?|$)/.test(u) &&
  !u.startsWith("data:");

ctx.on("request", (req) => {
  if (!/StreamAssist|Assist/.test(req.url())) return;
  log.write(JSON.stringify({ t: new Date().toISOString(), phase: "sent", method: req.method(), url: req.url(), postData: req.postData() }) + "\n");
});
ctx.on("response", async (res) => {
  if (!/StreamAssist|Assist/.test(res.url())) return;
  const body = await res.body().then((b) => b.toString("utf8")).catch((e) => "ERR " + e);
  log.write(JSON.stringify({ t: new Date().toISOString(), phase: "response", status: res.status(), url: res.url(), resHeaders: await res.allHeaders(), body }) + "\n");
});
ctx.on("requestfinished", async (req) => {
  const url = req.url();
  if (!interesting(url)) return;
  const res = await req.response();
  let body = null;
  try {
    body = (await res?.text()) ?? null;
  } catch {}
  log.write(
    JSON.stringify({
      t: new Date().toISOString(),
      method: req.method(),
      url,
      reqHeaders: await req.allHeaders(),
      postData: req.postData(),
      status: res?.status(),
      resHeaders: res ? await res.allHeaders() : null,
      body: body && body.length > 200_000 ? body.slice(0, 200_000) : body,
    }) + "\n",
  );
});

await page.goto(HOME_URL);
console.log("Waiting for login (log in through the opened Chrome window)...");
const box = page.locator('[role="textbox"], textarea, [contenteditable="true"]').first();
await page.waitForURL(/vertexaisearch\.cloud\.google\.com\/.*home/, { timeout: 0 });
await box.waitFor({ state: "visible", timeout: 0 });
console.log("LOGGED_IN");
fs.writeFileSync(path.join(OUT, "logged-in"), new Date().toISOString());

if (process.env.NO_PROBE !== "1") {
  await page.waitForTimeout(3000);
  for (let i = 0; i < 5 && (await page.locator("ucs-welcome-dialog").count()); i++) {
    await page.keyboard.press("Escape");
    const btn = page.getByRole("button", { name: /got it|close|dismiss|continue|start|done|skip/i });
    if (await btn.count()) await btn.first().click({ force: true }).catch(() => {});
    await page.waitForTimeout(1000);
  }
  await box.click({ force: true });
  await page.keyboard.type(PROBE);
  await page.keyboard.press("Enter");
  console.log("PROBE_SENT");
  await page.waitForTimeout(45_000);
  fs.writeFileSync(path.join(OUT, "probe-done"), new Date().toISOString());
  console.log("PROBE_DONE");
}
if (process.env.KEEP_OPEN !== "1") await ctx.close();
