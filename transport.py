"""Serialize browser calls and abort their fetches when Python stops waiting."""
import asyncio
import json
import os
import uuid
from contextlib import asynccontextmanager

import anyio


UPSTREAM_TIMEOUT = float(os.environ.get("UPSTREAM_TIMEOUT", "600"))
# How many upstream calls may run at once (Claude Code and OpenCode often send several). 1 = one at a time.
PARALLEL = int(os.environ.get("BRIDGE_PARALLEL", "3"))


CALL_JS = """
async ({url, body, bodyB64, contentType, extraHeaders, authuser, serverToken, requestId, timeoutMs, stream}) => {
  const controller = new AbortController();
  const requests = globalThis.__bridgeFetches ??= new Map();
  const bufs = globalThis.__bridgeBufs ??= new Map();
  requests.set(requestId, controller);
  let timedOut = false, status = 0;
  const got = {text: ''};  // the reply so far
  if (stream) bufs.set(requestId, got);
  const timer = setTimeout(() => { timedOut = true; controller.abort(); }, timeoutMs);
  try {
    const m = document.cookie.match(/(?:^|; )SAPISID=([^;]+)/);
    if (!m) return {status: 401, text: 'signed out'};
    const ts = Math.floor(Date.now() / 1000);
    const buf = await crypto.subtle.digest('SHA-1',
        new TextEncoder().encode(`${ts} ${m[1]} ${location.origin}`));
    const h = ts + '_' + [...new Uint8Array(buf)].map(b => b.toString(16).padStart(2, '0')).join('');
    const headers = {
      'Content-Type': contentType,
      'Authorization': `SAPISIDHASH ${h} SAPISID1PHASH ${h} SAPISID3PHASH ${h}`,
      'X-Goog-AuthUser': authuser,
      'X-Goog-Api-Client': 'gemini-enterprise-classic/1.0.0',
      ...extraHeaders,
    };
    if (serverToken) headers['X-Server-Token'] = serverToken;
    const payload = bodyB64 != null ? Uint8Array.from(atob(bodyB64), c => c.charCodeAt(0)) : body;
    controller.signal.throwIfAborted();
    const r = await fetch(url, {method: 'POST', headers, body: payload,
                              credentials: 'include', signal: controller.signal});
    status = r.status;
    if (stream && r.body) {  // keep the text so far readable (see PEEK_JS) while it arrives
      const reader = r.body.getReader(), dec = new TextDecoder();
      for (;;) {
        const {done, value} = await reader.read();
        if (done) break;
        got.text += dec.decode(value, {stream: true});
      }
    } else {
      got.text = await r.text();
    }
    return {status, text: got.text,
            uploadUrl: r.headers.get('x-goog-upload-url'), retryAfter: r.headers.get('retry-after')};
  } catch (e) {
    if (controller.stopped) return {status, text: got.text, stopped: true};  // the bridge had enough
    return {status: 0, text: '', failure: timedOut ? 'timeout' :
            controller.signal.aborted ? 'cancelled' : 'network'};
  } finally {
    clearTimeout(timer);
    requests.delete(requestId);
    bufs.delete(requestId);
  }
}
"""


class BridgeError(RuntimeError):
    def __init__(self, message, kind="upstream_error", status=502, *, retryable=False,
                 upstream_status=None, retry_after=None):
        super().__init__(message)
        self.kind, self.status = kind, status
        self.retryable, self.upstream_status = retryable, upstream_status
        self.retry_after = retry_after

    def payload(self):
        error = {"message": str(self), "type": self.kind, "retryable": self.retryable}
        if self.upstream_status is not None:
            error["upstream_status"] = self.upstream_status
        return {"error": error}


def http_error(response):
    status = response["status"]
    if status == 401:
        kind, code, message, retryable = "authentication_error", 401, "The Google session is not signed in.", False
    elif status == 403:
        kind, code, message, retryable = "permission_denied", 403, "Google denied access to this request.", False
    elif status == 429:
        kind, code, message, retryable = "rate_limit_error", 429, "Google rate-limited this request. Try again later.", True
    elif status in (408, 504):
        kind, code, message, retryable = "upstream_timeout", 504, "Google timed out processing this request.", True
    else:
        kind, code, message, retryable = "upstream_error", 502, f"Google returned HTTP {status}.", status >= 500
    return BridgeError(message, kind, code, retryable=retryable, upstream_status=status,
                       retry_after=response.get("retryAfter") if status == 429 else None)


def needs_login(response):
    if response["status"] == 401:
        return True
    if response["status"] != 403:
        return False
    # Permission-denied 403s should never open a sign-in window.
    try:
        return json.loads(response["text"]).get("error", {}).get("status") == "UNAUTHENTICATED"
    except (ValueError, TypeError, AttributeError):
        return False


ABORT_JS = """id => { globalThis.__bridgeFetches?.get(id)?.abort(); }"""
# Stop reading a reply early (the caller has what it needs); the fetch returns the text so far.
STOP_JS = """id => { const c = globalThis.__bridgeFetches?.get(id); if (c) { c.stopped = true; c.abort(); } }"""
# The part of a streaming reply that arrived after `from` characters.
PEEK_JS = """([id, from]) => globalThis.__bridgeBufs?.get(id)?.text.slice(from) ?? null"""
POLL_SECS = 0.4


class Lane:
    """Up to `limit` fetches at once; recovery (navigation, relaunch) waits for them and runs alone.

    `async with lane:` takes it exclusively.
    """
    def __init__(self, limit):
        self.limit = max(1, limit)
        self._slots = asyncio.Semaphore(self.limit)
        self._gate = asyncio.Lock()  # held while recovery waits or runs, so new fetches queue behind it
        self._held = 0
        self._cm = []

    def locked(self):
        return self._held > 0

    @asynccontextmanager
    async def shared(self):
        async with self._gate:
            await self._slots.acquire()
        self._held += 1
        try:
            yield
        finally:
            self._held -= 1
            self._slots.release()

    @asynccontextmanager
    async def exclusive(self):
        async with self._gate:
            got = 0
            try:
                for _ in range(self.limit):
                    await self._slots.acquire()
                    got += 1
                self._held += 1
                try:
                    yield
                finally:
                    self._held -= 1
            finally:
                for _ in range(got):
                    self._slots.release()

    async def __aenter__(self):
        cm = self.exclusive()
        await cm.__aenter__()
        self._cm.append(cm)

    async def __aexit__(self, *exc):
        return await self._cm.pop().__aexit__(*exc)


class BrowserTransport:
    def __init__(self, state, call_js, recover, parallel=None):
        self.state, self.call_js, self.recover = state, call_js, recover
        # Fetches share the page; recovery navigates it, so it never interrupts a call in flight.
        self.lock = Lane(PARALLEL if parallel is None else parallel)
        self.generation = 0  # bumped by each successful recovery

    async def _recover_once(self, browser_gone, seen):
        """Recover alone; skip it if another request already recovered since this one started."""
        async with self.lock.exclusive():
            if self.generation == seen:
                await self._recover(browser_gone)
                self.generation += 1

    async def _recover(self, browser_gone):
        try:
            await self.recover(browser_gone)
        except BridgeError:
            raise
        except Exception as exc:
            print(f"browser recovery failed: {type(exc).__name__}", flush=True)
            raise BridgeError("Browser recovery failed; check the bridge log." if browser_gone
                              else "Sign-in could not complete; check the bridge log.",
                              "browser_unavailable" if browser_gone else "authentication_error",
                              503 if browser_gone else 401, retryable=browser_gone) from exc

    async def _abort(self, page, request_id):
        # Starlette may cancel inside an AnyIO cancel scope. Shield cleanup so the
        # browser fetch is stopped before the shared lane is released.
        with anyio.move_on_after(3, shield=True):
            try:
                await page.evaluate(ABORT_JS, request_id)
            except Exception as exc:
                print(f"fetch cleanup failed: {type(exc).__name__}", flush=True)

    async def _watch(self, page, request_id, stop_when):
        """While a streaming fetch runs, show stop_when the text so far; stop the fetch once it says so."""
        text = ""
        while True:
            await asyncio.sleep(POLL_SECS)
            try:
                more = await page.evaluate(PEEK_JS, [request_id, len(text)])
            except Exception:
                return
            if more is None:
                continue  # not started yet, or already finished
            if more:
                text += more
                if stop_when(text):
                    await page.evaluate(STOP_JS, request_id)
                    return

    async def request(self, args, stop_when=None):
        """stop_when(text_so_far) -> bool: stream the reply and end it early once this returns True."""
        page = self.state.get("page")
        if page is None or page.is_closed():
            await self._recover_once(True, self.generation)
        for attempt in range(2):
            failure = None
            async with self.lock.shared():
                seen, page = self.generation, self.state["page"]
                request_id = uuid.uuid4().hex
                watcher = asyncio.create_task(self._watch(page, request_id, stop_when)) if stop_when else None
                try:
                    response = await asyncio.wait_for(page.evaluate(self.call_js, {
                        **args, "serverToken": self.state.get("server_token"),
                        "requestId": request_id, "timeoutMs": int(UPSTREAM_TIMEOUT * 1000),
                        "stream": bool(stop_when),
                    }), timeout=UPSTREAM_TIMEOUT + 5)
                except asyncio.CancelledError:
                    await self._abort(page, request_id)
                    raise
                except TimeoutError as exc:
                    await self._abort(page, request_id)
                    raise BridgeError("The upstream request exceeded its time limit.",
                                      "upstream_timeout", 504, retryable=True) from exc
                except Exception as exc:
                    await self._abort(page, request_id)
                    failure = exc
                finally:
                    if watcher:
                        watcher.cancel()
            if failure is not None:
                gone = page.is_closed() or "closed" in str(failure).lower()
                if gone:
                    await self._recover_once(True, seen)
                # Once sent, a failed POST has unknown outcome. Do not replay it.
                raise BridgeError("The browser became unavailable." if gone else "The browser request failed.",
                                  "browser_unavailable" if gone else "browser_error",
                                  503 if gone else 502, retryable=True) from failure
            if response.get("failure"):
                if response["failure"] == "cancelled":
                    raise BridgeError("The browser request was cancelled.", "request_cancelled", 499)
                kind = "upstream_timeout" if response["failure"] == "timeout" else "network_error"
                raise BridgeError("The upstream request timed out." if kind == "upstream_timeout"
                                  else "The browser could not reach Google.",
                                  kind, 504 if kind == "upstream_timeout" else 502, retryable=True)
            if needs_login(response):
                if attempt == 0:
                    await self._recover_once(False, seen)
                    continue
                raise BridgeError("Google still requires sign-in after session recovery.",
                                  "authentication_error", 401, upstream_status=response["status"])
            if response["status"] >= 400:
                raise http_error(response)
            return response
