import { test } from "node:test";
import assert from "node:assert/strict";
import { ToolCallParser, renderPrompt } from "../src/protocol.mjs";

// Feeds `text` in random-sized chunks and collapses the events.
function run(text, seed = 1) {
  const p = new ToolCallParser();
  const events = [];
  let i = 0;
  let s = seed;
  while (i < text.length && !p.done) {
    s = (s * 1103515245 + 12345) % 2 ** 31;
    const n = 1 + (s % 7);
    events.push(...p.push(text.slice(i, i + n)));
    i += n;
  }
  events.push(...p.end());
  const out = { text: "", calls: [] };
  for (const e of events) {
    if (e.type === "text") out.text += e.text;
    else out.calls.push({ name: e.name, arguments: JSON.parse(e.arguments) });
  }
  return out;
}

const seeds = [1, 2, 3, 42, 99, 1234];

test("plain text passes through unchanged, including lookalike tags", () => {
  const t = "Hello <tool use> world <tool_c and done.";
  for (const seed of seeds) assert.deepEqual(run(t, seed), { text: t, calls: [] });
});

test("text then parallel tool calls; trailing chatter is cut", () => {
  const t =
    'Reading files.\n<tool_call>\n{"name":"read","arguments":{"path":"a.ts"}}\n</tool_call>\n' +
    '<tool_call>{"name":"bash","arguments":{"command":"ls -la"}}</tool_call>\n' +
    "<tool_result>fake</tool_result> hallucinated";
  for (const seed of seeds) {
    assert.deepEqual(run(t, seed), {
      text: "Reading files.\n",
      calls: [
        { name: "read", arguments: { path: "a.ts" } },
        { name: "bash", arguments: { command: "ls -la" } },
      ],
    });
  }
});

test("code-fenced call body and string arguments are accepted", () => {
  const t = '<tool_call>\n```json\n{"name":"x","arguments":"{\\"a\\":1}"}\n```\n</tool_call>';
  assert.deepEqual(run(t), { text: "", calls: [{ name: "x", arguments: { a: 1 } }] });
});

test("unterminated call at end of stream is still parsed", () => {
  const t = 'ok <tool_call>{"name":"glob","arguments":{"pattern":"*.md"}}';
  assert.deepEqual(run(t), { text: "ok ", calls: [{ name: "glob", arguments: { pattern: "*.md" } }] });
});

test("malformed call is surfaced as text, not dropped", () => {
  const t = "<tool_call>not json</tool_call> tail";
  assert.deepEqual(run(t), { text: "<tool_call>not json</tool_call> tail", calls: [] });
});

test("renderPrompt round-trips history with tool calls and results", () => {
  const prompt = renderPrompt({
    messages: [
      { role: "system", content: "SYS RULES" },
      { role: "user", content: [{ type: "text", text: "list files" }] },
      {
        role: "assistant",
        content: null,
        tool_calls: [{ id: "c1", type: "function", function: { name: "bash", arguments: '{"command":"ls"}' } }],
      },
      { role: "tool", tool_call_id: "c1", content: "a.txt" },
    ],
    tools: [{ type: "function", function: { name: "bash", description: "run", parameters: { type: "object" } } }],
  });
  assert.match(prompt, /SYS RULES/);
  assert.match(prompt, /"name":"bash","description":"run"/);
  assert.match(prompt, /<tool_call>\n\{"name":"bash","arguments":\{"command":"ls"\}\}\n<\/tool_call>/);
  assert.match(prompt, /<tool_result name="bash" id="c1">\na\.txt\n<\/tool_result>/);
});
