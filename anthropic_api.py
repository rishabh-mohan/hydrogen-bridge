"""Anthropic Messages API (/v1/messages) on top of the bridge, so Claude Code can drive the Gemini models.

Requests are translated to the OpenAI-style payload that bridge.complete() already handles (tools
become prompt-based tool blocks there), and the result is translated back, streamed as Anthropic SSE.
"""
import asyncio
import json
import os
import re
import uuid

from fastapi.responses import JSONResponse, Response

from request_runtime import ManagedStream, cancel_job, disconnected, follow, remainder, run_completion, start_streamed
from token_usage import est_tokens
from transport import BridgeError

# Claude Code asks for Claude model names (its main model, and a small one for background tasks).
# The org's app has no Claude, so those map to Gemini; gemini-* names pass through unchanged.
MAIN_MODEL = os.environ.get("CLAUDE_CODE_MODEL") or os.environ.get("MODEL", "gemini-4-hydrogen")
FAST_MODEL = os.environ.get("CLAUDE_CODE_FAST_MODEL", "gemini-3.8-flash")

ERROR_TYPES = {400: "invalid_request_error", 401: "authentication_error", 403: "permission_error",
               404: "not_found_error", 413: "request_too_large", 429: "rate_limit_error"}


def map_model(name):
    name = re.sub(r"\[.*?\]$", "", name or "").strip()  # e.g. "claude-opus-5-5[1m]"
    if name.startswith("gemini-"):
        return name
    return FAST_MODEL if "haiku" in name.lower() else MAIN_MODEL


def effort_of(payload):
    effort = (payload.get("output_config") or {}).get("effort")
    if isinstance(effort, str) and effort:
        return effort.lower()
    thinking = payload.get("thinking") or {}
    if thinking.get("type") == "enabled":
        budget = thinking.get("budget_tokens") or 0
        return "high" if budget >= 16000 else "medium" if budget >= 4000 else "low"
    return None


def _parts(blocks):
    """Anthropic content blocks -> OpenAI content parts (text and inline images)."""
    if isinstance(blocks, str):
        return [{"type": "text", "text": blocks}]
    out = []
    for b in blocks or []:
        t = b.get("type")
        if t == "text":
            out.append({"type": "text", "text": b.get("text", "")})
        elif t in ("image", "document"):
            src = b.get("source") or {}
            if src.get("type") == "base64":
                uri = f"data:{src.get('media_type', 'application/octet-stream')};base64,{src.get('data', '')}"
                if t == "image":
                    out.append({"type": "image_url", "image_url": {"url": uri}})
                else:
                    out.append({"type": "file", "file": {"file_data": uri, "filename": b.get("title")}})
            elif src.get("type") == "text":
                out.append({"type": "text", "text": src.get("data", "")})
    return out


def to_openai(payload):
    """Anthropic Messages request -> the OpenAI chat payload bridge.complete() takes."""
    messages = []
    system = payload.get("system")
    if system:
        text = system if isinstance(system, str) else "\n\n".join(
            b.get("text", "") for b in system if b.get("type") == "text")
        messages.append({"role": "system", "content": text})
    for m in payload.get("messages") or []:
        content = m.get("content")
        if m.get("role") == "assistant":
            blocks = [{"type": "text", "text": content}] if isinstance(content, str) else content or []
            text = "".join(b.get("text", "") for b in blocks if b.get("type") == "text")
            calls = [{"id": b["id"], "type": "function",
                      "function": {"name": b["name"], "arguments": json.dumps(b.get("input") or {})}}
                     for b in blocks if b.get("type") == "tool_use"]
            msg = {"role": "assistant", "content": text}
            if calls:
                msg["tool_calls"] = calls
            messages.append(msg)
            continue
        blocks = [{"type": "text", "text": content}] if isinstance(content, str) else content or []
        rest = []
        for b in blocks:
            if b.get("type") == "tool_result":
                out = _parts(b.get("content"))
                if b.get("is_error"):
                    out.insert(0, {"type": "text", "text": "(tool error)"})
                messages.append({"role": "tool", "tool_call_id": b.get("tool_use_id"), "content": out})
            else:
                rest.append(b)
        parts = _parts(rest)
        if parts:
            messages.append({"role": "user", "content": parts})
    tools = [{"type": "function", "function": {"name": t["name"], "description": t.get("description", ""),
                                               "parameters": t.get("input_schema") or {}}}
             for t in payload.get("tools") or [] if t.get("name") and t.get("type") in (None, "custom")]
    out = {"model": map_model(payload.get("model")), "messages": messages, "tools": tools}
    effort = effort_of(payload)
    # An effort in the model name (gemini-4-neon-medium, set by claude-ge.cmd) wins over Claude Code's own.
    if effort and not re.search(r"-(minimal|low|medium|high|xhigh|max)$", out["model"]):
        out["reasoning_effort"] = effort
    return out


def blocks_of(text, calls):
    blocks = [{"type": "text", "text": text}] if text else []
    for c in calls:
        try:
            args = json.loads(c["function"]["arguments"] or "{}")
        except (json.JSONDecodeError, TypeError):
            args = {}
        blocks.append({"type": "tool_use", "id": c["id"], "name": c["function"]["name"],
                       "input": args if isinstance(args, dict) else {"value": args}})
    return blocks or [{"type": "text", "text": ""}]


def usage_of(usage):
    return {"input_tokens": usage.get("prompt_tokens", 0), "output_tokens": usage.get("completion_tokens", 0),
            "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0}


def error_body(exc):
    return {"type": "error", "error": {"type": ERROR_TYPES.get(exc.status, "api_error"), "message": str(exc)}}


def count_tokens(payload):
    """Rough count for /v1/messages/count_tokens (Claude Code uses it to size the context)."""
    return {"input_tokens": est_tokens(json.dumps(
        [payload.get("system"), payload.get("messages"), payload.get("tools")], ensure_ascii=False))}


async def messages_response(req, payload, complete):
    if not isinstance(payload, dict) or not isinstance(payload.get("messages"), list) or not payload["messages"]:
        return JSONResponse({"type": "error", "error": {"type": "invalid_request_error",
                                                        "message": "messages must be a nonempty array"}}, 400)
    try:
        chat = to_openai(payload)
    except (KeyError, TypeError, AttributeError) as exc:
        return JSONResponse({"type": "error", "error": {"type": "invalid_request_error",
                                                        "message": f"unsupported request: {exc}"}}, 400)
    mid = f"msg_{uuid.uuid4().hex[:24]}"
    requested = payload.get("model") or chat["model"]

    def message(blocks, stop, usage):
        return {"id": mid, "type": "message", "role": "assistant", "model": requested, "content": blocks,
                "stop_reason": stop, "stop_sequence": None, "usage": usage}

    if not payload.get("stream"):
        job = asyncio.create_task(run_completion(complete, chat))
        watcher = asyncio.create_task(disconnected(req))
        try:
            await asyncio.wait({job, watcher}, return_when=asyncio.FIRST_COMPLETED)
            if watcher.done():
                return Response(status_code=499)
            _, text, calls, _, usage = job.result()
            return message(blocks_of(text, calls), "tool_use" if calls else "end_turn", usage_of(usage))
        except BridgeError as exc:
            return JSONResponse(error_body(exc), status_code=exc.status)
        finally:
            await cancel_job(watcher)
            await cancel_job(job)

    def event(kind, data):
        return f"event: {kind}\ndata: {json.dumps({'type': kind, **data})}\n\n"

    async def sse():
        job, queue = start_streamed(complete, chat)
        sent, opened = "", False  # text streamed so far into block 0
        try:
            yield event("message_start", {"message": message([], None, usage_of({}))})
            async for piece in follow(job, queue):
                if piece is None:
                    yield event("ping", {})
                    continue
                if not opened:
                    opened = True
                    yield event("content_block_start", {"index": 0, "content_block": {"type": "text", "text": ""}})
                sent += piece
                yield event("content_block_delta", {"index": 0, "delta": {"type": "text_delta", "text": piece}})
            try:
                _, text, calls, _, usage = job.result()
            except BridgeError as exc:
                yield event("error", {"error": error_body(exc)["error"]})
                return
            blocks = blocks_of(text, calls)
            if opened:  # finish the streamed text block; the rest follow it
                rest = remainder(sent, text)
                if rest:
                    yield event("content_block_delta", {"index": 0, "delta": {"type": "text_delta", "text": rest}})
                yield event("content_block_stop", {"index": 0})
                blocks = [b for b in blocks if b["type"] != "text"]
            for i, b in enumerate(blocks, start=1 if opened else 0):
                if b["type"] == "text":
                    yield event("content_block_start", {"index": i, "content_block": {"type": "text", "text": ""}})
                    yield event("content_block_delta", {"index": i, "delta": {"type": "text_delta", "text": b["text"]}})
                else:
                    yield event("content_block_start", {"index": i, "content_block": {**b, "input": {}}})
                    yield event("content_block_delta", {"index": i, "delta": {
                        "type": "input_json_delta", "partial_json": json.dumps(b["input"])}})
                yield event("content_block_stop", {"index": i})
            yield event("message_delta", {"delta": {"stop_reason": "tool_use" if calls else "end_turn",
                                                    "stop_sequence": None}, "usage": usage_of(usage)})
            yield event("message_stop", {})
        finally:
            await cancel_job(job)

    return ManagedStream(sse(), media_type="text/event-stream")
