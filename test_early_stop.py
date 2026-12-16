"""Replies with tool calls are read as they stream and ended once a command needs its output."""
import asyncio
import json
import unittest

import bridge
from transport import BrowserTransport


def call(name, **inp):
    return "```tool\n" + json.dumps({"tool": name, "input": inp}) + "\n```\n"


class StopPointTests(unittest.TestCase):
    def test_no_cut_before_a_command_is_complete(self):
        self.assertIsNone(bridge.stop_point("Reading.\n" + call("Read", file_path="a")))
        self.assertIsNone(bridge.stop_point(call("Write", file_path="a.py", content="x") + '```tool\n{"tool": "Bash", "inp'))

    def test_cut_right_after_the_first_shell_call(self):
        head = "Writing and running it.\n" + call("Write", file_path="a.py", content="print(1)") + call("Bash", command="python a.py")
        answer = head + call("Write", file_path="b.py", content="x") + call("Bash", command="python b.py")
        cut = bridge.stop_point(answer)
        self.assertEqual(answer[:cut].strip(), head.strip())
        text, calls, problem = bridge.split_calls(answer[:cut])
        self.assertEqual([c["function"]["name"] for c in calls], ["Write", "Bash"])
        self.assertEqual(problem, "")

    def test_cut_after_max_calls(self):
        answer = "".join(call("Read", file_path=f"f{i}") for i in range(bridge.MAX_CALLS + 3))
        _, calls, _ = bridge.split_calls(answer[:bridge.stop_point(answer)])
        self.assertEqual(len(calls), bridge.MAX_CALLS)

    def test_fence_text_inside_a_string_is_not_a_call(self):
        answer = call("Write", file_path="README.md", content="```tool\n{\"tool\": \"Bash\"}\n```") + "more"
        self.assertIsNone(bridge.stop_point(answer))

    def test_partial_stream_is_readable(self):
        chunk = {"streamAssistResponse": {"answer": {"replies": [{"groundedContent": {"content": {"text": "hi "}}}]}}}
        raw = "[" + json.dumps(chunk, indent=2) + ",\n" + json.dumps(chunk) + ",\n{\"streamAss"
        self.assertEqual(bridge.extract(raw), "hi hi ")


class FakePage:
    """Streams `text` into the shared buffer a piece at a time, like CALL_JS does."""
    def __init__(self, pieces):
        self.pieces, self.buf, self.stopped = pieces, None, False

    def is_closed(self):
        return False

    async def evaluate(self, script, arg):
        if script is bridge.CALL_JS or "fetch(url" in script:
            self.buf = ""
            for p in self.pieces:
                if self.stopped:
                    return {"status": 200, "text": self.buf, "stopped": True}
                self.buf += p
                await asyncio.sleep(0.05)
            return {"status": 200, "text": self.buf}
        if "stopped = true" in script:
            self.stopped = True
            return None
        if "__bridgeBufs" in script:
            return None if self.buf is None else self.buf[arg[1]:]
        return None


class TransportStopTests(unittest.IsolatedAsyncioTestCase):
    async def test_stop_when_ends_the_fetch_early(self):
        import transport
        transport.POLL_SECS = 0.01
        page = FakePage([f"part{i} " for i in range(100)])
        t = BrowserTransport({"page": page}, bridge.CALL_JS, None)
        r = await t.request({}, stop_when=lambda text: "part3 " in text)
        self.assertTrue(r.get("stopped"))
        self.assertIn("part3 ", r["text"])
        self.assertNotIn("part90", r["text"])

    async def test_without_stop_when_the_whole_reply_arrives(self):
        page = FakePage(["a", "b", "c"])
        t = BrowserTransport({"page": page}, bridge.CALL_JS, None)
        r = await t.request({})
        self.assertEqual(r["text"], "abc")
        self.assertFalse(r.get("stopped"))


if __name__ == "__main__":
    unittest.main()
