"""Reply text reaches streaming clients as Google writes it, without anything that may not last."""
import json
import unittest
from unittest.mock import patch

import bridge
from request_runtime import TEXT_SINK, remainder


def grow(stream, full, step=7):
    for n in range(1, len(full) + 1, step):
        stream.partial(full[:n])
    stream.partial(full)


class TextStreamTests(unittest.TestCase):
    def setUp(self):
        self.out = []
        self.stream = bridge.TextStream(self.out.append)

    def test_text_before_a_tool_block_streams_and_the_block_does_not(self):
        grow(self.stream, "Let me look at the file first.\n```tool\n{\"tool\": \"Read\", \"input\": {}}\n```")
        self.assertEqual("".join(self.out), "Let me look at the file first.\n")

    def test_plain_answer_streams_all_but_the_held_tail(self):
        full = "The answer is 42 because of reasons stated here."
        grow(self.stream, full)
        sent = "".join(self.out)
        self.assertTrue(full.startswith(sent))
        self.assertEqual(sent + remainder(sent, full), full)

    def test_filter_notice_is_never_streamed(self):
        grow(self.stream, "This response was blocked by your organization's content policy. (Filter reason: x)")
        self.assertEqual(self.out, [])

    def test_retry_after_streaming_stops_the_stream(self):
        grow(self.stream, "First attempt says a lot of things here")
        self.stream.retrying()
        n = len(self.out)
        grow(self.stream, "Second attempt")
        self.assertEqual(len(self.out), n)

    def test_remainder(self):
        self.assertEqual(remainder("Hello ", "Hello world"), "world")
        self.assertEqual(remainder("Hello", "  Hello world"), " world")
        self.assertEqual(remainder("Running it.\n", "Running it."), "")
        self.assertEqual(remainder("old", "new"), "\n\nnew")


class EndpointStreamingTests(unittest.TestCase):
    def setUp(self):
        try:
            from fastapi.testclient import TestClient
        except (ImportError, RuntimeError) as exc:
            self.skipTest(f"no HTTP test client: {exc}")
        self.client = TestClient(bridge.app)
        calls = [{"id": "c1", "type": "function", "function": {"name": "Bash", "arguments": '{"command": "ls"}'}}]

        async def fake(payload):
            sink = TEXT_SINK.get()
            assert sink is not None
            sink("Listing ")
            sink("files.")
            return "gemini-4-neon", "Listing files.", calls, "tool_calls", {"prompt_tokens": 1, "completion_tokens": 1,
                                                                             "total_tokens": 2}
        self.patch = patch.object(bridge, "complete", fake)
        self.patch.start()

    def tearDown(self):
        self.patch.stop()

    def test_anthropic_stream_sends_text_deltas_then_the_tool_call(self):
        body = {"model": "claude-opus-5-5", "max_tokens": 9, "stream": True, "messages": [{"role": "user", "content": "ls"}]}
        events = [json.loads(l[6:]) for l in self.client.post("/v1/messages", json=body).text.splitlines()
                  if l.startswith("data: ")]
        texts = [e["delta"]["text"] for e in events if e["type"] == "content_block_delta" and e["delta"]["type"] == "text_delta"]
        self.assertEqual(texts, ["Listing ", "files."])  # nothing repeated at the end
        starts = [(e["index"], e["content_block"]["type"]) for e in events if e["type"] == "content_block_start"]
        self.assertEqual(starts, [(0, "text"), (1, "tool_use")])
        self.assertEqual([e["index"] for e in events if e["type"] == "content_block_stop"], [0, 1])

    def test_openai_stream_sends_text_deltas_then_the_tool_call(self):
        body = {"model": "gemini-4-neon", "stream": True, "messages": [{"role": "user", "content": "ls"}]}
        chunks = [json.loads(l[6:]) for l in self.client.post("/v1/chat/completions", json=body).text.splitlines()
                  if l.startswith("data: {")]
        content = "".join(c["choices"][0]["delta"].get("content") or "" for c in chunks)
        self.assertEqual(content, "Listing files.")
        self.assertTrue(any("tool_calls" in c["choices"][0]["delta"] for c in chunks))
        self.assertEqual(chunks[-1]["choices"][0]["finish_reason"], "tool_calls")


if __name__ == "__main__":
    unittest.main()
