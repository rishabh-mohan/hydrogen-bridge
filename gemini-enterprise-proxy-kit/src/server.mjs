#!/usr/bin/env node
// OpenAI-compatible endpoint backed by Purdue's Gemini Enterprise web chat.
import http from "node:http";
import crypto from "node:crypto";
import fs from "node:fs";
import {
  AuthError,
  HOME_URL,
  createSession,
  listModels,
  openSession,
  streamAssist,
} from "./gemini-enterprise.mjs";
import { ToolCallParser, renderPrompt } from "./protocol.mjs";

const PORT = Number(process.env.GE_PROXY_PORT || 8788);
const HOST = process.env.GE_PROXY_HOST || "127.0.0.1";
const REFRESH_MS = 30 * 60 * 1000;

const log = (...a) => console.error(new Date().toISOString(), ...a);

// Owns the Chrome profile. Headless while the Google session is valid; a
// visible login window while it is not.
const browser = {
  ctx: null,
  page: null,
  relogin: null,
  launching: null,

  async launch(headless) {
    const old = this.ctx;
    this.ctx = null;
    await old?.close().catch(() => {});
    const { ctx, page } = await openSession({ headless });
    ctx.on("close", () => {
      if (this.ctx !== ctx) return;
      log("Chrome context closed unexpectedly; relaunching on next request");
      this.ctx = null;
    });
    ({ ctx: this.ctx, page: this.page } = { ctx, page });
  },

  async get() {
    if (!this.ctx) {
      this.launching ??= this.launch(true).finally(() => (this.launching = null));
      await this.launching;
    }
    return this.ctx;
  },

  // Converges to a logged-in headless context. Concurrent callers share one run.
  ensureLogin() {
    this.relogin ??= (async () => {
      try {
        if (await this.works()) return;
        log("Google session invalid; opening a Chrome window to log in:", HOME_URL);
        await this.launch(false);
        while (!(await this.works())) await new Promise((r) => setTimeout(r, 3000));
        log("Logged in; switching back to headless");
        await this.launch(true);
      } finally {
        this.relogin = null;
      }
    })();
    return this.relogin;
  },

  async works() {
    try {
      models = await listModels(await this.get());
      return true;
    } catch (e) {
      if (e instanceof AuthError) return false;
      throw e;
    }
  },
};

let models = [];

function openaiError(res, status, message, type = "upstream_error") {
  if (!res.headersSent) res.writeHead(status, { "content-type": "application/json" });
  res.end(JSON.stringify({ error: { message, type } }));
}

const estimateTokens = (s) => Math.ceil(s.length / 4);

// Runs one completion and calls `emit` with protocol events. Retries once on
// an auth failure that happens before any output, after refreshing the login.
async function complete(body, emit, signal) {
  const model = String(body.model || "").split("/").pop();
  const prompt = renderPrompt(body);
  const t0 = Date.now();
  const stats = { text: 0, reasoning: 0, calls: [] };
  const inner = emit;
  emit = (ev) => {
    if (ev.type === "tool_call") stats.calls.push(ev.name);
    else stats[ev.type] += ev.text.length;
    inner(ev);
  };
  const done = (how) =>
    log(
      `${model} ${how} prompt=${prompt.length}ch ${Date.now() - t0}ms text=${stats.text}ch reasoning=${stats.reasoning}ch calls=[${stats.calls}]`,
    );
  if (process.env.GE_DEBUG_PROMPT) fs.writeFileSync(process.env.GE_DEBUG_PROMPT, prompt);
  for (let attempt = 0; ; attempt++) {
    let started = false;
    try {
      const ctx = await browser.get();
      const session = await createSession(ctx);
      const parser = new ToolCallParser();
      const upstream = new AbortController();
      signal.addEventListener("abort", () => upstream.abort(), { once: true });
      for await (const ev of streamAssist(ctx, { session, text: prompt, modelId: model, signal: upstream.signal })) {
        started = true;
        if (ev.type === "thought") emit({ type: "reasoning", text: ev.text });
        else for (const out of parser.push(ev.text)) emit(out);
        if (parser.done) break; // leaving the loop cancels the upstream body
      }
      for (const out of parser.end()) emit(out);
      done(parser.done ? "stop-after-calls" : "end");
      return { prompt, model };
    } catch (e) {
      if (e instanceof AuthError && !started && attempt === 0) {
        log("auth failed, refreshing login:", e.message);
        await browser.ensureLogin();
        continue;
      }
      if (e.name === "AbortError" && signal.aborted) {
        done("client-aborted");
        return { prompt, model };
      }
      throw e;
    }
  }
}

async function chatCompletions(req, res) {
  const chunks = [];
  for await (const c of req) chunks.push(c);
  const body = JSON.parse(Buffer.concat(chunks).toString("utf8"));
  const id = `chatcmpl-${crypto.randomBytes(12).toString("hex")}`;
  const created = Math.floor(Date.now() / 1000);
  const client = new AbortController();
  res.on("close", () => client.abort());

  let text = "";
  let reasoning = "";
  const calls = [];

  if (!body.stream) {
    const { prompt, model } = await complete(
      body,
      (ev) => {
        if (ev.type === "text") text += ev.text;
        else if (ev.type === "reasoning") reasoning += ev.text;
        else calls.push(ev);
      },
      client.signal,
    );
    res.writeHead(200, { "content-type": "application/json" });
    res.end(
      JSON.stringify({
        id,
        object: "chat.completion",
        created,
        model,
        choices: [
          {
            index: 0,
            message: {
              role: "assistant",
              content: text || null,
              ...(reasoning && { reasoning_content: reasoning }),
              ...(calls.length && {
                tool_calls: calls.map((c) => ({
                  id: c.id,
                  type: "function",
                  function: { name: c.name, arguments: c.arguments },
                })),
              }),
            },
            finish_reason: calls.length ? "tool_calls" : "stop",
          },
        ],
        usage: {
          prompt_tokens: estimateTokens(prompt),
          completion_tokens: estimateTokens(text + reasoning),
          total_tokens: estimateTokens(prompt + text + reasoning),
        },
      }),
    );
    return;
  }

  const model = String(body.model || "").split("/").pop();
  const chunk = (delta, finish_reason = null, extra = {}) =>
    `data: ${JSON.stringify({ id, object: "chat.completion.chunk", created, model, choices: [{ index: 0, delta, finish_reason }], ...extra })}\n\n`;
  const start = () => {
    if (res.headersSent) return;
    res.writeHead(200, { "content-type": "text/event-stream; charset=utf-8", "cache-control": "no-cache" });
    res.write(chunk({ role: "assistant", content: "" }));
  };

  try {
    const { prompt } = await complete(
      body,
      (ev) => {
        start();
        if (ev.type === "text") {
          text += ev.text;
          res.write(chunk({ content: ev.text }));
        } else if (ev.type === "reasoning") {
          reasoning += ev.text;
          res.write(chunk({ reasoning_content: ev.text }));
        } else {
          const index = calls.push(ev) - 1;
          res.write(
            chunk({
              tool_calls: [{ index, id: ev.id, type: "function", function: { name: ev.name, arguments: ev.arguments } }],
            }),
          );
        }
      },
      client.signal,
    );
    start();
    const usage = {
      prompt_tokens: estimateTokens(prompt),
      completion_tokens: estimateTokens(text + reasoning),
      total_tokens: estimateTokens(prompt + text + reasoning),
    };
    res.write(chunk({}, calls.length ? "tool_calls" : "stop", { usage }));
    res.end("data: [DONE]\n\n");
  } catch (e) {
    log("completion failed:", e);
    if (!res.headersSent) return openaiError(res, e instanceof AuthError ? 401 : 502, String(e.message || e));
    res.write(`data: ${JSON.stringify({ error: { message: String(e.message || e), type: "upstream_error" } })}\n\n`);
    res.end("data: [DONE]\n\n");
  }
}

const server = http.createServer(async (req, res) => {
  const path = new URL(req.url, "http://x").pathname.replace(/^\/v1/, "");
  try {
    if (req.method === "GET" && path === "/models") {
      res.writeHead(200, { "content-type": "application/json" });
      return res.end(
        JSON.stringify({
          object: "list",
          data: models.map((m) => ({ id: m.id, object: "model", owned_by: "gemini-enterprise", name: m.name })),
        }),
      );
    }
    if (req.method === "POST" && path === "/chat/completions") return await chatCompletions(req, res);
    if (req.method === "GET" && path === "/health") {
      res.writeHead(200, { "content-type": "application/json" });
      return res.end(JSON.stringify({ ok: true, models: models.length }));
    }
    openaiError(res, 404, `No route for ${req.method} ${req.url}`, "not_found");
  } catch (e) {
    log("request failed:", e);
    openaiError(res, 500, String(e.message || e), "proxy_error");
  }
});

await browser.launch(true);
await browser.ensureLogin();
log(`models: ${models.map((m) => m.id).join(", ")}`);
setInterval(() => browser.page?.reload().catch((e) => log("refresh failed:", e.message)), REFRESH_MS).unref();
for (const sig of ["SIGINT", "SIGTERM"]) {
  process.on(sig, async () => {
    const ctx = browser.ctx;
    browser.ctx = null;
    await ctx?.close().catch(() => {});
    process.exit(0);
  });
}
server.listen(PORT, HOST, () => log(`Gemini Enterprise proxy on http://${HOST}:${PORT}/v1`));
