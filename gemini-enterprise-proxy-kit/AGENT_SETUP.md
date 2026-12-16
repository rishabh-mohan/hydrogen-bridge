# Agent setup: Gemini Enterprise → OpenCode proxy

You are setting up a local proxy so the user's OpenCode (and, if they use T3 Code, T3's orchestrator through OpenCode) can use the models in their school's Gemini Enterprise web chat: Claude Opus 5.5, Claude Sonnet 5.5, Gemini 4 Hydrogen / Carbon / Argon, Gemini 3.x, and more. The proxy serves an OpenAI-compatible API on `http://127.0.0.1:8788/v1`. Read `README.md` in this folder for how it works.

The user's own login is the only credential. It lives in a Chrome profile this proxy creates (`.profile/` in the install folder). Never print, copy, log, upload or share anything from `.profile/`, `proxy.log` or `capture/`, and never ask the user for their password. They type it into Google's own login page.

## Prerequisites (check, and install with the user's OK if missing)

- macOS (`install.sh` uses launchd; on Linux or Windows, see "Other platforms" at the end).
- Google Chrome in `/Applications`.
- Node.js 20+ (`node -v`).
- OpenCode (`opencode --version`).
- A Gemini Enterprise account that opens in the browser at a URL like `https://vertexaisearch.cloud.google.com/u/0/us/home/cid/<id>`. The defaults are Purdue's. If the user is not at Purdue, ask them to open Gemini Enterprise in their browser and paste the address-bar URL.

## Steps

1. **Install location.** Copy this folder to `~/.config/opencode/gemini-enterprise-proxy` (create it if needed). If that folder already exists, ask before overwriting.

2. **Install and log in.** From that folder run `./install.sh` (Purdue) or `./install.sh '<their GE URL>'`. It installs dependencies, runs the unit tests, installs launchd agent `local.gemini-enterprise-proxy`, and starts it. A Chrome window opens on Gemini Enterprise. **Tell the user to log in there with their school account (SSO / Duo) and then leave the window alone.** The script waits up to 10 minutes and prints the model list when the proxy is up. If port 8788 is taken, rerun with `GE_PROXY_PORT=<port> ./install.sh` and use that port below.

3. **Verify the API.** All of these must succeed:
   ```sh
   curl -s http://127.0.0.1:8788/v1/models
   curl -s http://127.0.0.1:8788/v1/chat/completions -H 'content-type: application/json' \
     -d '{"model":"claude-opus-5-5","messages":[{"role":"user","content":"Reply with just your model name."}]}'
   ```
   The second should answer with "Claude Opus 5.5" (or similar).

4. **Add the OpenCode provider.** Find the user's global OpenCode config: `~/.config/opencode/opencode.jsonc` or `opencode.json`. If neither exists, create `opencode.json` with `{"$schema": "https://opencode.ai/config.json", "provider": {}}`. Back the file up first. Merge the `purdue-gemini` entry from `opencode-provider.json` into its `provider` object, keeping everything else and any comments. If you changed the port, change `baseURL` to match. Model IDs must match what `/v1/models` returned. Add entries for any extra models it listed and drop any it didn't.

5. **Verify OpenCode.** `opencode models purdue-gemini` must list the models. Then run a real agent task in a throwaway folder:
   ```sh
   mkdir -p /tmp/ge-test && cd /tmp/ge-test && printf 'def add(a, b):\n    return a - b\n' > calc.py
   opencode run -m purdue-gemini/claude-opus-5-5 "calc.py has a bug. Fix it and show me the fixed file."
   ```
   `calc.py` must end up with `return a + b`.

6. **T3 Code (only if the user uses it).** T3 lists OpenCode models from the OpenCode config, so nothing else is needed. If you can call T3's `orchestrator_capabilities`, confirm that the `opencode` provider lists `purdue-gemini/...` models. You can confirm with a small `delegate_task` using `{"providerInstanceId": "opencode", "model": "purdue-gemini/claude-opus-5-5"}`.

7. **Report** to the user what you ran and what each check printed. Tell them the following:
   - If the Google session ever expires, a Chrome window pops up. They log in there and it carries on.
   - Every request appears as a new chat in their Gemini Enterprise history.
   - The proxy only forwards text, so images and file attachments are dropped.

## Troubleshooting

- **Logs:** `~/.config/opencode/gemini-enterprise-proxy/proxy.log`. There's one line per completion: model, prompt size, latency and tool calls.
- **Restart:** `launchctl kickstart -k gui/$(id -u)/local.gemini-enterprise-proxy`. **Stop:** `launchctl bootout gui/$(id -u)/local.gemini-enterprise-proxy`.
- **`model id ... is invalid`:** that model isn't enabled for their organization. Use the IDs from `/v1/models`.
- **401 / 403 that doesn't go away after logging in:** confirm the Gemini Enterprise URL (step 2). For non-Purdue organizations, the web app might use a different public API key. In that case, stop the agent and run `npm run capture`. Send one chat message in the window that opens, then read the `key=` parameter of a `widgetStreamAssist` URL in `capture/requests.jsonl` and set it as `GE_API_KEY` in the plist's EnvironmentVariables. `capture/` contains the user's cookies, so delete it when done and never show its contents.
- **The model says it can't use tools or access files:** the framing text in `renderPrompt` in `src/protocol.mjs` is what persuades the model. Check `proxy.log` for `calls=[...]`.
- **`npm run check`** sends a live test to Opus and Hydrogen. Stop the agent first, because only one Chrome can use the profile at a time.

## Other platforms

Run `npm ci && GE_URL='<their GE URL>' npm start` under any service manager (systemd user unit, pm2, Task Scheduler) with Google Chrome installed. Login works the same way: the first start opens a Chrome window.
