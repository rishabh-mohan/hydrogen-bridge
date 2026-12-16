# Gemini Enterprise proxy

OpenAI-compatible endpoint (`http://127.0.0.1:8788/v1`) for the models in a Gemini Enterprise web chat (default: Purdue's), so OpenCode, and T3's orchestrator through OpenCode, can use them. At Purdue those are Claude Opus 5.5, Claude Sonnet 5.5, Gemini 4 Hydrogen / Carbon / Argon, Gemini 3.8 / 3.7 / 3.5 Flash, Gemini 3.1 Pro, and Gemini 2.5 Pro.

Setting it up with an agent? Hand it `AGENT_SETUP.md`.

## How it works

- `src/gemini-enterprise.mjs` calls the same `widgetCreateSession` / `widgetStreamAssist` API the web UI uses. It authenticates with the Google cookies of a dedicated Chrome profile (`.profile/`) plus a computed `SAPISIDHASH`. A headless Chrome keeps that profile's cookies fresh.
- `src/protocol.mjs` turns an OpenAI chat request (system prompt, history, tool schemas) into one prompt. It parses `<tool_call>{json}</tool_call>` blocks in the reply back into OpenAI `tool_calls`. Gemini "thought" parts stream as `reasoning_content`.
- `src/server.mjs` serves `/v1/models`, `/v1/chat/completions` (streaming and non-streaming), and `/health`. Each request uses a new Gemini Enterprise session.

## Running

`./install.sh [GE URL]` installs and starts launchd agent `local.gemini-enterprise-proxy` and logs to `proxy.log`. Settings are environment variables: `GE_URL` (the Gemini Enterprise home URL from the browser), `GE_PROXY_PORT` (8788), and optionally `GE_CONFIG_ID`, `GE_LOCATION`, `GE_API_KEY`.

```sh
launchctl kickstart -k gui/$(id -u)/local.gemini-enterprise-proxy   # restart
launchctl bootout gui/$(id -u)/local.gemini-enterprise-proxy        # stop
npm test        # protocol unit tests
npm run check   # live call to Opus 5.5 and Gemini 4 Hydrogen (stop the agent first: one Chrome per profile)
```

**Login:** on first start, and whenever Google's session expires, the proxy opens a visible Chrome window on Gemini Enterprise. Log in there. The proxy switches back to headless on its own and retries.

**If Google changes the API:** stop the agent, run `npm run capture`, use the chat in the window that opens, and read `capture/requests.jsonl`. It contains your cookies, so delete it afterward and never share it.

## Limits

- Text only. Images and file attachments are replaced with a note.
- There is no reasoning-effort control upstream. The API rejects IDs like `claude-opus-5-5-max`.
- Tool calling is prompt-based, so a model can occasionally emit a malformed call. When that happens, the call shows up as text.
- Verified prompt sizes: about 400k tokens (Claude Sonnet 5.5) and about 600k tokens (Gemini 3.8 Flash).
