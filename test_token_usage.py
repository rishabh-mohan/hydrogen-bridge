import asyncio
import json
import unittest
from unittest.mock import patch

import token_usage as usage


class TokenUsageTests(unittest.TestCase):
    def test_protocol_tokens_and_reply_text_are_not_usage(self):
        raw = json.dumps({"assistToken": "abc", "uToken": "xyz",
                          "text": '{"usage":{"prompt_tokens":100,"completion_tokens":200}}'})
        self.assertIsNone(usage.upstream_usage(raw))

    def test_stream_snapshots_are_not_summed(self):
        frames = [{"usageMetadata": {"promptTokenCount": 10, "candidatesTokenCount": n,
                                      "thoughtsTokenCount": 8, "totalTokenCount": 10 + n + 8}}
                  for n in (2, 5)]
        result = usage.measure_usage("", "", "", "gemini-test", json.dumps(frames))
        self.assertEqual((result["prompt_tokens"], result["completion_tokens"], result["total_tokens"]), (10, 13, 23))
        self.assertEqual(result["completion_tokens_details"]["reasoning_tokens"], 8)
        self.assertEqual(result["bridge_usage"]["source"], "upstream")

    def test_openai_reasoning_is_not_double_counted(self):
        raw = json.dumps({"usage": {"prompt_tokens": 10, "completion_tokens": 15,
                                    "completion_tokens_details": {"reasoning_tokens": 9}}})
        result = usage.measure_usage("", "", "", "model", raw)
        self.assertEqual(result["completion_tokens"], 15)
        self.assertEqual(result["bridge_usage"]["visible_output_tokens"], 6)

    def test_fallback_counts_thinking_and_marks_missing_attachment_cost(self):
        with patch.object(usage, "tokenizer_for", return_value=(None, None)):
            result = usage.measure_usage("12345678", "1234", "12345678", "model", attachments=2)
        self.assertEqual((result["prompt_tokens"], result["completion_tokens"], result["total_tokens"]), (2, 3, 5))
        self.assertEqual(result["bridge_usage"]["uncounted_attachments"], 2)
        self.assertFalse(result["bridge_usage"]["reasoning_complete"])

    def test_retry_totals_do_not_inflate_final_context(self):
        with patch.object(usage, "tokenizer_for", return_value=(None, None)):
            first = usage.measure_usage("x" * 40, "a" * 8, "", "model")
            final = usage.measure_usage("x" * 12, "a" * 4, "", "model")
        result = usage.with_attempts([first, final])
        self.assertEqual(result["prompt_tokens"], 3)
        self.assertEqual(result["bridge_usage"]["all_attempts"]["prompt_tokens"], 13)
        self.assertEqual(result["bridge_usage"]["attempt_count"], 2)
        self.assertNotIn("attempt_count", final["bridge_usage"])

    def test_metadata_rejects_invalid_counts(self):
        for n in (-1, True, 1.5):
            self.assertIsNone(usage.upstream_usage(json.dumps({"usage": {"prompt_tokens": n, "completion_tokens": 3}})))

    def test_usage_reaches_both_http_response_formats(self):
        import bridge
        try:
            from fastapi.testclient import TestClient
        except (ImportError, RuntimeError) as exc:  # needs httpx (or httpx2 on newer Starlette)
            self.skipTest(f"no HTTP test client: {exc}")
        with patch.object(usage, "tokenizer_for", return_value=(None, None)):
            measured = usage.with_attempts([usage.measure_usage("hello", "answer", "thought", "model")])
        client = TestClient(bridge.app)
        with patch.object(bridge, "complete", return_value=("model", "answer", [], "stop", measured)):
            payload = {"messages": [{"role": "user", "content": "hello"}]}
            self.assertEqual(client.post("/v1/chat/completions", json=payload).json()["usage"], measured)
            response = client.post("/v1/chat/completions", json={**payload, "stream": True})
            chunks = [json.loads(line[6:]) for line in response.text.splitlines()
                      if line.startswith("data: ") and line != "data: [DONE]"]
            self.assertEqual(chunks[-1]["usage"], measured)

    def test_complete_preserves_attempt_accounting(self):
        import bridge
        calls = []

        async def fake_ask(prompt, model, attachments, effort, **kw):
            calls.append(prompt)
            answer = bridge.BLOCKED if len(calls) == 1 else "Done"
            with patch.object(usage, "tokenizer_for", return_value=(None, None)):
                return answer, usage.measure_usage(prompt, answer, "", model)

        with patch.object(bridge, "ask", side_effect=fake_ask), patch.object(bridge.Path, "write_text"):
            result = asyncio.run(bridge.complete({"messages": [{"role": "user", "content": "hello"}]}))
        self.assertEqual(result[1], "Done")
        self.assertEqual(result[4]["bridge_usage"]["attempt_count"], 2)
        self.assertGreater(result[4]["bridge_usage"]["all_attempts"]["total_tokens"], result[4]["total_tokens"])


if __name__ == "__main__":
    unittest.main()
