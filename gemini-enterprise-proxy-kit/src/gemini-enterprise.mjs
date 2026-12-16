// Client for Gemini Enterprise's widget API, authenticated with the Google
// session cookies of the dedicated Chrome profile in .profile/.
import { chromium } from "playwright-core";
import crypto from "node:crypto";
import path from "node:path";

export const ROOT = path.resolve(import.meta.dirname, "..");
export const PROFILE = path.join(ROOT, ".profile");

const ORIGIN = "https://vertexaisearch.cloud.google.com";
// GE_URL is the Gemini Enterprise home URL from the browser, e.g.
// https://vertexaisearch.cloud.google.com/u/0/us/home/cid/<config id>. Defaults are Purdue's.
const fromUrl = process.env.GE_URL?.match(/\/u\/\d+\/([a-z0-9-]+)\/home\/cid\/([0-9a-f-]+)/);
const CONFIG_ID = process.env.GE_CONFIG_ID || fromUrl?.[2] || "3d214ebb-d244-423a-a021-61b49b8b5f09";
const LOCATION = process.env.GE_LOCATION || fromUrl?.[1] || "us";
// Public browser key of the Gemini Enterprise web app (shipped in its JS), not a user secret.
const API_KEY = process.env.GE_API_KEY || "AIzaSyD9imQMsvN72Z2__FTNHdWKoyNaq1q2TI4";
const API_HOST = LOCATION === "global" ? "discoveryengine.clients6.google.com" : `${LOCATION}-discoveryengine.clients6.google.com`;
const API = `https://${API_HOST}/v1alpha/locations/${LOCATION}`;
export const HOME_URL = `${ORIGIN}/u/0/${LOCATION}/home/cid/${CONFIG_ID}`;

export class AuthError extends Error {}

// A headless Chrome holding the profile keeps Google's rotating cookies fresh.
export async function openSession({ headless = true } = {}) {
  const ctx = await chromium.launchPersistentContext(PROFILE, {
    channel: "chrome",
    headless,
    ignoreDefaultArgs: ["--enable-automation"],
    args: ["--disable-blink-features=AutomationControlled"],
  });
  const page = ctx.pages()[0] ?? (await ctx.newPage());
  await page.goto(HOME_URL, { waitUntil: "domcontentloaded" });
  return { ctx, page };
}

async function headers(ctx) {
  const jar = await ctx.cookies([`https://${API_HOST}`, "https://google.com"]);
  const get = (n) => jar.find((c) => c.name === n)?.value;
  const sapisid = get("SAPISID") ?? get("__Secure-3PAPISID");
  if (!sapisid) throw new AuthError("No Google session in the profile");
  const ts = Math.floor(Date.now() / 1000);
  const hash = (v) => `${ts}_${crypto.createHash("sha1").update(`${ts} ${v} ${ORIGIN}`).digest("hex")}`;
  const auth = [
    `SAPISIDHASH ${hash(sapisid)}`,
    get("__Secure-1PAPISID") && `SAPISID1PHASH ${hash(get("__Secure-1PAPISID"))}`,
    get("__Secure-3PAPISID") && `SAPISID3PHASH ${hash(get("__Secure-3PAPISID"))}`,
  ].filter(Boolean);
  const seen = new Set();
  const cookie = jar
    .filter((c) => !seen.has(c.name) && seen.add(c.name))
    .map((c) => `${c.name}=${c.value}`)
    .join("; ");
  return {
    authorization: auth.join(" "),
    cookie,
    "content-type": "application/json",
    origin: ORIGIN,
    referer: `${ORIGIN}/`,
    "x-goog-authuser": "0",
    "x-goog-api-client": "gemini-enterprise-classic/1.0.0",
    "user-agent":
      "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/157.0.0.0 Safari/537.36",
  };
}

async function call(ctx, method, body, signal) {
  const res = await fetch(`${API}/${method}?key=${API_KEY}`, {
    method: "POST",
    headers: await headers(ctx),
    body: JSON.stringify({
      configId: CONFIG_ID,
      additionalParams: { token: "-", origin: "ORIGIN_UNSPECIFIED" },
      ...body,
    }),
    signal,
  });
  if (res.status === 401 || res.status === 403) {
    throw new AuthError(`${method} ${res.status}: ${(await res.text()).slice(0, 300)}`);
  }
  if (!res.ok) throw new Error(`${method} ${res.status}: ${(await res.text()).slice(0, 500)}`);
  return res;
}

// Models the end-user web UI offers, as {id, name}.
export async function listModels(ctx) {
  const res = await call(ctx, "lookupWidgetConfig", {
    widgetConfigId: CONFIG_ID,
    modelInfoView: "END_USER_WEB",
  });
  const find = (o) => {
    if (!o || typeof o !== "object") return null;
    if (Array.isArray(o.resolvedModels)) return o.resolvedModels;
    for (const v of Object.values(o)) {
      const hit = find(v);
      if (hit) return hit;
    }
    return null;
  };
  return (find(await res.json()) ?? [])
    .filter((m) => m.modelId)
    .map((m) => ({ id: m.modelId, name: m.displayName }));
}

export async function createSession(ctx) {
  const res = await call(ctx, "widgetCreateSession", {
    createSessionRequest: { session: { name: "-", displayName: "" } },
  });
  return (await res.json()).session.name;
}

// Yields each top-level JSON object of the streamed `[{...},{...}]` array.
async function* jsonArrayItems(body) {
  const decoder = new TextDecoder();
  let buf = "";
  let depth = 0;
  let inStr = false;
  let esc = false;
  let start = -1;
  for await (const chunk of body) {
    const base = buf.length;
    buf += decoder.decode(chunk, { stream: true });
    for (let i = base; i < buf.length; i++) {
      const ch = buf[i];
      if (inStr) {
        if (esc) esc = false;
        else if (ch === "\\") esc = true;
        else if (ch === '"') inStr = false;
      } else if (ch === '"') inStr = true;
      else if (ch === "{") {
        if (depth++ === 0) start = i;
      } else if (ch === "}" && --depth === 0) {
        yield JSON.parse(buf.slice(start, i + 1));
        buf = buf.slice(i + 1);
        i = -1;
        start = -1;
      }
    }
  }
}

// Yields {type: "text" | "thought", text} deltas of the model's answer.
export async function* streamAssist(ctx, { session, text, modelId, signal }) {
  const res = await call(
    ctx,
    "widgetStreamAssist",
    {
      streamAssistRequest: {
        session,
        query: { parts: [{ text }] },
        filter: "",
        fileIds: [],
        answerGenerationMode: "NORMAL",
        agentsSpec: {},
        toolsSpec: {},
        languageCode: "en-US",
        userMetadata: { timeZone: Intl.DateTimeFormat().resolvedOptions().timeZone },
        assistSkippingMode: "REQUEST_ASSIST",
        assistGenerationConfig: { modelId },
      },
    },
    signal,
  );
  for await (const item of jsonArrayItems(res.body)) {
    if (item.error) throw new Error(`widgetStreamAssist: ${JSON.stringify(item.error).slice(0, 500)}`);
    const answer = item.streamAssistResponse?.answer;
    for (const reply of answer?.replies ?? []) {
      const c = reply.groundedContent?.content;
      if (typeof c?.text !== "string" || !c.text) continue;
      yield c.thought ? { type: "thought", text: c.text } : { type: "text", text: c.text };
    }
    if (answer?.state === "FAILED" || answer?.state === "SKIPPED") {
      throw new Error(`Assist ${answer.state}: ${JSON.stringify(answer).slice(0, 500)}`);
    }
  }
}
