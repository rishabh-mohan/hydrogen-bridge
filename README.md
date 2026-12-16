# hydrogen-bridge

Use your Gemini Enterprise web account as a coding agent in your terminal, no API key needed.

It runs a small local server that looks like the OpenAI API to other tools. Each request is sent through a Chromium window that is logged in to the Gemini Enterprise web app. [OpenCode](https://opencode.ai) connects to that server, so you get an agent like Claude Code that can read and edit your files.

Set up for **Purdue's** Gemini Enterprise out of the box. Other organizations can point it at their own setup; see [below](#using-another-organization).

> **Unofficial.** It uses the web app the way a browser does, so it may break when the site changes. It is not an official Google integration. Follow your organization's AI guidelines.

## What you get

- Models: Gemini 4 Hydrogen / Neon / Carbon / Argon, Gemini 3.8 / 3.7 / 3.5 Flash, Gemini 3.1 Pro and Gemini 2.5 Pro (Purdue's app no longer offers Claude). The bridge asks Google which models your org offers at startup (`/v1/models`). Switch with `/models` in OpenCode.
- Effort levels (OpenCode variants): low / medium / high.
- Tool use (read, edit, run commands) emulated through the chat.
- Image and PDF attachments.
- **No stored passwords.** When you need to sign in, a browser window opens. Log in normally (SSO, 2FA) and the window closes on its own. The session is kept in `profile/` on your machine.

## Setup (Windows)

1. Install [Python 3.11+](https://www.python.org/) and [Node.js](https://nodejs.org/).
2. In this folder:
   ```powershell
   pip install -r requirements.txt
   python -m playwright install chromium
   npm install -g --allow-scripts=opencode-ai opencode-ai
   ```
3. Optionally, add this folder to your PATH so `hydrogen-manual` works from anywhere.

## Usage

```powershell
hydrogen-manual                         # OpenCode in the current folder
hydrogen-manual C:\path\to\project      # OpenCode in that folder
hydrogen-manual -Model gemini-4-neon     # start on a different model
hydrogen-manual -ShowBrowser            # keep the bridge's browser visible
hydrogen-manual -BridgeOnly             # just the server, for other OpenAI-compatible tools
hydrogen-manual -BridgeOnly -Detach     # start the server in the background and return
```

The first run opens a browser window. Sign in to Gemini Enterprise there, and it closes once you're in. After that it runs headless until your session expires.

With `-BridgeOnly`, any OpenAI-compatible client can use base URL `http://127.0.0.1:8766/v1` with any API key.

## Automatic sign-in (optional)

Google Enterprise sessions expire every few hours. Without automatic sign-in, a browser window opens each time and waits for you. There are two ways to have the bridge sign itself back in, headless, with no one at the keyboard.

### With your credentials (recommended)

Put your Purdue login in `bridge.env` next to `bridge.py` (gitignored), or in a file outside the repo named by `BRIDGE_ENV_FILE` (default: `..\.private\gemini-api\.env`):

```
PURDUE_USER=yourlogin
PURDUE_PASS=your-password
TOTP_SECRET=your-authenticator-setup-key
```

`TOTP_SECRET` is the base32 setup key of an authenticator app registered on your Microsoft account (the [purdue-sso README](https://github.com/pmxi/purdue-sso) explains how to get one). The bridge then clicks through Google's account picker, Purdue/Microsoft sign-in, the code prompt and "Stay signed in?", and prints each step (`sign-in: password`, `sign-in: code`, ...).

It never resubmits a rejected password or code (repeated bad logins lock accounts): after one rejection it stops using the credentials until restart and falls back to the sign-in window. If it gets stuck, it saves a screenshot to `stuck.png`.

**Backup:** if the built-in sign-in gets stuck (for example after Microsoft changes a page), the bridge relaunches its browser with the [purdue-sso](https://github.com/pmxi/purdue-sso) extension, gives it the same login, and lets it sign in. It stays on the extension until restart. It doesn't do this after a rejected password, which would only fail again. Build the extension once with `.\setup-autologin.ps1 -NoSettings`.

Anyone who can read this file can sign in as you, two-factor included: keep it on a machine only you use, and don't bind the bridge to a shared network.

### With the purdue-sso browser extension

The bridge can instead load the [Automatic Purdue sign-in](https://github.com/pmxi/purdue-sso) extension into its browser:

```powershell
.\setup-autologin.ps1
```

This downloads and builds the extension into `autologin/`, then opens its settings page in the bridge's browser. Enter your Purdue account, password and authenticator setup key there, wait for **Ready**, and close the window. The extension encrypts them in the bridge's `profile/` folder; the bridge itself never reads them. The same warning applies: your password and authenticator secret live in `profile/` together.

### Either way

If Google asks which account to use, the bridge picks `GE_EMAIL` (default: `PURDUE_USER@purdue.edu`). It waits up to `AUTO_SIGNIN_WAIT` seconds (default 90 with automatic sign-in, 15 without) before showing a sign-in window.

To start the bridge at logon and keep it running, point a scheduled task at `start-bridge.ps1` (headless, skips if a bridge is already listening, exits non-zero on failure so Task Scheduler can restart it).

## Token usage

Each reply reports token usage: Google's own counts when the response has them, otherwise counted locally with Google's tokenizer (`python -m pip install -r requirements-tokenizer.txt`), otherwise estimated from characters. Every upstream call is logged (counts only, no prompts) to `usage.jsonl`; see totals with `python usage_report.py [days]` or `GET /v1/usage?days=7`. Details: [USAGE.md](USAGE.md).

## Use in Claude Code

The bridge also speaks Anthropic's Messages API (`/v1/messages`), so Claude Code can run on the Gemini models with its own tools (Read, Edit, Bash, subagents, ...):

```powershell
.\claude-ge.cmd                          # Claude Code on Gemini 4 Neon, medium effort
$env:GE_MODEL = "gemini-4-hydrogen"; .\claude-ge.cmd
$env:GE_EFFORT = "low"; .\claude-ge.cmd  # low / medium / high, or auto to follow /effort
.\claude-ge.cmd -p "fix the failing test" # any claude arguments pass through
```

It starts the bridge if needed and points Claude Code at it (`ANTHROPIC_BASE_URL`). Claude model names in requests map to `GE_MODEL`, and Haiku (background tasks) to `GE_FAST_MODEL` (default `gemini-3.8-flash-low`). Every turn resends Claude Code's whole prompt (about 14k tokens, no caching upstream), so a turn takes roughly 5–15 s depending on model and effort.

## Speed

- **Effort** is the biggest lever. For a short reply: Neon low 6 s / high 10 s, Hydrogen low 5 s / high 18 s, Gemini 3.8 Flash low 3 s / high 11 s.
- **Replies end at the first command.** Google writes about 55 tokens a second, and with prompt-based tools a model can chain write-run-write-run in one reply without seeing any output (one such reply ran 65k characters, about 5 minutes). The bridge reads replies as they stream in and ends one as soon as it holds a complete shell or subagent call, or `BRIDGE_MAX_CALLS` (default 6) calls. Independent reads and searches still batch.
- **Text streams.** With `"stream": true` (Claude Code and OpenCode both ask for it), reply text is sent as Google writes it. Tool calls, and the content-filter notice, are only sent once complete.
- **Long history is cheap.** A 110k-token prompt adds only a few seconds over a one-line one (every call costs about 5 s), so the bridge still sends the whole conversation each turn.
- **Parallel requests:** up to `BRIDGE_PARALLEL` (default 3) upstream calls run at once, so subagents and several tools don't queue behind each other. Sign-in recovery still runs alone, once, even when several calls find the session expired. `BRIDGE_PARALLEL=1` restores one-at-a-time.

## Use in T3 Code

[T3 Code](https://github.com/pingdotgg/t3code) can run the bridge's models as an OpenCode provider:

1. In T3 Code, open **Settings → Providers → Add provider** and pick **OpenCode**.
2. Name it (for example `GE`) and set **Binary path** to the full path of `opencode-t3.cmd` in this folder.

Or add it to T3 Code's `settings.json` under `providerInstances`:

```json
"ge": {
  "driver": "opencode",
  "displayName": "GE",
  "accentColor": "#4285f4",
  "enabled": true,
  "config": { "binaryPath": "C:\\path\\to\\hydrogen-bridge\\opencode-t3.cmd" }
}
```

`opencode-t3.cmd` points OpenCode at this folder's `opencode.json` and starts the bridge in the background when T3 starts an OpenCode server, so the first chat may open the sign-in window. Only the bridge's models are listed (`enabled_providers` in `opencode.json`).

## Other machines and accounts

To use the bridge from another machine (for example, run it on a headless server once you have a signed-in `profile/`), set `HOST` to the address it should listen on (default `127.0.0.1`). The bridge accepts any API key, so only bind it to a private network such as Tailscale, never a public interface.

If you are signed in to several Google accounts, set `AUTHUSER` (for example `$env:AUTHUSER = "1"`) to the account index from the web app's URL (`/u/1/`).

## Request reliability

Browser calls run one at a time, including session recovery, so signing in cannot
interrupt another request. Requests waiting their turn can be cancelled too.
Disconnecting your client cancels queued work, stops retries, and aborts an active
browser fetch. Google may already have started processing that request; aborting
the connection cannot guarantee that remote computation stops.

Set `UPSTREAM_TIMEOUT` to limit each browser fetch (default 600 seconds), and
`REQUEST_TIMEOUT` to limit the whole chat request, including queueing, uploads,
sign-in and retries (default 1200 seconds). Streaming clients receive keepalive
comments while waiting; answer text still arrives once generation finishes.

Errors include a specific `error.type`, a `retryable` hint, and an upstream HTTP
status when available. Network failures, rate limits, permission denials and
timeouts do not trigger sign-in. A 401 or explicit `UNAUTHENTICATED` response gets
one session-recovery attempt. Other failed POSTs are not automatically replayed,
because the server may have received them. Rate-limit HTTP responses preserve
`Retry-After`. After streaming headers have been sent, failures are delivered as
an SSE error object followed by `[DONE]`, rather than changing the HTTP status.

Google does not report token usage, so the `usage` in each response is a rough
estimate from the prompt and reply length (attachments are not counted). It lets
clients such as OpenCode know when to compact a long conversation.

Run the tests without a Google account:

```powershell
python -m playwright install chromium
python -m unittest discover -v
```

## Content filter

Organizations can run Google's Model Armor on prompts *and* replies. When the model's reply is blocked, the bridge asks again (up to twice), since replies vary. If it is still blocked, the bridge retries with less history. If that fails too, it returns a `content_filter_error` (HTTP 403, or an SSE error if streaming has started). Rephrase to try again. This is distinct from a Google permission denial and does not trigger sign-in.

## Using another organization

Open your Gemini Enterprise web app with your browser's dev tools open (Network tab), send a message, and find the `widgetStreamAssist` request. Then set these environment variables before running:

| Variable | Where to find it | Example |
|---|---|---|
| `GE_CONFIG_ID` | the `cid/...` part of the web app URL | `3d214ebb-...` |
| `GE_ENGINE` | `collections/.../engines/...` in the request body | `collections/default_collection/engines/your-app` |
| `GE_PROJECT` | `projects/<number>/locations/us` in the request body | `projects/123456789/locations/us` |
| `GE_WEB_KEY` | the `key=` parameter of the request URL (public site key) | `AIza...` |
| `GE_TIME_ZONE` | your time zone (optional) | `America/New_York` |

## Files

- `bridge.py`: the server
- `transport.py` / `request_runtime.py`: browser calls, cancellation and errors
- `run.ps1` / `hydrogen-manual.cmd`: the launcher
- `start-bridge.ps1`: headless background start, for a logon scheduled task
- `token_usage.py` / `usage_report.py`: token counting and the usage summary ([USAGE.md](USAGE.md))
- `gemini-enterprise-proxy-kit/`: an experimental Node version of the proxy (see its README)
- `opencode-t3.cmd`: OpenCode launcher for T3 Code (starts the bridge if needed)
- `claude-ge.cmd` / `anthropic_api.py`: Claude Code on the Gemini models (Anthropic Messages API)
- `opencode.json`: OpenCode provider and model settings

`profile/`, `bridge.env`, the logs, `usage.jsonl`, `stuck.png` and the saved responses contain your session, credentials and prompts. They are gitignored. **Don't share them.**
