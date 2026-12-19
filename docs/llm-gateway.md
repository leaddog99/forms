# The model gateway — every model call goes through `llm.py`

`llm.py` is the one door for model calls in BCC. It calls through **llmkit**
(sibling repo, `pip install -e ../llmkit[anthropic]`), which makes the call,
counts it from the provider's own reply (failures included) and hands the
record back; `llm.py` writes it to `bcc_token_journal`. Accounting is
structural: a call cannot be made without being counted.

This is `feedback_single_path` applied to model calls. Adopted in stages:
Anthropic text calls 2026-10-01; the rest (direct SDK callers, embeddings,
image generation) 2026-12-19. Speech (`cook_tts.py`) belongs to voicekit and
moves with that kit's adoption.

## The calls

```python
import llm

llm.create(operation="cook_rework", model=OPUS, max_tokens=16000,
           system=..., messages=..., tools=..., tool_choice=...)     # Anthropic messages

with llm.stream(operation="markdown_to_recipe", model=..., **kw) as s:   # the same, streamed
    for text in s.text_stream: ...
    final = s.get_final_message()

llm.embed(operation="embedding", model="text-embedding-3-small", input=[...])   # OpenAI
llm.images(operation="image_generate", model=image_model(), prompt=..., size=..., quality=...)
```

Each passes the SDK's own keyword arguments through and returns the SDK's own
response. `operation` is the journal label. Callers in BCC usually go one level
up: `embeddings.embed_text / embed_texts`, `image_gen_openai._generate_image`.

What llmkit does on purpose:
- **Retries are off.** An SDK retries twice, silently, so one recorded call
  could be three billed attempts. A failure surfaces as the exception; batch
  jobs' own retry loops are the visible retries.
- **A failed call is recorded** (`meta.ok = false`, the error, zero tokens):
  a call that errored may still have been billed.
- **Timeouts:** 120 s for text and embeddings, 420 s for an image.
- Clients are built on first use (reading the key from the environment) and
  cached per key.

## Who a call was for

**The ambient context** is the default. Set it once at a request or job
boundary; every call inside is stamped and buffered, and the buffer is written
in one transaction when the context exits:

```python
with llm.context(recipe_id=rid, user_id=uid):
    ...
# or, in a large handler: llm.enter(...) at the top, llm.flush() at the exits
```

Unspecified fields inherit from an enclosing context (a batch sets
`user_id=0` once; each item sets `recipe_id`). A call outside any context is
written immediately with the placeholder user and no recipe.

**`usage_log=` (a list)** sends that call's record to the CALLER, which writes
it with its own attribution. Learned in live testing: the context does not
follow the call across these boundaries, so code there uses `usage_log`:
- **SSE streaming** — Starlette runs each step of an SSE generator in a
  different context; a context set at the top is gone by the end
  (`voice_agent.stream_grounded`).
- **Worker threads** — plain threads do not copy context variables; the
  enrichment blocks run in a ThreadPoolExecutor, each block with its own list,
  added to the caller's log in registry order (`enrich_recipe`, `enrich/api.py`).
- **The save path** — `_save_recipe_core` journals its own list and sets no
  context (`identity_card`, `defect_pass`).
- **Enrich's own journal** — `enrich/measurement` records go to
  `enrich_token_journal` (the product's costs, not a customer's).

Before adding a call, check whether it (or its caller) crosses one of those
boundaries; if so, pass the caller's `usage_log`.

## Keys

`llm.create(..., api_key=...)`, or `llm.context(api_key=...)`, overrides the
environment's Anthropic key (per-tenant keys; `estimate_cup_weight(llm_key=)`).
The context's key is an Anthropic key, so `embed` and `images` take only an
explicit `api_key=`; otherwise the SDK reads `OPENAI_API_KEY`.

The free OpenAI Moderation check (`image_gen_openai.moderate_text`) uses
llmkit's shared client and is not journalled.

## The journal row

`bcc_token_journal`: `user_id, recipe_id, operation, model, input_tokens,
output_tokens, created_at, meta`. `meta` holds `usage` (input, output, cache
write/read tokens), `ok`, `provider`, and for an image `images/size/quality`,
for embeddings `inputs` (how many texts). The table is create-if-missing only;
nothing may drop it (see the 12-19 state log: a type check that dropped it on
Postgres emptied the journal from 12-05 to 12-19).

## Cost roll-ups

`bcc_token_journal` is the source of truth. The rework cost panel
(`_cook.rework_cost`, the rework log line, the form's metadata panel) is a
derivation over the journal rows for that `recipe_id`.

## Checking a change

For the 12-19 move, every moved call was run old vs new
against recording stand-ins for the SDKs (same request to the provider, same
result, same usage record in the same place), then once for real per call
kind (message, stream, embedding, image) with the rows checked in the journal.
