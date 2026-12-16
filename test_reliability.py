import asyncio
import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from starlette.requests import ClientDisconnect

import request_runtime as runtime
import transport as browser


OK = {"status": 200, "text": "OK"}
RESULT = ("gemini-test", "OK", [], "stop", {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2})



def reply(text):
    """What bridge.ask returns: (answer, usage)."""
    from token_usage import measure_usage
    return text, measure_usage("", text, "", "test")

class TransportTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.page = SimpleNamespace(is_closed=lambda: False, evaluate=AsyncMock(return_value=OK))
        self.state = {"page": self.page, "server_token": None}
        self.recover = AsyncMock()
        self.transport = browser.BrowserTransport(self.state, browser.CALL_JS, self.recover)

    async def test_authentication_retried_once(self):
        self.page.evaluate.side_effect = [{"status": 401, "text": ""}, OK]
        self.assertEqual(await self.transport.request({}), OK)
        self.recover.assert_awaited_once_with(False)

    async def test_persistent_auth_failure_stops(self):
        self.page.evaluate.return_value = {"status": 401, "text": ""}
        with self.assertRaises(browser.BridgeError) as error:
            await self.transport.request({})
        self.assertEqual(error.exception.kind, "authentication_error")
        self.assertEqual(self.page.evaluate.await_count, 2)
        self.recover.assert_awaited_once()

    async def test_failed_sign_in_has_authentication_error(self):
        self.page.evaluate.return_value = {"status": 401, "text": ""}
        self.recover.side_effect = RuntimeError("login window closed")
        with self.assertRaises(browser.BridgeError) as error:
            await self.transport.request({})
        self.assertEqual(error.exception.kind, "authentication_error")
        self.assertEqual(self.page.evaluate.await_count, 1)

    async def test_permission_denial_does_not_open_login(self):
        self.page.evaluate.return_value = {"status": 403, "text": '{"error":{"status":"PERMISSION_DENIED"}}'}
        with self.assertRaises(browser.BridgeError) as error:
            await self.transport.request({})
        self.assertEqual(error.exception.status, 403)
        self.recover.assert_not_awaited()

    async def test_403_with_explicit_auth_status_recovers(self):
        self.page.evaluate.side_effect = [{"status": 403, "text": '{"error":{"status":"UNAUTHENTICATED"}}'}, OK]
        self.assertEqual(await self.transport.request({}), OK)
        self.recover.assert_awaited_once_with(False)

    async def test_network_failure_does_not_replay_or_login(self):
        self.page.evaluate.return_value = {"status": 0, "failure": "network"}
        with self.assertRaises(browser.BridgeError) as error:
            await self.transport.request({})
        self.assertEqual(error.exception.kind, "network_error")
        self.assertEqual(self.page.evaluate.await_count, 1)
        self.recover.assert_not_awaited()

    async def test_rate_limit_keeps_retry_after(self):
        self.page.evaluate.return_value = {"status": 429, "retryAfter": "12"}
        with self.assertRaises(browser.BridgeError) as error:
            await self.transport.request({})
        response = runtime.error_response(error.exception)
        self.assertEqual(response.status_code, 429)
        self.assertEqual(response.headers["retry-after"], "12")
        self.recover.assert_not_awaited()

    async def test_cancel_aborts_browser_fetch_and_frees_lane(self):
        started, aborted = asyncio.Event(), asyncio.Event()
        async def evaluate(script, arg):
            if script == browser.ABORT_JS:
                aborted.set()
                return
            started.set()
            await asyncio.Event().wait()
        self.page.evaluate.side_effect = evaluate
        job = asyncio.create_task(self.transport.request({}))
        await started.wait()
        job.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await job
        self.assertTrue(aborted.is_set())
        self.assertFalse(self.transport.lock.locked())

    async def test_waiting_request_cancelled_without_sending(self):
        async with self.transport.lock:
            job = asyncio.create_task(self.transport.request({}))
            await asyncio.sleep(0)
            job.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await job
        self.page.evaluate.assert_not_awaited()

    async def test_chat_deadline_includes_queue_time(self):
        async with self.transport.lock:
            with patch.object(runtime, "REQUEST_TIMEOUT", 0.01):
                with self.assertRaises(browser.BridgeError) as error:
                    await runtime.run_completion(lambda _: self.transport.request({}), {})
        self.assertEqual(error.exception.kind, "request_timeout")
        self.page.evaluate.assert_not_awaited()

    async def test_recovery_cannot_interrupt_another_fetch(self):
        first_started, release_first = asyncio.Event(), asyncio.Event()
        count = 0
        async def evaluate(script, arg):
            nonlocal count
            count += 1
            if count == 1:
                first_started.set()
                await release_first.wait()
                return OK
            return {"status": 401, "text": ""} if count == 2 else OK
        self.page.evaluate.side_effect = evaluate
        first = asyncio.create_task(self.transport.request({}))
        await first_started.wait()
        second = asyncio.create_task(self.transport.request({}))
        for _ in range(20):
            await asyncio.sleep(0)
        self.recover.assert_not_awaited()  # the second call ran alongside, but recovery waits for the first
        self.assertEqual(count, 2)
        release_first.set()
        self.assertEqual(await asyncio.gather(first, second), [OK, OK])
        self.recover.assert_awaited_once()

    async def test_fetches_run_in_parallel_and_recover_once(self):
        running, peak, release = 0, 0, asyncio.Event()
        async def evaluate(script, arg):
            nonlocal running, peak
            running += 1
            peak = max(peak, running)
            await release.wait()
            running -= 1
            return {"status": 401, "text": ""} if self.recover.await_count == 0 else OK
        self.page.evaluate.side_effect = evaluate
        jobs = [asyncio.create_task(self.transport.request({})) for _ in range(3)]
        for _ in range(20):
            await asyncio.sleep(0)
        self.assertEqual(peak, 3)
        release.set()
        self.assertEqual(await asyncio.gather(*jobs), [OK, OK, OK])
        self.recover.assert_awaited_once_with(False)  # three expired calls, one sign-in

    async def test_closed_page_recovered_before_sending(self):
        self.page.is_closed = lambda: True
        await self.transport.request({})
        self.recover.assert_awaited_once_with(True)

    async def test_failed_evaluation_is_not_replayed(self):
        self.page.evaluate.side_effect = [RuntimeError("Target closed"), None]
        with self.assertRaises(browser.BridgeError) as error:
            await self.transport.request({})
        self.assertEqual(error.exception.kind, "browser_unavailable")
        self.recover.assert_awaited_once_with(True)
        self.assertEqual(self.page.evaluate.await_count, 2)  # request and abort, no replay

    async def test_python_fetch_deadline_aborts(self):
        async def evaluate(script, arg):
            if script != browser.ABORT_JS:
                await asyncio.Event().wait()
        self.page.evaluate.side_effect = evaluate
        # Patch wait_for rather than waiting the production five-second grace.
        original = asyncio.wait_for
        async def short_wait(awaitable, timeout):
            return await original(awaitable, timeout=0.01)
        with patch.object(browser.asyncio, "wait_for", side_effect=short_wait):
            with self.assertRaises(browser.BridgeError) as error:
                await self.transport.request({})
        self.assertEqual(error.exception.kind, "upstream_timeout")
        self.assertEqual(self.page.evaluate.await_count, 2)
        self.assertFalse(self.transport.lock.locked())


class RequestTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.req = SimpleNamespace(is_disconnected=AsyncMock(return_value=False))
        self.payload = {"messages": [{"role": "user", "content": "hello"}]}

    async def test_nonstream_disconnect_cancels_work(self):
        cancelled = asyncio.Event()
        async def complete(payload):
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()
        self.req.is_disconnected.return_value = True
        response = await runtime.chat_response(self.req, self.payload, complete)
        self.assertEqual(response.status_code, 499)
        self.assertTrue(cancelled.is_set())

    async def test_deadline_returns_structured_error(self):
        async def complete(payload):
            await asyncio.Event().wait()
        with patch.object(runtime, "REQUEST_TIMEOUT", 0.01):
            response = await runtime.chat_response(self.req, self.payload, complete)
        self.assertEqual(response.status_code, 504)
        self.assertEqual(json.loads(response.body)["error"]["type"], "request_timeout")

    async def test_unexpected_exception_is_not_exposed(self):
        response = await runtime.chat_response(self.req, self.payload, AsyncMock(side_effect=ValueError("private data")))
        self.assertEqual(response.status_code, 502)
        self.assertNotIn("private data", response.body.decode())

    async def test_keepalive_precedes_completion(self):
        finish = asyncio.Event()
        async def complete(payload):
            await finish.wait()
            return RESULT
        response = await runtime.chat_response(self.req, {**self.payload, "stream": True}, complete)
        iterator = response.body_iterator
        self.assertEqual(await anext(iterator), ": keepalive\n\n")
        finish.set()
        chunks = [chunk async for chunk in iterator]
        self.assertIn('"finish_reason": "stop"', ''.join(chunks))
        self.assertIn('"usage":', ''.join(chunks))

    async def test_stream_close_cancels_work(self):
        cancelled = asyncio.Event()
        async def complete(payload):
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()
        response = await runtime.chat_response(self.req, {**self.payload, "stream": True}, complete)
        await anext(response.body_iterator)
        await asyncio.sleep(0)
        await response.body_iterator.aclose()
        self.assertTrue(cancelled.is_set())

    async def test_stream_error_is_structured_and_terminates(self):
        complete = AsyncMock(side_effect=browser.BridgeError("Rate limited", "rate_limit_error", 429))
        response = await runtime.chat_response(self.req, {**self.payload, "stream": True}, complete)
        chunks = [chunk async for chunk in response.body_iterator]
        self.assertIn('"type": "rate_limit_error"', ''.join(chunks))
        self.assertEqual(chunks[-1], "data: [DONE]\n\n")

    async def test_send_failure_closes_suspended_generator(self):
        cancelled = asyncio.Event()
        async def complete(payload):
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()
        response = await runtime.chat_response(self.req, {**self.payload, "stream": True}, complete)
        async def send(message):
            if message["type"] == "http.response.body":
                await asyncio.sleep(0)  # let the completion start
                raise OSError("client disconnected")
        with self.assertRaises(ClientDisconnect):
            await response({"type": "http", "asgi": {"spec_version": "2.4"}}, AsyncMock(), send)
        self.assertTrue(cancelled.is_set())

    async def test_asgi_disconnect_cancels_work_inside_anyio_scope(self):
        started, cancelled = asyncio.Event(), asyncio.Event()
        async def complete(payload):
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()
        response = await runtime.chat_response(self.req, {**self.payload, "stream": True}, complete)
        async def receive():
            await started.wait()
            return {"type": "http.disconnect"}
        await response({"type": "http", "asgi": {"spec_version": "2.3"}}, receive, AsyncMock())
        self.assertTrue(cancelled.is_set())

    async def test_policy_block_has_distinct_error_type(self):
        import bridge
        with patch.object(bridge, "ask", AsyncMock(return_value=reply(bridge.BLOCKED))), patch.object(bridge.Path, "write_text"):
            response = await runtime.chat_response(self.req, self.payload, bridge.complete)
        self.assertEqual(response.status_code, 403)
        self.assertEqual(json.loads(response.body)["error"]["type"], "content_filter_error")

    async def test_usage_is_reported(self):
        import bridge, token_usage
        with patch.object(bridge, "ask", AsyncMock(return_value=reply("a" * 40))), patch.object(bridge.Path, "write_text"):
            response = await runtime.chat_response(self.req, self.payload, bridge.complete)
        usage = json.loads(response.body)["usage"] if hasattr(response, "body") else response["usage"]
        self.assertEqual(usage["completion_tokens"], 10)
        self.assertEqual(usage["total_tokens"], usage["prompt_tokens"] + 10)
        self.assertEqual(token_usage.est_tokens("한국"), 2)

    def test_totp_matches_rfc_6238(self):
        import bridge
        key = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"  # base32 of the RFC's "12345678901234567890"
        self.assertEqual(bridge.totp(key, 59), "287082")
        self.assertEqual(bridge.totp(key.lower() + "==", 1111111109), "081804")
        self.assertEqual(bridge.totp(f"otpauth://totp/Purdue:me?secret={key}&issuer=Microsoft", 59), "287082")

    async def test_rejected_credentials_are_never_resubmitted(self):
        import bridge
        step = AsyncMock(side_effect=bridge.SignInRejected("sign-in rejected: wrong password"))
        pick = AsyncMock()
        st = {"last_act": 0, "code_window": -1, "actions": 0}
        with patch.object(bridge, "CREDENTIALS", True), patch.dict(bridge.state, {"creds_rejected": False}), \
                patch.object(bridge, "sign_in_step", step), patch.object(bridge, "pick_google_account", pick):
            self.assertFalse(await bridge.auto_sign_in_step(object(), st))
            self.assertFalse(await bridge.auto_sign_in_step(object(), st))
            self.assertTrue(bridge.state["creds_rejected"])
        step.assert_awaited_once()
        pick.assert_awaited_once()  # falls back to the manual flow's account picker

    def test_password_is_never_submitted_twice(self):
        import bridge
        st = {}
        bridge.check_limit(st, "password")
        with self.assertRaises(bridge.SignInRejected):
            bridge.check_limit(st, "password")
        bridge.check_limit(st, "code")
        bridge.check_limit(st, "code")
        with self.assertRaises(bridge.SignInRejected):
            bridge.check_limit(st, "code")

    async def test_extension_backup_runs_after_built_in_sign_in_fails(self):
        import bridge
        page = AsyncMock()
        page.url = "https://login.microsoftonline.com/"
        backup = AsyncMock(return_value=True)
        with patch.object(bridge, "CREDENTIALS", True), patch.dict(bridge.state, {"page": page, "ext_mode": False,
                                                                                 "creds_wrong": False}), \
                patch.object(bridge, "wait_ready", AsyncMock(return_value=False)), \
                patch.object(bridge, "extension_sign_in", backup):
            await bridge.sign_in()
        backup.assert_awaited_once()

    async def test_wrong_password_does_not_try_the_extension(self):
        import bridge
        backup = AsyncMock(return_value=True)
        with patch.object(bridge, "CREDENTIALS", True), patch.dict(bridge.state, {"page": AsyncMock(), "ext_mode": False,
                                                                                 "creds_wrong": True}), \
                patch.object(bridge, "wait_ready", AsyncMock(return_value=False)), \
                patch.object(bridge, "extension_sign_in", backup), patch.object(bridge, "HEADLESS", False), \
                patch.object(bridge, "LOGIN_TIMEOUT", 0):
            with self.assertRaises(RuntimeError):
                await bridge.sign_in()
        backup.assert_not_awaited()

    async def test_extension_mode_leaves_microsoft_pages_alone(self):
        import bridge
        page = AsyncMock()
        page.url = "https://login.microsoftonline.com/common/login"
        self.assertEqual(await bridge.sign_in_step(page, {"google_only": True, "last_act": 0}), "")

    async def test_without_credentials_only_the_account_is_picked(self):
        import bridge
        step, pick = AsyncMock(), AsyncMock()
        with patch.object(bridge, "CREDENTIALS", False), \
                patch.object(bridge, "sign_in_step", step), patch.object(bridge, "pick_google_account", pick):
            await bridge.auto_sign_in_step(object(), {"actions": 0})
        step.assert_not_awaited()
        pick.assert_awaited_once()

    async def test_failed_model_lookup_does_not_block_startup(self):
        import bridge
        error = browser.BridgeError("denied", "permission_denied", 403, upstream_status=403)
        with patch.object(bridge, "api", AsyncMock(side_effect=error)):
            await bridge.discover_models()
        self.assertEqual(bridge.state["models"], {})
        self.assertIn(bridge.DEFAULT_MODEL, [m["id"] for m in (await bridge.models())["data"]])

    async def test_fallback_models_match_opencode_config(self):
        import bridge
        with open(bridge.HERE / "opencode.json", encoding="utf-8") as f:
            configured = list(json.load(f)["provider"]["hydrogen"]["models"])
        self.assertIn("gemini-4-neon", configured)
        with patch.dict(bridge.state, {"models": {}}):
            listed = {m["id"]: m.get("name") for m in (await bridge.models())["data"]}
        self.assertTrue(set(configured) <= set(listed))
        self.assertEqual(listed["gemini-4-neon"], "Gemini 4 Neon")

    async def test_neon_effort_suffix_is_split(self):
        import bridge
        ask = AsyncMock(return_value=reply("ok"))
        with patch.object(bridge, "ask", ask), patch.object(bridge.Path, "write_text"):
            await bridge.complete({**self.payload, "model": "gemini-4-neon-xhigh"})
        self.assertEqual(ask.await_args.args[1], "gemini-4-neon")
        self.assertEqual(ask.await_args.args[3], "HIGH")

    async def test_chat_waits_for_startup_and_retries_failed_sign_in(self):
        import bridge
        ready = asyncio.Event()
        sign_in = AsyncMock()
        with patch.dict(bridge.state, {"ready": ready, "startup_error": RuntimeError("timed out")}), \
                patch.object(bridge, "sign_in", sign_in), \
                patch.object(bridge, "ask", AsyncMock(return_value=reply("ok"))), patch.object(bridge.Path, "write_text"):
            job = asyncio.create_task(bridge.complete(self.payload))
            await asyncio.sleep(0.05)
            self.assertFalse(job.done())  # still waiting for startup
            ready.set()
            self.assertEqual((await job)[1], "ok")
            sign_in.assert_awaited_once()
            self.assertIsNone(bridge.state["startup_error"])
            self.assertEqual(await bridge.health(), {"ready": True, "signing_in": False})

    async def test_failed_retry_sign_in_is_an_auth_error(self):
        import bridge
        ready = asyncio.Event()
        ready.set()
        with patch.dict(bridge.state, {"ready": ready, "startup_error": RuntimeError("x")}), \
                patch.object(bridge, "sign_in", AsyncMock(side_effect=RuntimeError("window closed"))):
            with self.assertRaises(browser.BridgeError) as error:
                await bridge.complete(self.payload)
        self.assertEqual(error.exception.kind, "authentication_error")

    async def test_env_file_does_not_override_real_environment(self):
        import os, tempfile, bridge
        from pathlib import Path
        with tempfile.TemporaryDirectory() as d, patch.dict(os.environ, {"HB_TEST_SET": "real"}):
            f = Path(d) / "bridge.env"
            f.write_text('# comment\nHB_TEST_SET=file\nHB_TEST_NEW="value"\nnot a setting\n', encoding="utf-8")
            bridge.load_env_file(f)
            self.assertEqual(os.environ["HB_TEST_SET"], "real")
            self.assertEqual(os.environ.pop("HB_TEST_NEW"), "value")
            bridge.load_env_file(Path(d) / "missing.env")  # no file: nothing happens

    async def test_invalid_payload_is_rejected(self):
        complete = AsyncMock()
        for payload in (None, {}, {"messages": []}, {"messages": [1]}, {**self.payload, "model": 123},
                        {**self.payload, "tools": {"type": "function"}}):
            response = await runtime.chat_response(self.req, payload, complete)
            self.assertEqual(response.status_code, 400)
        complete.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
