"""OpenAI-compatible local endpoint backed by the Gemini Enterprise web app.

Runs the real API call inside a logged-in Chromium page, so the browser supplies
your session cookies. When the session expires it signs in again by itself if
PURDUE_USER / PURDUE_PASS / TOTP_SECRET are set (bridge.env or BRIDGE_ENV_FILE, both
outside git); otherwise a browser window opens for you to log in, and closes again
once you're signed in.
"""
import base64
import hashlib
import hmac
import json
import os
import re
import struct
import sys
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import asyncio
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from playwright.async_api import async_playwright
from token_usage import measure_usage, with_attempts
from transport import BrowserTransport, BridgeError, CALL_JS
from request_runtime import TEXT_SINK, chat_response

HERE = Path(__file__).parent
# Sign-in pages use curly quotes; don't let printing them crash on a Windows console or redirected log.
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(errors="replace")
    except (AttributeError, ValueError):
        pass


def load_env_file(path):
    """Read KEY=VALUE lines from a local settings file; real environment variables win."""
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return
    for line in lines:
        key, sep, value = line.strip().partition("=")
        if sep and key and not key.startswith("#"):
            os.environ.setdefault(key.strip(), value.strip().strip('"'))


load_env_file(HERE / "bridge.env")  # gitignored; see README
# A private settings file kept outside the repo (the proxy kit's default location).
load_env_file(Path(os.environ.get("BRIDGE_ENV_FILE") or HERE.parent / ".private" / "gemini-api" / ".env"))
# Org-specific IDs. Defaults are Purdue's; other orgs: see README ("Using another organization").
CONFIG_ID = os.environ.get("GE_CONFIG_ID", "3d214ebb-d244-423a-a021-61b49b8b5f09")
ENGINE = os.environ.get("GE_ENGINE", "collections/default_collection/engines/purdue-prod-geminienterprise-app")
WEB_KEY = os.environ.get("GE_WEB_KEY", "AIzaSyD9imQMsvN72Z2__FTNHdWKoyNaq1q2TI4")  # the site's public browser key, not a credential
TIME_ZONE = os.environ.get("GE_TIME_ZONE", "America/Indianapolis")
ENDPOINT = f"https://us-discoveryengine.clients6.google.com/v1alpha/locations/us/widgetStreamAssist?key={WEB_KEY}"
HOME = f"https://vertexaisearch.cloud.google.com/us/home/cid/{CONFIG_ID}"
AUTHUSER = os.environ.get("AUTHUSER", "0")
PORT = int(os.environ.get("PORT", "8766"))
HOST = os.environ.get("HOST", "127.0.0.1")
DEFAULT_MODEL = os.environ.get("MODEL", "gemini-4-hydrogen")
HEADLESS = os.environ.get("HEADLESS") == "1"
LOGIN_TIMEOUT = int(os.environ.get("LOGIN_TIMEOUT", "600"))  # seconds to wait for you to sign in
# Optional sign-in extension (Chromium build), e.g. the one setup-autologin.ps1 builds.
_ext = os.environ.get("GE_EXTENSION") or str(HERE / "autologin" / "purdue-sso" / "dist" / "chrome")
EXTENSION = _ext if (Path(_ext) / "manifest.json").is_file() else None
# Automatic sign-in with your own Purdue login: username, password, authenticator setup key.
CREDENTIALS = all(os.environ.get(k) for k in ("PURDUE_USER", "PURDUE_PASS", "TOTP_SECRET"))
# With the extension or credentials, give them time to sign in on their own before showing a window.
AUTO_SIGNIN_WAIT = int(os.environ.get("AUTO_SIGNIN_WAIT", "90" if EXTENSION or CREDENTIALS else "15"))
# Picks this account on Google's sign-in page, if it asks.
PROFILE = Path(os.environ.get("GE_PROFILE") or HERE / "profile")  # browser profile (holds the session)
GE_EMAIL = os.environ.get("GE_EMAIL") or (
    re.sub(r"@purdue\.edu$", "", os.environ.get("PURDUE_USER", ""), flags=re.I) + "@purdue.edu"
    if os.environ.get("PURDUE_USER") else "")

PROJECT = os.environ.get("GE_PROJECT", "projects/399990213106/locations/us")
API = "https://us-discoveryengine.clients6.google.com"

state = {"page": None, "server_token": None, "login_lock": asyncio.Lock()}


# ---------- sign-in (automatic with credentials, else manual in a visible window) ----------

READY = '[role="textbox"], textarea, [contenteditable="true"]'
APP_HOST = "vertexaisearch.cloud.google.com"


async def vis(page, sel):
    try:
        return await page.locator(sel).first.is_visible()
    except Exception:
        return False


async def signed_in(page):
    return urlparse(page.url).hostname == APP_HOST and await vis(page, READY)


def sniff(req):  # reuse the app's X-Server-Token if it sends one
    tok = req.headers.get("x-server-token")
    if tok:
        state["server_token"] = tok


async def open_browser(headless):
    """(Re)launch the persistent browser profile, visible or headless."""
    state["server_token"] = None
    if state.get("ctx"):
        try:
            await state["ctx"].close()
        except Exception:
            pass  # The old browser may have crashed already.
    args = ["--disable-blink-features=AutomationControlled"]
    # With credentials the bridge signs in itself and loads the extension only as a backup (ext_mode),
    # so the two never fill the same form at once.
    ext = EXTENSION if EXTENSION and (state.get("ext_mode") or not CREDENTIALS) else None
    if ext:  # extensions need full Chromium ("chromium" channel), also when headless
        args += [f"--disable-extensions-except={ext}", f"--load-extension={ext}"]
    ctx = await state["pw"].chromium.launch_persistent_context(
        str(PROFILE), headless=headless, viewport=None,
        ignore_default_args=["--enable-automation", "--disable-extensions"], args=args,
        **({"channel": "chromium"} if ext else {}))
    ctx.on("request", sniff)
    state["ctx"] = ctx
    state["page"] = ctx.pages[0] if ctx.pages else await ctx.new_page()


async def pick_google_account(page):
    """On Google's sign-in page, choose GE_EMAIL (account list or email box); Purdue SSO follows."""
    if not GE_EMAIL or urlparse(page.url).hostname != "accounts.google.com":
        return
    try:
        listed = page.locator(f'[data-identifier="{GE_EMAIL}" i]').first
        if await listed.is_visible():
            await listed.click()
            return
        box = page.locator('input[type="email"]').first
        if await box.is_visible() and not await box.input_value():
            await box.fill(GE_EMAIL)
            await box.press("Enter")
    except Exception:
        pass  # the page changed under us; try again on the next tick


class SignInRejected(RuntimeError):
    """Automatic sign-in must stop: never resubmit (repeat bad logins lock accounts)."""


class CredentialsRejected(SignInRejected):
    """The page showed an error for the password or code, so the saved credentials are likely wrong."""


def need(name):
    v = os.environ.get(name)
    if not v:
        raise RuntimeError(f"automatic sign-in needs {name} (bridge.env or BRIDGE_ENV_FILE)")
    return v


def totp(secret, now=None):
    """The 6-digit authenticator code (RFC 6238) for a base32 setup key or an otpauth://totp/ URI."""
    if secret.strip().lower().startswith("otpauth://"):
        secret = (parse_qs(urlparse(secret.strip()).query).get("secret") or [""])[0]
    s = re.sub(r"[\s=]", "", secret).upper()
    key = base64.b32decode(s + "=" * (-len(s) % 8))
    h = hmac.new(key, struct.pack(">Q", int((now or time.time()) // 30)), hashlib.sha1).digest()
    o = h[19] & 15
    return f"{(struct.unpack('>I', h[o:o + 4])[0] & 0x7FFFFFFF) % 1_000_000:06d}"


OTC = 'input[name="otc"], #idTxtBx_SAOTCC_OTC, input[autocomplete="one-time-code"]'
ERR = '#passwordError, #usernameError, #idTD_SAOTCC_OTC_Error, [role="alert"]'
PASS_SEL = 'input[name="passwd"], input[name="j_password"]'
USER_SEL = 'input[name="loginfmt"], input[name="j_username"], input[name="username"], #username'
# How often one sign-in may do each step. A screen that keeps coming back means something is wrong,
# and resubmitting a password or code risks locking the account, so stop instead.
STEP_LIMITS = {"password": 1, "username": 2, "code": 2}


async def control(page, pattern):
    """A visible button or link whose label matches pattern (same idea as the purdue-sso extension)."""
    rx = re.compile(pattern, re.I)
    for role in ("button", "link"):
        loc = page.get_by_role(role, name=rx)
        try:
            for i in range(await loc.count()):
                if await loc.nth(i).is_visible():
                    return loc.nth(i)
        except Exception:
            pass
    return None


async def empty_visible(page, sel):
    """The first visible field matching sel, if it is still empty (Microsoft keeps hidden fields in the page)."""
    loc = page.locator(sel)
    for i in range(await loc.count()):
        field = loc.nth(i)
        try:
            if await field.is_visible() and await field.is_editable() and not await field.input_value():
                return field
        except Exception:
            pass
    return None


def check_limit(st, step):
    counts = st.setdefault("counts", {})
    if counts.get(step, 0) >= STEP_LIMITS.get(step, 3):
        raise SignInRejected(f"the {step} screen came back after submitting it; not submitting again")
    counts[step] = counts.get(step, 0) + 1


async def sign_in_step(page, st):
    """One pass over the known Google / Microsoft / Purdue sign-in screens; returns what it did, or ''."""
    host = urlparse(page.url).hostname or ""
    if st.get("google_only") and host != "accounts.google.com":
        return ""  # the purdue-sso extension handles Purdue and Microsoft pages
    if not (host in ("accounts.google.com", "login.microsoftonline.com", "purdue.edu") or host.endswith(".purdue.edu")):
        return ""
    # A submitted screen stays visible while the next loads; never resubmit (repeat bad logins lock accounts).
    if time.time() - st["last_act"] < 8:
        return ""
    if await vis(page, ERR):  # rejected password/code: stop instead of retrying
        raise CredentialsRejected("sign-in rejected: " + (await page.locator(ERR).first.inner_text()).strip())

    def user(ms):  # Purdue's IdP wants the bare username; Microsoft wants the email
        u = re.sub(r"@purdue\.edu$", "", need("PURDUE_USER"), flags=re.I)
        return u + "@purdue.edu" if ms else u

    async def nxt():
        await page.locator('#idSIButton9, input[type="submit"], button[type="submit"]').first.click()

    did = ""
    user_box, pass_box = await empty_visible(page, USER_SEL), await empty_visible(page, PASS_SEL)
    if await vis(page, OTC):
        did = "code"
        check_limit(st, did)
        if int(time.time() // 30) == st["code_window"]:  # each code works once; wait for the next window
            await page.wait_for_timeout((30 - time.time() % 30 + 1) * 1000)
        st["code_window"] = int(time.time() // 30)
        await page.locator(OTC).first.fill(totp(need("TOTP_SECRET")))
        await page.locator("#idSubmit_SAOTCC_Continue, #idSIButton9").first.click()
    elif use_code := (page.locator('[data-value="PhoneAppOTP"]').first if await vis(page, '[data-value="PhoneAppOTP"]')
                      else await control(page, r"^use a verification code$")):
        did = "use-code"  # skip the phone approval prompt; codes are what we can answer
        check_limit(st, did)
        await use_code.click()
    elif not pass_box and (use_pw := await control(
            page, r"^(use (your|a|my) password( instead)?|sign in with (your|a) password)$")):
        did = "use-password"  # Microsoft tried passwordless phone sign-in first
        check_limit(st, did)
        await use_pw.click()
    elif not pass_box and (other := await control(
            page, r"^(I can.t use my .+ right now|sign in another way|use a different verification option|other ways to sign in)$")):
        did = "other-method"
        check_limit(st, did)
        await other.click()
    elif re.search(r"stay signed in\?", await page.locator("body").inner_text(), re.I) \
            and (yes := await control(page, r"^yes$")):
        did = "stay-signed-in"
        box = page.get_by_label(re.compile(r"don.t show (this )?again", re.I))
        try:
            if await box.count() and not await box.first.is_checked():
                await box.first.check()
        except Exception:
            pass
        await yes.click()
    elif "/speedbump/samlconfirmaccount" in page.url:
        did = "google-confirm"
        await page.get_by_role("button", name="Continue").click()
    elif await vis(page, 'button[name="chooser[select]"], [data-identifier]'):
        did = "choose-account"  # Google's "Choose an account" list (shown once the Google session fully expires)
        email = user(True).lower()
        mine = page.locator('button[name="chooser[select]"]').filter(has=page.locator(f'[data-email="{email}"]'))
        if not await mine.count():
            mine = page.locator(f'[data-identifier="{email}"], button[name="chooser[select]"]')
        await mine.first.click()
    elif await vis(page, "#identifierId"):
        did = "google-email"
        await page.locator("#identifierId").fill(user(True))
        await page.locator("#identifierNext").click()
    elif await vis(page, "#signInAnotherWay"):
        did = "other-method"  # default is a phone push with number match, which we can't answer
        await page.locator("#signInAnotherWay").click()
    elif await vis(page, '[data-value="PhoneAppOTP"]'):
        did = "pick-code-method"
        await page.locator('[data-value="PhoneAppOTP"]').first.click()
    elif await vis(page, "#KmsiCheckboxField"):
        did = "stay-signed-in"
        await page.locator("#KmsiCheckboxField").check()
        await nxt()
    elif pass_box and not (user_box and await user_box.get_attribute("name") == "loginfmt"):
        did = "password"  # Purdue's IdP shows username and password together; Microsoft shows them one at a time
        check_limit(st, did)
        await pass_box.fill(need("PURDUE_PASS"))
        if await vis(page, 'input[name="j_username"]'):
            await page.locator('input[name="j_username"]').fill(user(False))
        await nxt()
    elif user_box:
        did = "username"
        check_limit(st, did)
        await user_box.fill(user(host.endswith("microsoftonline.com")))
        await nxt()
    if did:
        st["last_act"] = time.time()
    return did


async def auto_sign_in_step(page, st):
    """With credentials, click through one sign-in screen; otherwise just pick the Google account."""
    st["google_only"] = bool(state.get("ext_mode"))
    if not CREDENTIALS or (state.get("creds_rejected") and not st["google_only"]) or st["actions"] > 10:
        await pick_google_account(page)
        return False
    try:
        did = await sign_in_step(page, st)
    except SignInRejected as exc:
        state["creds_rejected"] = True  # stays off until restart, so a wrong password is never retried
        state["creds_wrong"] = state.get("creds_wrong") or isinstance(exc, CredentialsRejected)
        print(f"automatic sign-in stopped ({exc}); fix your credentials and restart the bridge", flush=True)
        return False
    except Exception:
        return False  # the page changed under us; try again on the next tick
    if did:
        st["actions"] += 1
        print(f"sign-in: {did}", flush=True)
    return bool(did)


async def wait_ready(page, seconds):
    end = time.time() + seconds
    st = {"last_act": 0, "code_window": -1, "actions": 0}
    while time.time() < end:
        if await signed_in(page):
            return True
        if await auto_sign_in_step(page, st):
            end = max(end, time.time() + 30)  # keep going while sign-in makes progress
        await page.wait_for_timeout(500)
    return False


async def configure_extension():
    """Give the purdue-sso extension the same login (its Settings page saves on its own). Returns True if Ready."""
    ctx = state["ctx"]
    worker = ctx.service_workers[0] if ctx.service_workers else await ctx.wait_for_event("serviceworker", timeout=15000)
    page = await ctx.new_page()
    try:
        await page.goto(f"chrome-extension://{urlparse(worker.url).hostname}/options.html")
        status = page.locator("#status-title")

        async def wait_status(done, seconds):  # its page forbids eval, so poll instead of wait_for_function
            for _ in range(seconds * 2):
                text = (await status.inner_text()).strip()
                if done(text):
                    return text
                await page.wait_for_timeout(500)
            raise RuntimeError(f"extension settings stuck at {text!r}")

        current = await wait_status(lambda t: t and t != "Loading…", 10)
        if current == "Disabled":
            print("the purdue-sso extension is turned off in its settings; not using it", flush=True)
            return False
        if current != "Ready":
            user = re.sub(r"@purdue\.edu$", "", need("PURDUE_USER"), flags=re.I)
            for sel, value in (("#username", user), ("#password", need("PURDUE_PASS")), ("#totp_uri", need("TOTP_SECRET"))):
                await page.locator(sel).fill(value)
                await page.locator(sel).blur()  # fields save when you leave them
            await wait_status(lambda t: t == "Ready", 15)
            print("purdue-sso extension set up with your login", flush=True)
        return True
    finally:
        await page.close()


async def extension_sign_in():
    """Backup when the built-in sign-in fails: relaunch with the purdue-sso extension and let it sign in."""
    if not EXTENSION:
        print("tip: run setup-autologin.ps1 -NoSettings to build the purdue-sso extension as a sign-in backup", flush=True)
        return False
    print("built-in sign-in didn't finish; trying the purdue-sso extension", flush=True)
    state["ext_mode"] = True  # from now on the extension handles Purdue/Microsoft pages
    await open_browser(headless=HEADLESS)
    try:
        if not await configure_extension():
            return False
    except Exception as exc:
        print(f"couldn't set up the purdue-sso extension: {exc}", flush=True)
        return False
    await state["page"].goto(HOME, wait_until="domcontentloaded")
    if await wait_ready(state["page"], max(AUTO_SIGNIN_WAIT, 120)):
        print("signed in with the purdue-sso extension", flush=True)
        return True
    return False


async def sign_in():
    """Make sure the app is signed in; if not, show a browser window until the user logs in."""
    async with state["login_lock"]:
        await state["page"].goto(HOME, wait_until="domcontentloaded")
        if await wait_ready(state["page"], AUTO_SIGNIN_WAIT):
            return
        if CREDENTIALS:
            try:
                await state["page"].screenshot(path=str(HERE / "stuck.png"))
                print(f"automatic sign-in didn't finish; screenshot in {HERE / 'stuck.png'}", flush=True)
            except Exception:
                pass
            # A wrong password would just fail again in the extension (and count against the account).
            if not state.get("ext_mode") and not state.get("creds_wrong") and await extension_sign_in():
                return
        # Only Linux needs DISPLAY/WAYLAND_DISPLAY for a window; Windows and macOS can always open one.
        if HEADLESS and sys.platform.startswith("linux") \
                and not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
            print("sign-in needed, but there is no display here to open a login window", flush=True)
            raise RuntimeError("The Google session expired and this machine has no display for signing in. "
                               "Sign in on a machine with a display, copy its profile/ folder here, "
                               "then restart the bridge.")
        print("sign-in needed: opening a browser window - log in there", flush=True)
        if HEADLESS:
            await open_browser(headless=False)
            await state["page"].goto(HOME, wait_until="domcontentloaded")
        page = state["page"]
        await page.bring_to_front()
        try:
            end = time.time() + LOGIN_TIMEOUT
            while time.time() < end:
                if page.is_closed():
                    raise RuntimeError("the sign-in window was closed before you finished logging in")
                if await signed_in(page):
                    break
                await pick_google_account(page)
                await page.wait_for_timeout(1000)
            else:
                raise RuntimeError(f"timed out after {LOGIN_TIMEOUT}s waiting for you to sign in")
            print("signed in", flush=True)
        finally:
            if HEADLESS:  # close the visible window and go back to headless, signed in or not
                await open_browser(headless=True)
                await state["page"].goto(HOME, wait_until="domcontentloaded")
        if not await wait_ready(state["page"], 30):
            raise RuntimeError("signed in, but the app didn't load afterwards; try again")


# ---------- request translation ----------

TOOL_RULES = """You can use the tools listed below; they run on the user's computer. To use a tool, write a fenced code block with the language tag `tool`, containing one JSON object with the tool name and its input. Example:
```tool
{"tool": "TOOL_NAME", "input": {...}}
```
Notes:
- One JSON object per block, valid JSON, and "input" must match the tool's input schema.
- BATCH independent calls: when you need several things that don't depend on each other (reading several
  files, several searches, a glob plus the reads you already know you need), put ALL their tool blocks in
  ONE reply (they run in order). Put any short explanation before the blocks.
- A shell command (or a sub-agent) must be the LAST block of a reply: you need its output before going on.
  Never write a chain like write-run-write-run in one reply; write and run one thing, then see what happened.
- After your last block, stop. Results come back in the next message; never write them yourself.
- If no tool is needed, just answer normally with no tool block.
{handoff}
Available tools (JSON schema):
"""
NO_HANDOFF = ("- These tools are the only way to touch the user's files, shell or machine. Do not hand off to other "
              "agents or use built-in code execution (such as file_and_coding_agent); it runs remotely and cannot "
              "see the user's files. To run code, use the user's shell tool.")
# With uploads, the built-in file agent is the only thing that can open them, so allow it for those files.
UPLOAD_HANDOFF = ("- These tools are the only way to touch the user's files, shell or machine. The one exception is "
                  "the files uploaded with this message: open those with your built-in file access. Do not use "
                  "built-in code execution for anything else; to run code, use the user's shell tool.")


MIME_EXT = {"image/png": "png", "image/jpeg": "jpg", "image/gif": "gif", "image/webp": "webp",
            "application/pdf": "pdf", "text/plain": "txt"}


def fence(body):
    """Wrap text in a code fence longer than any backtick run inside it."""
    longest = max((len(r) for r in re.findall(r"`{3,}", body or "")), default=2)
    f = "`" * (longest + 1)
    return f"{f}\n{body}\n{f}"


def render(messages, tools):
    """Turn an OpenAI chat request (tool calls/results, images, files) into (prompt, attachments).

    attachments is a list of (filename, base64_bytes) to upload; the prompt mentions each by name.
    """
    attachments = []

    def attach(data_uri, name=None):
        m = re.match(r"data:([^;,]+)?(?:;[^,]*)?;base64,(.*)", data_uri or "", re.S)
        if not m:
            return f"[Attachment not sent: only inline base64 data is supported ({(data_uri or '')[:60]})]"
        mime = m.group(1) or "application/octet-stream"
        name = name or f"attachment{len(attachments) + 1}.{MIME_EXT.get(mime, 'bin')}"
        attachments.append((name, m.group(2)))
        return f"[Attached file: {name}]"

    def text(c):
        if not isinstance(c, list):
            return c or ""
        out = []
        for p in c:
            t = p.get("type")
            if t == "text":
                out.append(p.get("text", ""))
            elif t == "image_url":
                out.append(attach((p.get("image_url") or {}).get("url")))
            elif t == "file":
                f = p.get("file") or {}
                out.append(attach(f.get("file_data"), f.get("filename")))
        return "\n".join(out)

    if len(messages) == 1 and not tools:
        return text(messages[0]["content"]), attachments
    turns = []
    call_names = {}
    for m in messages:
        if m["role"] == "tool":
            out = text(m.get("content"))
            name = call_names.get(m.get("tool_call_id"), "tool")
            turns.append(f"<tool_output>\nOutput of the {name} call:\n{fence(out)}\n</tool_output>")
            continue
        body = text(m.get("content"))
        for tc in m.get("tool_calls") or []:
            f = tc["function"]
            call_names[tc.get("id")] = f["name"]
            try:
                args = json.loads(f.get("arguments") or "{}")
            except json.JSONDecodeError:
                args = f.get("arguments")
            body += "\n```tool\n" + json.dumps({"tool": f["name"], "input": args}) + "\n```"
        turns.append(f"<{m['role']}>\n{body.strip()}\n</{m['role']}>")
    head = ("The conversation so far is below. Reply as the assistant to the last message. "
            "Output only your reply, without role tags.")
    if attachments:
        head += ("\n\nFiles are uploaded to you directly with this message: "
                 + ", ".join(n for n, _ in attachments)
                 + ". Wherever the conversation says [Attached file: NAME], read that file with your own built-in "
                   "file access (not the user's tools).")
    tail = ""
    if tools:
        specs = [t["function"] for t in tools if t.get("type") == "function"]
        head += "\n\n" + TOOL_RULES.replace("{handoff}", UPLOAD_HANDOFF if attachments else NO_HANDOFF) + json.dumps(specs)
        tail = "\n\n(Use ```tool blocks for any actions, then stop and wait for the results.)"
    return head + "\n\n" + "\n\n".join(turns) + tail, attachments


CALL_RE = re.compile(r"<tool_call>\s*(?:```(?:json)?\s*)?(\{.*?\})\s*(?:```\s*)?</tool_call>", re.S)
# A raw newline cannot occur inside a JSON string, so the first "\n```" after the opening fence ends the block.
# A ```tool opener, wherever it sits (models sometimes glue it onto the end of a sentence).
TOOL_OPEN_RE = re.compile(r"`{3,}[ \t]*tool\b")
TOOL_CLOSE_RE = re.compile(r"\s*`{3,}")
_json = json.JSONDecoder()


BLOCKED = "blocked by your organization's content policy"


def split_calls(answer):
    """Pull tool blocks (```tool fences, or legacy <tool_call> tags) out of the reply as OpenAI tool_calls.

    Each ```tool opener is followed by exactly one JSON object, decoded with a real JSON parser,
    so backticks inside strings (e.g. Markdown file contents) can't end a block early, and a
    missing or misplaced closing fence doesn't lose the call.
    Returns (text, calls, problem); problem describes a malformed/truncated call, else ''.
    """
    found, problem = [], ""  # (start, obj)
    for m in TOOL_OPEN_RE.finditer(answer):
        if any(start <= m.start() < end for start, end, _ in found):
            continue  # an opener inside an earlier call's JSON string
        i = m.end()
        while i < len(answer) and answer[i] in " \t\r\n":
            i += 1
        try:
            obj, end = _json.raw_decode(answer, i)
        except json.JSONDecodeError as e:
            problem = f"invalid JSON in a tool block ({e.msg} at char {e.pos - i}): {answer[i:i + 200]}"
            found.append((m.start(), m.end(), None))
            continue
        close = TOOL_CLOSE_RE.match(answer, end)
        found.append((m.start(), close.end() if close else end, obj))
    for m in CALL_RE.finditer(answer):
        if not any(start <= m.start() < end for start, end, _ in found):
            try:
                found.append((m.start(), m.end(), json.loads(m.group(1))))
            except json.JSONDecodeError as e:
                problem = f"invalid JSON in a tool block ({e.msg} at char {e.pos}): {m.group(1)[:200]}"
                found.append((m.start(), m.end(), None))
    if answer.count("<tool_call>") > len(CALL_RE.findall(answer)):
        problem = "a <tool_call> block was not closed or is not a single JSON object"
    found.sort(key=lambda f: f[0])
    calls = []
    for _, _, obj in found:
        if obj is None:
            continue
        name = obj.get("tool", obj.get("name")) if isinstance(obj, dict) else None
        if not name:
            problem = 'a tool block is missing "tool"'
            continue
        args = obj.get("input", obj.get("arguments", obj.get("parameters", {})))
        calls.append({"id": f"call_{uuid.uuid4().hex[:24]}", "type": "function",
                      "function": {"name": name, "arguments": args if isinstance(args, str) else json.dumps(args)}})
    if not found:
        return answer, [], problem
    # Keep only text before the first call; drop anything the model invented after it.
    return answer[:found[0][0]].strip(), calls, problem


def complete_chunks(raw):
    """The whole JSON objects at the start of a streamed array ('[{...},{...},{..' -> the first two)."""
    out, i = [], 0
    while True:
        while i < len(raw) and raw[i] in " \t\r\n,[":
            i += 1
        if i >= len(raw) or raw[i] == "]":
            return out
        try:
            obj, i = _json.raw_decode(raw, i)
        except json.JSONDecodeError:
            return out
        out.append(obj)


# Calls whose output the model needs before it can sensibly go on: end the reply after one of these.
RUNNER_TOOLS = {"bash", "powershell", "shell", "run_shell_command", "execute_command", "run_command",
                "agent", "task"}
MAX_CALLS = int(os.environ.get("BRIDGE_MAX_CALLS", "6"))


def stop_point(answer):
    """Where to cut a reply still being written: after its first shell/agent call or its MAX_CALLS-th call.

    The model writes no results itself, so anything it writes after a command it hasn't seen the output
    of is guesswork (a reply once chained five write-then-run pairs: 65k characters, ~5 minutes).
    Returns None while no cut is due yet.
    """
    count, skip_to = 0, 0
    for m in TOOL_OPEN_RE.finditer(answer):
        if m.start() < skip_to:
            continue  # an opener inside an earlier call's JSON string
        i = m.end()
        while i < len(answer) and answer[i] in " \t\r\n":
            i += 1
        try:
            obj, end = _json.raw_decode(answer, i)
        except json.JSONDecodeError:
            return None  # still arriving (or malformed: let the normal checks handle it)
        close = TOOL_CLOSE_RE.match(answer, end)
        skip_to = close.end() if close else end
        count += 1
        name = str(obj.get("tool", obj.get("name", ""))).lower() if isinstance(obj, dict) else ""
        if name in RUNNER_TOOLS or count >= MAX_CALLS:
            return skip_to
    return None


def extract(raw):
    """Collect answer text from the streamed response, skipping 'thought' parts.

    Gemini Enterprise's root agent sometimes hands the turn to a built-in sub-agent
    (transfer_to_agent, e.g. file_and_coding_agent). Its "I'll hand this off..." chatter
    is dropped; the sub-agent's answer is kept. If the sub-agent wrote no text, its code
    output stands in, and failing that the pre-handoff text is kept.
    """
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        data = complete_chunks(raw)  # a reply still arriving, or stopped early
    chunks = data if isinstance(data, list) else [data]
    out, before, code_out, reasons, handoffs = [], [], [], [], set()

    def walk(x):
        if isinstance(x, dict):
            c = x.get("content")
            if isinstance(c, dict):
                if isinstance(c.get("text"), str) and not c.get("thought"):
                    out.append(c["text"])
                r = c.get("codeExecutionResult")
                if isinstance(r, dict) and isinstance(r.get("output"), str):
                    code_out.append(r["output"])
            fc = x.get("functionCall")
            # The final summary chunk repeats earlier calls, so count each handoff once.
            if isinstance(fc, dict) and fc.get("functionName") == "transfer_to_agent" \
                    and fc.get("functionId") not in handoffs:
                handoffs.add(fc.get("functionId"))
                print(f"upstream handed off to {(fc.get('args') or {}).get('agent_name', '?')}", flush=True)
                before.extend(out)
                out.clear()
                code_out.clear()
            if isinstance(x.get("modelArmorViolation"), str):
                reasons.append(x["modelArmorViolation"])
            for k, v in x.items():
                if k != "content":
                    walk(v)
        elif isinstance(x, list):
            for v in x:
                walk(v)

    for chunk in chunks:
        walk(chunk)
    parts = out or ([o.strip() for o in code_out[-1:]] if code_out else before)
    # Drop the web app's display-only "[[section:Title]]" markers.
    text = re.sub(r"\[\[section:[^\]\n]*\]\]\n?", "", "".join(parts))
    if reasons:  # say which filter fired, so a blocked stop isn't a mystery
        text += "\n(Filter reason: " + "; ".join(dict.fromkeys(reasons)) + ")"
    return text


async def recover_browser(browser_gone):
    if browser_gone:
        await open_browser(headless=HEADLESS)
    await sign_in()


transport = BrowserTransport(state, CALL_JS, recover_browser)


async def api(url, body=None, b64=None, content_type="application/json", headers=None, stop_when=None):
    return await transport.request({"url": url, "body": body, "bodyB64": b64,
                                    "contentType": content_type,
                                    "extraHeaders": headers or {}, "authuser": AUTHUSER}, stop_when=stop_when)


async def discover_models():
    """Ask Gemini Enterprise which models this org's web app offers ({id: display name})."""
    body = {"configId": CONFIG_ID, "additionalParams": {"token": "-", "origin": "ORIGIN_UNSPECIFIED"},
            "widgetConfigId": CONFIG_ID, "modelInfoView": "END_USER_WEB"}
    try:
        r = await api(f"{API}/v1alpha/locations/us/lookupWidgetConfig?key={WEB_KEY}", json.dumps(body))
    except BridgeError as e:  # the model list is optional; never block startup on it
        r = {"status": e.upstream_status or e.kind, "text": ""}

    def find(x):
        if isinstance(x, dict):
            if isinstance(x.get("resolvedModels"), list):
                return x["resolvedModels"]
            x = list(x.values())
        if isinstance(x, list):
            for v in x:
                hit = find(v)
                if hit:
                    return hit
        return None

    try:
        found = find(json.loads(r["text"])) if r["status"] == 200 else None
    except json.JSONDecodeError:
        found = None
    state["models"] = {m["modelId"]: m.get("displayName", "") for m in found or [] if m.get("modelId")}
    print("models:", ", ".join(state["models"]) or f"(lookup failed: HTTP {r['status']}; using defaults)", flush=True)


def widget(method, request_key, request):
    return (f"{API}/v1alpha/locations/us/{method}?key={WEB_KEY}",
            json.dumps({"configId": CONFIG_ID, "additionalParams": {"token": "-", "origin": "ORIGIN_UNSPECIFIED"},
                        request_key: request}))


async def upload_files(attachments):
    """Create a session and upload each (name, base64) into it. Returns (session_name, file_ids)."""
    r = await api(*widget("widgetCreateSession", "createSessionRequest", {"session": {"name": "-", "displayName": ""}}))
    if r["status"] != 200:
        raise BridgeError("Google did not create a session for the upload.", upstream_status=r["status"])
    session = json.loads(r["text"])["session"]["name"]
    url = f"{API}/upload/v1alpha/{PROJECT}/{session}:uploadFile?key={WEB_KEY}"
    ids = []
    for name, b64 in attachments:
        size = len(base64.b64decode(b64))
        start = await api(url, "", content_type="application/x-www-form-urlencoded;charset=UTF-8", headers={
            "x-goog-upload-protocol": "resumable", "x-goog-upload-command": "start",
            "x-goog-upload-file-name": name, "x-goog-upload-header-content-length": str(size)})
        if not start.get("uploadUrl"):
            raise BridgeError(f"Google did not accept the upload of {name}.", upstream_status=start["status"])
        done = await api(start["uploadUrl"], b64=b64, content_type="application/x-www-form-urlencoded;charset=utf-8",
                         headers={"x-goog-upload-command": "upload, finalize", "x-goog-upload-offset": "0",
                                  "x-goog-upload-file-name": name})
        if done["status"] != 200:
            raise BridgeError(f"Google did not finish the upload of {name}.", upstream_status=done["status"])
        ids.append(json.loads(done["text"])["fileId"])
        print(f"uploaded {name} ({size} bytes)", flush=True)
    return session, ids


class TextStream:
    """Passes reply text to a streaming client as Google writes it, holding back anything that may not last.

    Only text before the first tool block goes out (the blocks become tool calls instead), never the
    content-filter notice, and nothing once a retry or a handoff could change what was already sent.
    """
    HOLD = 12  # characters kept back at the end, in case they start a ```tool fence
    NOTICE = "This response was blocked"

    def __init__(self, sink):
        self.sink, self.sent, self.live = sink, "", sink is not None

    def partial(self, answer):
        if not self.live:
            return
        answer = answer.lstrip()
        head = answer[:len(self.NOTICE)]
        if BLOCKED in answer or self.NOTICE.startswith(head) or head.startswith(self.NOTICE):
            return  # maybe the filter notice: wait and see
        m = TOOL_OPEN_RE.search(answer)
        safe = answer[:m.start()] if m else answer[:max(0, len(answer) - self.HOLD)]
        tick = safe.rfind("`", max(0, len(safe) - self.HOLD))
        if tick >= 0 and not m:
            safe = safe[:tick]
        if not safe.startswith(self.sent):
            self.live = False  # a handoff replaced the text; the final reply fixes it up
            return
        if len(safe) > len(self.sent):
            self.sink(safe[len(self.sent):])
            self.sent = safe

    def retrying(self):
        if self.sent:
            self.live = False  # the next attempt's text would repeat or contradict what went out


async def ask(prompt, model, attachments=(), effort=None, tools=False, on_text=None):
    """tools: the reply may hold tool calls, so stream it and end it at stop_point.
    on_text(answer_so_far): called as the reply streams in."""
    session, file_ids = (await upload_files(attachments)) if attachments else (f"{ENGINE}/sessions/-", [])
    body = {
        "configId": CONFIG_ID,
        "additionalParams": {"token": "-", "origin": "ORIGIN_UNSPECIFIED"},
        "streamAssistRequest": {
            "session": session,
            "query": {"parts": [{"text": prompt}]},
            "filter": "",
            "fileIds": file_ids,
            "answerGenerationMode": "NORMAL",
            "agentsSpec": {},
            "toolsSpec": {"toolRegistry": "default_tool_registry"},
            "languageCode": "en-US",
            "userMetadata": {"timeZone": TIME_ZONE},
            "assistSkippingMode": "REQUEST_ASSIST",
            "assistGenerationConfig": {"modelId": model},
        },
    }
    if effort:  # MINIMAL / LOW / MEDIUM / HIGH (what the web app sends for its effort picker)
        body["streamAssistRequest"]["generationSpec"] = {"thinkingConfig": {"thinkingLevel": effort}}
    t0 = time.time()

    def enough(raw):
        try:
            answer = extract(raw)
            if on_text:
                on_text(answer)
            return tools and stop_point(answer) is not None
        except Exception:
            return False

    r = await api(ENDPOINT, json.dumps(body), stop_when=enough if tools or on_text else None)
    (HERE / "last_response.txt").write_text(f"HTTP {r['status']}\n{r['text']}", encoding="utf-8")
    try:
        answer = extract(r["text"])
    except (ValueError, TypeError, KeyError) as exc:
        raise BridgeError("Google returned an unreadable response; see last_response.txt.", "invalid_upstream_response") from exc
    if r.get("stopped"):
        cut = stop_point(answer)
        if cut is not None:
            answer = answer[:cut]
        print(f"reply ended early after its tool calls ({time.time() - t0:.0f}s)", flush=True)
    outcome = "blocked" if BLOCKED in answer else "empty" if not answer else "ok"
    usage = await asyncio.to_thread(measure_usage, prompt, answer, thought_text(r["text"]),
                                    model, r["text"], len(attachments))
    log_usage(model=model, effort=effort, usage=usage,
              attachments=len(attachments), secs=time.time() - t0, outcome=outcome)
    if not answer:
        raise BridgeError("Google returned no answer text; see last_response.txt.", "empty_upstream_response")
    return answer, usage


# ---------- usage accounting (prefer metadata, then local tokenization; see USAGE.md) ----------

USAGE_LOG = HERE / "usage.jsonl"


def thought_text(raw):
    """The model's 'thought' parts (skipped by extract), for counting thinking tokens."""
    out = []

    def walk(x):
        if isinstance(x, dict):
            c = x.get("content")
            if isinstance(c, dict) and c.get("thought") and isinstance(c.get("text"), str):
                out.append(c["text"])
            for v in x.values():
                walk(v)
        elif isinstance(x, list):
            for v in x:
                walk(v)
    try:
        walk(json.loads(raw))
    except (json.JSONDecodeError, TypeError):
        pass
    return "".join(out)


def log_usage(*, model, effort, usage, attachments, secs, outcome):
    """One line per upstream call (retries and blocks included) in usage.jsonl; no prompt text."""
    rec = {"ts": round(time.time(), 1), "model": model, "effort": effort or "",
           "in": usage["prompt_tokens"], "out": usage["bridge_usage"]["visible_output_tokens"],
           "thinking": usage["bridge_usage"]["reasoning_tokens"] or 0,
           "attachments": attachments, "secs": round(secs, 1), "outcome": outcome,
           "measurement": usage["bridge_usage"]}
    try:
        with USAGE_LOG.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec) + "\n")
    except OSError as e:
        print(f"couldn't write usage log: {e}", flush=True)


async def start_session():
    """Sign in and look up models in the background, so the server answers right away."""
    try:
        await sign_in()
        await discover_models()
        state["startup_error"] = None
        print("ready", flush=True)
    except Exception as exc:  # requests retry sign-in themselves (see ensure_ready)
        state["startup_error"] = exc
        print(f"startup sign-in failed: {exc}", flush=True)
    finally:
        state["ready"].set()


async def ensure_ready():
    """Wait for startup; if its sign-in failed, try again (opens the login window)."""
    await state["ready"].wait()
    if state.get("startup_error"):
        try:
            await sign_in()
        except Exception as exc:
            raise BridgeError(f"Sign-in did not complete: {exc}", "authentication_error", 401) from exc
        state["startup_error"] = None


@asynccontextmanager
async def lifespan(app):
    async with async_playwright() as p:
        state["pw"] = p
        state["ready"] = asyncio.Event()
        await open_browser(headless=HEADLESS)
        startup = asyncio.create_task(start_session())
        print(f"Bridge on http://{HOST}:{PORT}/v1 (signing in...)", flush=True)
        yield
        startup.cancel()
        await state["ctx"].close()


app = FastAPI(lifespan=lifespan)


def configured_models():
    """{id: display name} from opencode.json, the list to offer when Google's lookup fails."""
    try:
        cfg = json.loads((HERE / "opencode.json").read_text(encoding="utf-8"))
        return {k: (v or {}).get("name", "") for k, v in cfg["provider"]["hydrogen"]["models"].items()}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return {"gemini-4-hydrogen": "Gemini 4 Hydrogen", "gemini-4-neon": "Gemini 4 Neon",
                "gemini-4-carbon": "Gemini 4 Carbon", "gemini-4-argon": "Gemini 4 Argon"}


@app.get("/health")
async def health():
    ready = state.get("ready")
    return {"ready": bool(ready and ready.is_set() and not state.get("startup_error")),
            "signing_in": bool(ready and not ready.is_set())}


@app.get("/v1/usage")
async def usage_summary(days: int = 7):
    """Estimated usage by day and model from usage.jsonl (see usage_report.py)."""
    import usage_report as ur
    return {"note": "mixed usage sources; inspect each log entry's measurement; unknown costs excluded",
            "days_back": days, **ur.summarize(days, USAGE_LOG)}


@app.get("/v1/models")
async def models():
    found = state.get("models") or configured_models()
    ids = dict.fromkeys([DEFAULT_MODEL, *found])
    return {"object": "list", "data": [{"id": i, "object": "model", "owned_by": "gemini-enterprise",
                                        **({"name": found[i]} if found.get(i) else {})} for i in ids]}


def trim_history(messages, level):
    """Fallback when the org content filter blocks a request: resend less history.

    level 0: everything; 1: system + the current turn (last user message onward);
    2: system + only the last user message. Earlier context is replaced by a short note.
    """
    if level == 0:
        return messages
    system = [m for m in messages if m["role"] in ("system", "developer")]
    users = [i for i, m in enumerate(messages) if m["role"] == "user"]
    last = users[-1] if users else 0
    tail = messages[last:] if level == 1 else messages[last:last + 1]
    note = {"role": "user", "content": "(Earlier parts of this conversation were removed because the "
                                       "organization's content filter blocked them. Continue from here.)"}
    return system + [note] + tail


@app.post("/v1/chat/completions")
async def chat(req: Request):
    try:
        payload = await req.json()
    except (ValueError, UnicodeDecodeError):
        return JSONResponse({"error": {"message": "Invalid JSON body", "type": "invalid_request_error"}}, status_code=400)
    return await chat_response(req, payload, complete)


@app.post("/v1/messages")
async def anthropic_messages(req: Request):
    """Anthropic Messages API, for Claude Code (see claude-ge.cmd)."""
    import anthropic_api
    try:
        payload = await req.json()
    except (ValueError, UnicodeDecodeError):
        return JSONResponse({"type": "error", "error": {"type": "invalid_request_error", "message": "Invalid JSON body"}},
                            status_code=400)
    return await anthropic_api.messages_response(req, payload, complete)


@app.post("/v1/messages/count_tokens")
async def anthropic_count_tokens(req: Request):
    import anthropic_api
    try:
        return anthropic_api.count_tokens(await req.json())
    except (ValueError, UnicodeDecodeError, TypeError):
        return JSONResponse({"type": "error", "error": {"type": "invalid_request_error", "message": "Invalid JSON body"}},
                            status_code=400)


async def complete(payload):
    if state.get("ready") is not None:  # unset only when tests call complete() directly
        await ensure_ready()
    model = payload.get("model") or DEFAULT_MODEL
    if not model.startswith(("gemini-", "claude-")):  # tools often send placeholder names like "gpt-4"
        model = DEFAULT_MODEL
    effort = (payload.get("reasoning_effort") or "").lower()
    m = re.match(r"(.+)-(minimal|low|medium|high|xhigh|max)$", model)
    if m:  # also accept effort as a model-name suffix, e.g. gemini-4-hydrogen-high
        model, effort = m.group(1), effort or m.group(2)
    effort = {"xhigh": "high", "max": "high"}.get(effort, effort)
    if model.startswith("gemini-") and effort == "minimal":
        effort = "low"  # Gemini rejects MINIMAL with HTTP 500; LOW is its lowest level
    effort = effort.upper() if effort in ("minimal", "low", "medium", "high") else None
    if effort:
        print(f"{model} effort={effort}", flush=True)
    tools = payload.get("tools") or []
    # Never send back earlier replies that were just the content-filter notice.
    messages = [m for m in payload["messages"]
                if not (m.get("role") == "assistant" and BLOCKED in str(m.get("content") or ""))]
    # Blocked by the org content filter -> retry with less history (a blocked item in the
    # history would otherwise poison every later request). Malformed tool call -> ask again.
    level, note, reasks = 0, "", 0
    attempts = []
    stream = TextStream(TEXT_SINK.get())
    for attempt in range(7):
        if attempt:
            stream.retrying()
        prompt, attachments = render(trim_history(messages, level), tools)
        answer, usage = await ask(prompt + note, model, attachments, effort, tools=bool(tools),
                                  on_text=stream.partial if stream.live else None)
        attempts.append(usage)
        text, calls, problem = split_calls(answer) if tools else (answer, [], "")
        if BLOCKED in answer:
            (HERE / "blocked_prompt.txt").write_text(prompt, encoding="utf-8")  # for diagnosing the filter
            # The filter judged the model's reply, not the prompt: replies vary, so just ask again
            # with the full history (up to twice) before giving up context.
            if "response violated" in answer and reasks < 2:
                reasks += 1
                print(f"reply blocked by content filter; asking again ({reasks}/2)", flush=True)
                continue
            # Level 2 drops this turn's tool results; only do that when there are none, or the
            # model forgets what it just found and loops on the same tool calls.
            if level == 2 or (level == 1 and messages[-1]["role"] != "user"):
                break
            level, note = level + 1, ""
            print(f"blocked by content filter{answer[answer.find('(Filter reason'):][:150] if '(Filter reason' in answer else ''}; "
                  f"retrying with less history (level {level})", flush=True)
            continue
        if not problem or attempt == 6:
            break
        print(f"retrying ({problem[:120]})", flush=True)
        note = (f"\n\n(Note: {problem}. Send your full reply again, with every ```tool block holding one "
                "valid JSON object on one line; arrays must use [ ].)")
    if BLOCKED in text and not calls:
        raise BridgeError("Your organization's content filter blocked this request or reply. Rephrase and try again.",
                          "content_filter_error", 403)
    finish = "tool_calls" if calls else "stop"
    # Clients such as OpenCode compact the conversation based on usage, so zeros would let it grow unbounded.
    return model, text, calls, finish, with_attempts(attempts)


if __name__ == "__main__":
    uvicorn.run(app, host=HOST, port=PORT)
