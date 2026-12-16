"""Local text tokenization and conservative upstream usage extraction.

No prompt text is sent to a counting service. Google's tokenizer may download
its vocabulary on first use. Proxy tokenizers remain explicitly approximate.
"""
import json
from functools import lru_cache


def est_tokens(text):
    if not text:
        return 0
    ascii_chars = sum(ord(ch) < 128 for ch in text)
    return (ascii_chars + 3) // 4 + len(text) - ascii_chars


@lru_cache(maxsize=16)
def tokenizer_for(model):
    if not model.startswith("gemini-"):
        return None, None
    try:
        from google.genai.local_tokenizer import LocalTokenizer
    except ImportError:
        return None, None
    for name in dict.fromkeys((model, "gemini-2.5-pro")):
        try:
            return LocalTokenizer(model_name=name), name
        except Exception as exc:
            print(f"tokenizer {name} unavailable: {type(exc).__name__}", flush=True)
    return None, None


def count_text(text, model):
    tokenizer, name = tokenizer_for(model)
    if tokenizer is not None:
        try:
            # The local implementation counts text pieces without chat framing.
            n = tokenizer.count_tokens(text).total_tokens if text else 0
            return n, "local_tokenizer" if name == model else "local_tokenizer_proxy", name
        except Exception as exc:
            print(f"token counting failed: {type(exc).__name__}", flush=True)
    return est_tokens(text), "character_estimate", None


def upstream_usage(raw):
    """Use the last complete usage snapshot, never sum streaming snapshots.

    Recognize only named usage containers, not arbitrary fields containing
    'token' (assistToken and uToken are not usage). Never parse reply text.
    """
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        return None
    found = []

    def number(obj, *names):
        for name in names:
            value = obj.get(name)
            if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
                return value
            if isinstance(value, str) and value.isascii() and value.isdecimal():
                return int(value)
        return None

    def walk(node):
        if isinstance(node, list):
            for item in node:
                walk(item)
        elif isinstance(node, dict):
            for key, value in node.items():
                if key in ("usageMetadata", "usage_metadata", "usage") and isinstance(value, dict):
                    p = number(value, "promptTokenCount", "prompt_token_count", "prompt_tokens", "input_tokens")
                    c = number(value, "candidatesTokenCount", "candidates_token_count", "completion_tokens", "output_tokens")
                    if p is not None and c is not None:
                        details = value.get("completion_tokens_details") or value.get("output_tokens_details") or {}
                        if not isinstance(details, dict):
                            details = {}
                        thinking = number(value, "thoughtsTokenCount", "thoughts_token_count")
                        # OpenAI completion_tokens already includes reasoning; Gemini candidates does not.
                        if thinking is None:
                            thinking = number(details, "reasoning_tokens")
                            visible = max(0, c - (thinking or 0))
                            completion = c
                        else:
                            visible, completion = c, c + thinking
                        found.append({"prompt_tokens": p, "completion_tokens": completion,
                                      "total_tokens": p + completion,
                                      "visible_output_tokens": visible, "reasoning_tokens": thinking,
                                      "reported_total_tokens": number(value, "totalTokenCount", "total_token_count", "total_tokens")})
                else:
                    walk(value)
    walk(data)
    return found[-1] if found else None


def measure_usage(prompt, answer, thinking, model, raw="", attachments=0):
    measured = upstream_usage(raw)
    if measured is not None:
        p, c, total = (measured[k] for k in ("prompt_tokens", "completion_tokens", "total_tokens"))
        visible, reasoning = measured["visible_output_tokens"], measured["reasoning_tokens"]
        source, tokenizer = "upstream", None
    else:
        p, source, tokenizer = count_text(prompt, model)
        visible, _, _ = count_text(answer, model)
        reasoning, _, _ = count_text(thinking, model)
        c, total = visible + reasoning, p + visible + reasoning
    extra = {"source": source, "tokenizer_model": tokenizer,
             "visible_output_tokens": visible, "reasoning_tokens": reasoning,
             "reasoning_complete": measured is not None and reasoning is not None,
             "uncounted_attachments": attachments if measured is None else 0,
             "server_context_unknown": measured is None}
    if measured is not None:
        extra["reported_total_tokens"] = measured["reported_total_tokens"]
    return {"prompt_tokens": p, "completion_tokens": c, "total_tokens": total,
            "completion_tokens_details": {"reasoning_tokens": reasoning or 0}, "bridge_usage": extra}


def with_attempts(attempts):
    """Standard fields describe the final attempt; extensions describe all work."""
    usage = {**attempts[-1], "bridge_usage": dict(attempts[-1]["bridge_usage"])}
    usage["bridge_usage"]["attempt_count"] = len(attempts)
    usage["bridge_usage"]["all_attempts"] = {
        k: sum(a[k] for a in attempts)
        for k in ("prompt_tokens", "completion_tokens", "total_tokens")
    }
    return usage
