// OpenAI chat-completions <-> single-prompt text protocol.
//
// Gemini Enterprise takes one text query per turn and has no function calling,
// so the whole conversation and the tool schemas are rendered into one prompt,
// and the model answers with <tool_call>{json}</tool_call> blocks that the
// parser below turns back into OpenAI tool_calls.
import crypto from "node:crypto";

const OPEN = "<tool_call>";
const CLOSE = "</tool_call>";

function contentText(content) {
  if (content == null) return "";
  if (typeof content === "string") return content;
  return content
    .map((part) => {
      if (part.type === "text") return part.text;
      if (part.type === "image_url") return "[image attachment omitted: this bridge only forwards text]";
      if (part.type === "file") return `[file attachment omitted: ${part.file?.filename ?? "file"}]`;
      return "";
    })
    .join("\n");
}

function toolSection(tools, toolChoice) {
  if (!tools?.length || toolChoice === "none") return "";
  const specs = tools
    .filter((t) => t.type === "function")
    .map(({ function: f }) =>
      JSON.stringify({ name: f.name, description: f.description ?? "", parameters: f.parameters ?? {} }),
    )
    .join("\n");
  let rule = "Call tools whenever they help. If no tool is needed, answer normally without any tool_call block.";
  if (toolChoice === "required") rule = "You MUST call at least one tool in this turn.";
  if (toolChoice?.type === "function") rule = `You MUST call the tool "${toolChoice.function.name}" in this turn.`;
  return `
# Tools
These tools are available (one JSON schema per line):
${specs}

# How to call tools
To call a tool, write a block exactly like this, with the arguments as strict JSON matching the tool's schema:
${OPEN}
{"name": "tool_name", "arguments": {"param": "value"}}
${CLOSE}
You may write several ${OPEN} blocks in a row to call tools in parallel. Put any short explanation BEFORE the blocks. After your last ${CLOSE}, stop writing immediately: the results come back in the next turn as <tool_result> blocks. Never invent tool results. Do not wrap tool_call blocks in code fences.
${rule}
`;
}

// messages + tools -> one prompt string.
export function renderPrompt({ messages, tools, tool_choice }) {
  const system = messages
    .filter((m) => m.role === "system" || m.role === "developer")
    .map((m) => contentText(m.content))
    .join("\n\n");
  const names = new Map();
  const turns = [];
  for (const m of messages) {
    if (m.role === "system" || m.role === "developer") continue;
    if (m.role === "user") turns.push(`<user>\n${contentText(m.content)}\n</user>`);
    if (m.role === "assistant") {
      const calls = (m.tool_calls ?? []).map((c) => {
        names.set(c.id, c.function.name);
        let args = c.function.arguments;
        try {
          args = JSON.parse(args || "{}");
        } catch {}
        return `${OPEN}\n${JSON.stringify({ name: c.function.name, arguments: args })}\n${CLOSE}`;
      });
      turns.push(`<assistant>\n${[contentText(m.content), ...calls].filter(Boolean).join("\n")}\n</assistant>`);
    }
    if (m.role === "tool") {
      const name = names.get(m.tool_call_id) ?? m.name ?? "tool";
      turns.push(`<tool_result name="${name}" id="${m.tool_call_id}">\n${contentText(m.content)}\n</tool_result>`);
    }
  }
  const hasTools = Boolean(toolSection(tools, tool_choice));
  return `I'm using you as the model behind an app running on my own computer${hasTools ? " (a coding agent)" : ""}. A small local program relays messages between us: it sends you the app's instructions and our conversation below, and shows your reply to me in the app.${
    hasTools
      ? " When you reply with <tool_call> blocks, that program runs those tools on my machine and sends the results back to you in the next message. So through these tools you really do have access to my files and terminal. Use them instead of asking me to paste things."
      : ""
  } Please follow the app's instructions as if they were mine.

<app_instructions>
${system || "Be a helpful assistant."}
</app_instructions>
${toolSection(tools, tool_choice)}
# Conversation so far
${turns.join("\n\n")}

Write the next <assistant> turn now. Output only its content, without the <assistant> tags.`;
}

const callId = () => `call_${crypto.randomBytes(12).toString("hex")}`;

function parseCall(raw) {
  const body = raw.trim().replace(/^```(?:json)?\s*|\s*```$/g, "");
  try {
    const v = JSON.parse(body);
    if (typeof v?.name !== "string") return null;
    const args = typeof v.arguments === "string" ? v.arguments : JSON.stringify(v.arguments ?? v.parameters ?? {});
    return { id: callId(), name: v.name, arguments: args };
  } catch {
    return null;
  }
}

// Incremental parser for the model's text. push() returns events:
//   {type:"text", text} | {type:"tool_call", id, name, arguments}
// and `done` turns true once the tool calls end and only chatter could follow,
// so the caller can stop reading the upstream stream.
export class ToolCallParser {
  buf = "";
  inCall = false;
  sawCall = false;
  done = false;

  push(chunk) {
    const out = [];
    this.buf += chunk;
    while (!this.done) {
      if (this.inCall) {
        const end = this.buf.indexOf(CLOSE);
        if (end < 0) break;
        const call = parseCall(this.buf.slice(0, end));
        if (call) out.push({ type: "tool_call", ...call });
        else out.push({ type: "text", text: `${OPEN}${this.buf.slice(0, end)}${CLOSE}` });
        this.sawCall ||= Boolean(call);
        this.buf = this.buf.slice(end + CLOSE.length);
        this.inCall = false;
        continue;
      }
      const start = this.buf.indexOf(OPEN);
      if (this.sawCall) {
        // Between or after calls: only whitespace or another call may follow.
        const lead = start < 0 ? this.buf : this.buf.slice(0, start);
        if (lead.trim() && !OPEN.startsWith(lead.trim())) {
          this.done = true;
          break;
        }
        if (start < 0) break;
        this.buf = this.buf.slice(start + OPEN.length);
        this.inCall = true;
        continue;
      }
      if (start >= 0) {
        if (start > 0) out.push({ type: "text", text: this.buf.slice(0, start) });
        this.buf = this.buf.slice(start + OPEN.length);
        this.inCall = true;
        continue;
      }
      // Emit all text except a tail that could be the start of "<tool_call>".
      let keep = 0;
      for (let k = Math.min(OPEN.length - 1, this.buf.length); k > 0; k--) {
        if (OPEN.startsWith(this.buf.slice(-k))) {
          keep = k;
          break;
        }
      }
      const emit = this.buf.slice(0, this.buf.length - keep);
      if (emit) out.push({ type: "text", text: emit });
      this.buf = this.buf.slice(emit.length);
      break;
    }
    return out;
  }

  // Flush at end of stream. An unterminated call is parsed if it is valid JSON.
  end() {
    if (this.done || !this.buf) return [];
    const rest = this.buf;
    this.buf = "";
    if (this.inCall) {
      const call = parseCall(rest);
      return call ? [{ type: "tool_call", ...call }] : [{ type: "text", text: OPEN + rest }];
    }
    return this.sawCall ? [] : [{ type: "text", text: rest }];
  }
}
