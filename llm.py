"""llm.py - the single gateway every model call routes through.

The calls are made by llmkit (sibling repo, `pip install -e ../llmkit[anthropic]`),
which counts each one - from the provider's own reply, failures included - and
hands the record to this module, which writes it to `bcc_token_journal`:

    llm.create(operation=..., model=..., **messages_kwargs)    Anthropic messages (any provider)
    llm.stream(operation=..., model=..., **messages_kwargs)    the same, streamed (Anthropic only)
    llm.embed(operation=..., model=..., input=[...])            OpenAI embeddings
    llm.images(operation=..., model=..., prompt=..., size=...)  OpenAI image generation

Each passes the provider SDK's own keyword arguments through and returns the
SDK's own response. WHICH model a job uses is a System setting, read on every
call, so a model is changed in the System form, not in code:

    llm.create(operation="chapter_classify", model=llm.model_for("chapter_model"), ...)

create() takes an OpenAI model id too (gpt-...): llmkit answers the same
Anthropic-style request on OpenAI and returns an Anthropic-shaped reply, so
call sites never change with the provider.

Who a call was for comes from an AMBIENT context set once at a request or job
boundary:

    with llm.context(recipe_id=rid, user_id=uid):
        resp = llm.create(operation="cook_rework", model=OPUS, max_tokens=16000,
                          system=..., messages=..., tools=...)

A call made outside any context still journals (placeholder user, no recipe).

`usage_log=` (a list) sends that call's record to the CALLER instead, which
writes it with its own attribution. For code where the context cannot follow:
worker threads (enrichment blocks), SSE generators (Starlette moves each
iteration to another context), the save path, and Enrich's own journal.

Journalling never breaks a call: a journal failure is logged and swallowed;
the model's response is always returned. See docs/llm-gateway.md.
"""
from __future__ import annotations

import contextlib
import contextvars
import os
import time as _time
from input.pipeline.db import connect as db_connect
from typing import Any, Iterator, Optional

from input.pipeline.token_journal import write_usage_entries

# Same recipes.db the rest of the app journals into (DB_PATH in save_recipe_api).
# Overridable for tests via BCC_DB.
_DB_PATH = os.environ.get("BCC_DB", "recipes.db")
PLACEHOLDER_USER_ID = 1  # matches save_recipe_api.PLACEHOLDER_USER_ID until identity is wired


# --------------------------------------------------------------------------- #
# Ambient call context (contextvars — async- and thread-safe; survives the
# Starlette threadpool hop). Usage entries buffer here and flush in ONE
# transaction when the OWNING context exits.
# --------------------------------------------------------------------------- #
class _Ctx:
    __slots__ = ("recipe_id", "user_id", "api_key", "buffer")

    def __init__(self, recipe_id, user_id, api_key):
        self.recipe_id = recipe_id
        self.user_id = user_id
        self.api_key = api_key
        self.buffer: list[dict] = []


_current: "contextvars.ContextVar[Optional[_Ctx]]" = contextvars.ContextVar("llm_ctx", default=None)


@contextlib.contextmanager
def context(*, recipe_id: Optional[str] = None, user_id: Optional[int] = None,
            api_key: Optional[str] = None) -> Iterator[_Ctx]:
    """Stamp every LLM call inside this block with (recipe_id, user_id, api_key).
    Unspecified fields INHERIT from an enclosing context — so a batch can set
    user_id=0 once and each item override just recipe_id. Buffered usage flushes
    to the journal when this (owning) context exits."""
    parent = _current.get()
    ctx = _Ctx(
        recipe_id=recipe_id if recipe_id is not None else (parent.recipe_id if parent else None),
        user_id=user_id if user_id is not None else (parent.user_id if parent else None),
        api_key=api_key if api_key is not None else (parent.api_key if parent else None),
    )
    token = _current.set(ctx)
    try:
        yield ctx
    finally:
        _current.reset(token)
        _flush(ctx)


def enter(*, recipe_id: Optional[str] = None, user_id: Optional[int] = None,
          api_key: Optional[str] = None) -> None:
    """Begin an ambient context WITHOUT a with-block — for large request handlers
    where wrapping the whole body is impractical. Inherits unspecified fields from
    any enclosing context. Pair with flush() at the handler's exit points (the
    existing _journal_usage sites already are those). No explicit reset needed:
    each request runs in its OWN copied contextvars context (Starlette task /
    anyio threadpool copy), so the set is discarded when the request ends and never
    leaks across requests. Calls inside still buffer + attribute correctly; the
    contextvar is shared by reference into asyncio.to_thread workers, so usage from
    a worker buffers onto the same context and flush() (back in the handler) writes
    it with this attribution."""
    parent = _current.get()
    ctx = _Ctx(
        recipe_id=recipe_id if recipe_id is not None else (parent.recipe_id if parent else None),
        user_id=user_id if user_id is not None else (parent.user_id if parent else None),
        api_key=api_key if api_key is not None else (parent.api_key if parent else None),
    )
    _current.set(ctx)


def flush() -> None:
    """Flush the active context's buffered entries mid-run — for long batch loops
    that would otherwise hold many entries until the outer context closes, and for
    enter()-style handlers that flush at their existing exit points."""
    ctx = _current.get()
    if ctx is not None:
        _flush(ctx)


def _flush(ctx: _Ctx) -> None:
    if not ctx.buffer:
        return
    entries, ctx.buffer = ctx.buffer, []
    uid = ctx.user_id if ctx.user_id is not None else PLACEHOLDER_USER_ID
    try:
        with db_connect(_DB_PATH) as conn:
            write_usage_entries(conn, user_id=uid, recipe_id=ctx.recipe_id, entries=entries)
    except Exception as e:  # noqa: BLE001 — journaling must never break the caller
        print(f"[llm] journal flush failed: {e}")


# --------------------------------------------------------------------------- #
# THE ENGINE: llmkit. It makes the call and counts it. What it does on purpose:
#   * retries are OFF (an SDK retries twice, silently: one recorded call could
#     be three billed attempts). A failure surfaces as the exception; the batch
#     jobs' own retry loops are the visible retries.
#   * a FAILED call is recorded too (meta.ok = false, zero tokens): a call
#     that errored may still have been billed.
#   * clients are cached per key inside the kit.
# --------------------------------------------------------------------------- #
import llmkit


def _resolve_key(api_key: Optional[str]) -> Optional[str]:
    if api_key is not None:
        return api_key
    ctx = _current.get()
    return ctx.api_key if ctx is not None else None


def _entry(u: "llmkit.Usage") -> dict:
    """llmkit.Usage -> one `bcc_token_journal` row (operation, model, tokens,
    meta). `meta.usage` carries the token counts; images and embeddings add
    what they are billed on (images, size, quality / inputs)."""
    usage_block = {"input_tokens": u.input_tokens, "output_tokens": u.output_tokens,
                   "cache_creation_input_tokens": u.cache_write_tokens,
                   "cache_read_input_tokens": u.cache_read_tokens}
    meta: dict = {"usage": usage_block, "ok": bool(u.ok), "provider": u.provider}
    if u.error:
        meta["error"] = str(u.error)[:300]
    if u.images:
        meta.update(images=u.images, size=u.size, quality=u.quality)
    for k in ("response_id", "finish_reason", "stop_reason", "inputs"):
        if k in (u.meta or {}):
            meta[k] = u.meta[k]
    if u.cost_usd is not None:
        meta["cost_usd"] = str(u.cost_usd)
    return {"operation": u.operation, "model": u.model,
            "input_tokens": int(u.input_tokens or 0),
            "output_tokens": int(u.output_tokens or 0), "meta": meta}


def _sink(u: "llmkit.Usage") -> None:
    """The default journal: buffered on the active context (written in one
    transaction when it exits), or written now when there is none."""
    entry = _entry(u)
    ctx = _current.get()
    if ctx is not None:
        ctx.buffer.append(entry)
        return
    try:
        with db_connect(_DB_PATH) as conn:
            write_usage_entries(conn, user_id=PLACEHOLDER_USER_ID, recipe_id=None, entries=[entry])
    except Exception as e:  # noqa: BLE001
        print(f"[llm] immediate journal failed: {e}")


def _journal_into(usage_log: Optional[list]):
    """The per-call journal for `usage_log=`: the record goes into the caller's
    list instead of the ambient journal. None -> the default journal."""
    if usage_log is None:
        return None
    return lambda u: usage_log.append(_entry(u))


llmkit.configure(journal=_sink)


# --------------------------------------------------------------------------- #
# THE AI SERVICE ITSELF IS DOWN (2026-12-21: the account ran out of credit and
# Enrich / Ask Chef just stopped, with no message anywhere). Every call passes
# here, so this is where it is noticed once for the whole system: a staff alert
# (the red pill on every page, input.pipeline.alerts) is raised while it lasts,
# the curator is emailed when it starts, and the first good call clears it.
# Per-screen messages are the API's 503 handler (save_recipe_api).
# --------------------------------------------------------------------------- #

ALERT_KEY = "ai_service"
_RECHECK_S = 300          # a good call clears an alert another process raised, at most this often
_status = {"problem": None, "raised_at": 0.0, "cleared_at": 0.0}


def _saw_failure(exc: BaseException) -> None:
    problem = llmkit.service_problem(exc)
    if not problem:
        return
    now = _time.time()
    if _status["problem"] == problem.kind and now - _status["raised_at"] < 60:
        return                                   # already said, a moment ago
    try:
        from input.pipeline import alerts
        was_open = any(a.get("key") == ALERT_KEY for a in alerts.open_alerts(include_dismissed=True))
        title = {"out_of_credit": "The AI service is out of credit",
                 "auth": "The AI service refused our access key",
                 "rate_limited": "The AI service is rate-limiting us",
                 "overloaded": "The AI service is busy or down",
                 "unreachable": "The AI service cannot be reached"}.get(problem.kind, "The AI service failed")
        body = (f"{title}. AI features (Enrich, Ask Chef, extraction, translation, "
                f"dish refreshes) fail until it is fixed.\n\nProvider said: {problem.detail}")
        alerts.raise_alert(ALERT_KEY, title + ": AI features are failing", body)
        if not was_open and problem.needs_a_person:
            alerts.alert_curator(title, body)
    except Exception as e:  # noqa: BLE001 - alerting never breaks the call
        print(f"[llm] could not raise the AI-service alert: {e}")
    _status.update(problem=problem.kind, raised_at=now)


def _saw_success() -> None:
    now = _time.time()
    if _status["problem"] is None and now - _status["cleared_at"] < _RECHECK_S:
        return
    try:
        from input.pipeline import alerts
        alerts.clear_alert(ALERT_KEY)
    except Exception as e:  # noqa: BLE001
        print(f"[llm] could not clear the AI-service alert: {e}")
    _status.update(problem=None, cleared_at=now)


def _watched(call):
    try:
        out = call()
    except Exception as exc:
        _saw_failure(exc)
        raise
    _saw_success()
    return out


# --------------------------------------------------------------------------- #
# Which model: a System setting per job (input/pipeline/system_config.py,
# category "AI models").
# --------------------------------------------------------------------------- #
def model_for(setting: str) -> str:
    """The model id the System setting `setting` names; its seed value when the
    setting is blank. Read on every call, so a change in the System form needs
    no restart."""
    from input.pipeline import system_config
    value = str(system_config.get_setting(setting) or "").strip()
    return value or str(system_config.seed_value(setting) or "")


# Haiku 5.5 thinks by default. Our calls are one-shot reads and labels, and
# with thinking on it failed 6 of 20 recipe pages that it read correctly with
# thinking off (test 2026-12-21). A caller that wants it passes `thinking=`.
_THINKING_OFF_BY_DEFAULT = ("claude-haiku-5-5",)


# --------------------------------------------------------------------------- #
# The calls - SDK kwargs pass through; the SDK's own objects return.
# --------------------------------------------------------------------------- #
def create(*, operation: str, model: str, api_key: Optional[str] = None,
           usage_log: Optional[list] = None, **kwargs) -> Any:
    """Anthropic `messages.create`, counted. `operation` is the journal label;
    system/messages/max_tokens/tools/tool_choice/temperature/... pass through.
    An OpenAI model id is answered by OpenAI in the same shape; the context's
    api_key is an Anthropic key, so OpenAI reads OPENAI_API_KEY instead."""
    journal = _journal_into(usage_log)
    if llmkit.provider_of(model) == "openai":
        return _watched(lambda: llmkit.openai_messages(
            operation=operation, model=model, journal=journal, **kwargs))
    if model.startswith(_THINKING_OFF_BY_DEFAULT):
        kwargs.setdefault("thinking", {"type": "disabled"})
    return _watched(lambda: llmkit.anthropic_create(
        operation=operation, model=model, api_key=_resolve_key(api_key),
        journal=journal, **kwargs))


@contextlib.contextmanager
def stream(*, operation: str, model: str, api_key: Optional[str] = None,
           usage_log: Optional[list] = None, **kwargs) -> Iterator[Any]:
    """Anthropic `messages.stream`, counted: yields the SDK stream (iterate it,
    .text_stream, .get_final_message()); the final message's usage is
    recorded on exit, an aborted stream as a failure. Anthropic models only."""
    if llmkit.provider_of(model) != "anthropic":
        raise ValueError(f"llm.stream needs an Anthropic model, not {model!r}")
    if model.startswith(_THINKING_OFF_BY_DEFAULT):
        kwargs.setdefault("thinking", {"type": "disabled"})
    try:
        with llmkit.anthropic_stream(operation=operation, model=model,
                                     api_key=_resolve_key(api_key),
                                     journal=_journal_into(usage_log), **kwargs) as s:
            yield s
    except Exception as exc:
        _saw_failure(exc)
        raise
    _saw_success()


def embed(*, operation: str, model: str, api_key: Optional[str] = None,
          usage_log: Optional[list] = None, **kwargs) -> Any:
    """OpenAI `embeddings.create`, counted (input tokens, and how many texts).
    The context's api_key is an Anthropic key, so only an explicit `api_key`
    is passed; otherwise the SDK reads OPENAI_API_KEY."""
    return _watched(lambda: llmkit.openai_embed(
        operation=operation, model=model, api_key=api_key,
        journal=_journal_into(usage_log), **kwargs))


def images(*, operation: str, model: str, api_key: Optional[str] = None,
           usage_log: Optional[list] = None, **kwargs) -> Any:
    """OpenAI `images.generate`, counted (images, size, quality, and the
    tokens the gpt-image family reports). Key as for embed()."""
    return _watched(lambda: llmkit.openai_images(
        operation=operation, model=model, api_key=api_key,
        journal=_journal_into(usage_log), **kwargs))
