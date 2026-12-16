# Token usage

The bridge prefers recognized usage metadata in the upstream response. The saved
response inspected on 2026-11-19 contained none; `assistToken` and `uToken` are not
token counts.

When metadata is absent, Gemini text is counted locally with Google's tokenizer:

    python -m pip install -r requirements-tokenizer.txt

The exact requested model is tried first. If the installed SDK does not support
it, `gemini-2.5-pro` is used as an explicitly labeled approximate tokenizer.
Other model families, missing dependencies, and tokenizer errors fall back to
the original character estimate. No prompts are sent to an external counting
API. Vocabulary files can be downloaded by Google's SDK on first use.

`prompt_tokens` describes the final attempt's rendered prompt. Completion tokens
include the answer (including tool blocks) plus exposed thinking. Hidden thinking,
attachment contents, and server-added context cannot be counted locally. No
invented image/PDF token constant is added.

The standard OpenAI usage fields stay compatible with clients. The additional
`usage.bridge_usage` object reports:

- `source`: `upstream`, `local_tokenizer`, `local_tokenizer_proxy`, or
  `character_estimate`.
- `tokenizer_model`: the vocabulary used, if any.
- `reasoning_tokens` and `reasoning_complete`: whether reasoning was actually
  reported upstream; a local count covers exposed text only.
- `uncounted_attachments` and `server_context_unknown`: remaining omissions.
- `attempt_count` and `all_attempts`: cumulative token counts across retries,
  separate from the final prompt's context count.

T3/OpenCode may ignore these extra fields; their ordinary usage display still
describes only the final attempt. `usage.jsonl` records every completed upstream
call (including blocks and HTTP errors), with measurement details for each.
Transport failures before a response are not counted. Historical log entries
remain character estimates; the report sums old and new entries together.

The counter does not compute monetary charges. Even a matching local tokenizer
cannot verify provider billing or hidden context.

After editing, restart the bridge to activate changes. Validate with:

    python -m unittest -v test_token_usage
