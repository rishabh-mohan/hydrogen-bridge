import json
import unittest
from unittest.mock import patch

import anthropic_api as api


class AnthropicApiTests(unittest.TestCase):
    def test_claude_names_map_to_gemini(self):
        with patch.object(api, "MAIN_MODEL", "gemini-4-neon"), patch.object(api, "FAST_MODEL", "gemini-3.8-flash"):
            self.assertEqual(api.map_model("claude-opus-5-5[1m]"), "gemini-4-neon")
            self.assertEqual(api.map_model("claude-haiku-5-5"), "gemini-3.8-flash")
            self.assertEqual(api.map_model("gemini-4-carbon"), "gemini-4-carbon")

    def test_tool_round_trip_becomes_openai_messages(self):
        payload = {"model": "gemini-4-neon", "system": [{"type": "text", "text": "be brief"}],
                   "tools": [{"name": "Read", "description": "read", "input_schema": {"type": "object"}}],
                   "messages": [
                       {"role": "user", "content": "read a.txt"},
                       {"role": "assistant", "content": [{"type": "text", "text": "ok"},
                                                         {"type": "tool_use", "id": "t1", "name": "Read",
                                                          "input": {"path": "a.txt"}}]},
                       {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1",
                                                     "content": [{"type": "text", "text": "hi"}]}]}]}
        out = api.to_openai(payload)
        self.assertEqual([m["role"] for m in out["messages"]], ["system", "user", "assistant", "tool"])
        self.assertEqual(out["messages"][2]["tool_calls"][0]["function"]["arguments"], json.dumps({"path": "a.txt"}))
        self.assertEqual(out["messages"][3]["tool_call_id"], "t1")
        self.assertEqual(out["tools"][0]["function"]["name"], "Read")

    def test_effort_in_model_name_wins(self):
        body = {"messages": [{"role": "user", "content": "hi"}], "output_config": {"effort": "high"}}
        self.assertNotIn("reasoning_effort", api.to_openai({**body, "model": "gemini-4-neon-medium"}))
        self.assertEqual(api.to_openai({**body, "model": "gemini-4-neon"})["reasoning_effort"], "high")

    def test_reply_blocks(self):
        calls = [{"id": "c1", "type": "function", "function": {"name": "Bash", "arguments": '{"command": "ls"}'}}]
        self.assertEqual(api.blocks_of("", calls), [{"type": "tool_use", "id": "c1", "name": "Bash",
                                                     "input": {"command": "ls"}}])
        self.assertEqual(api.blocks_of("", []), [{"type": "text", "text": ""}])

    def test_messages_endpoint_streams_anthropic_events(self):
        try:
            from fastapi.testclient import TestClient
        except (ImportError, RuntimeError) as exc:
            self.skipTest(f"no HTTP test client: {exc}")
        import bridge
        usage = {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7}
        calls = [{"id": "c1", "type": "function", "function": {"name": "Bash", "arguments": '{"command": "ls"}'}}]

        async def fake(payload):
            return payload["model"], "running", calls, "tool_calls", usage
        client = TestClient(bridge.app)
        body = {"model": "claude-opus-5-5", "max_tokens": 100, "messages": [{"role": "user", "content": "ls"}]}
        with patch.object(bridge, "complete", fake):
            plain = client.post("/v1/messages", json=body).json()
            self.assertEqual(plain["stop_reason"], "tool_use")
            self.assertEqual(plain["content"][1]["input"], {"command": "ls"})
            stream = client.post("/v1/messages", json={**body, "stream": True}).text
        kinds = [l[7:] for l in stream.splitlines() if l.startswith("event: ")]
        self.assertEqual(kinds[0], "message_start")
        self.assertEqual(kinds[-2:], ["message_delta", "message_stop"])
        self.assertIn("input_json_delta", stream)
        self.assertGreater(client.post("/v1/messages/count_tokens", json=body).json()["input_tokens"], 0)


if __name__ == "__main__":
    unittest.main()
