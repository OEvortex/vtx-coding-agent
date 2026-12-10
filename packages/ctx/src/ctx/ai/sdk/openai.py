"""OpenAI Chat Completions SDK using raw HTTP via aiohttp."""

from __future__ import annotations

import asyncio
import copy
import logging
import os
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from typing import Any

import aiohttp

from ctx.ai.provider_hooks import ProviderRetryableError, before_provider_retry, prepare_request
from ctx.ai.sdk._sse import SSEState, StreamTruncatedError, iter_sse_json
from ctx.ai.sdk.base import BaseLLMSDK, GenerationConfig, GenerationResponse, Message, ToolCall
from ctx.ai.thinking import OPENAI_COMPLETIONS, resolve_reasoning_params

logger = logging.getLogger(__name__)

__all__ = ["OpenAISDK", "StreamTruncatedError"]

_DEFAULT_MODEL = "gpt-4o"
_MAX_RETRIES = 3
_RETRY_BASE_DELAY = 1.0
_ERROR_BODY_LIMIT = 300
#: How many times a request may be re-sent with an unsupported parameter
#: removed. Gateways differ wildly in which optional fields they implement,
#: and a 400 for one unknown key used to fail the whole turn.
_MAX_PARAM_FALLBACKS = 3

#: (wire key, replacement key or None to drop it). Only consulted when the
#: provider's own error body names the parameter, so an unrelated 400 is never
#: silently rewritten into a different request.
_PARAM_FALLBACKS: tuple[tuple[str, str | None], ...] = (
    ("max_completion_tokens", "max_tokens"),
    ("max_tokens", "max_completion_tokens"),
    ("stream_options", None),
    ("reasoning_effort", None),
    ("parallel_tool_calls", None),
    ("store", None),
    ("temperature", None),
    ("top_p", None),
)


def _flatten_tool_schemas(node: Any) -> bool:
    """Rewrite ``oneOf`` tool-schema nodes as ``anyOf`` in place; True if changed.

    Several providers and grammar-compiled gateways reject ``oneOf`` in tool
    schemas outright (OpenAI strict mode, ModelRun-backed routes), and some
    strict validators (DeepSeek's) additionally require a sibling ``type``
    next to ``anyOf``. Renaming preserves the model's view of the schema —
    the variants and their const tags are untouched — while removing the
    keyword those validators refuse. The ``discriminator`` hint goes with it.
    """
    changed = False
    if isinstance(node, dict):
        if "oneOf" in node:
            variants = node.pop("oneOf")
            if isinstance(node.get("anyOf"), list) and isinstance(variants, list):
                node["anyOf"] = [*node["anyOf"], *variants]
            else:
                node["anyOf"] = variants
            changed = True
        if "discriminator" in node:
            del node["discriminator"]
            changed = True
        variants = node.get("anyOf")
        if isinstance(variants, list) and variants and "type" not in node:
            types = {v.get("type") for v in variants if isinstance(v, dict)}
            if len(types) == 1 and None not in types:
                node["type"] = types.pop()
                changed = True
        for value in list(node.values()):
            changed = _flatten_tool_schemas(value) or changed
    elif isinstance(node, list):
        for value in node:
            changed = _flatten_tool_schemas(value) or changed
    return changed


def _downgrade_body(
    body: dict[str, Any],
    error_text: str,
    tried: set[str] | None = None,
    params: tuple[tuple[str, str | None], ...] | None = None,
) -> dict[str, Any] | None:
    """A copy of ``body`` with the parameter the provider rejected removed.

    Returns ``None`` when the error does not name a known-optional parameter, so
    a genuine request error still surfaces unchanged. ``tried`` stops the
    rename fallbacks from ping-ponging between ``max_tokens`` and
    ``max_completion_tokens`` forever on a provider that accepts neither.
    """
    tried = tried if tried is not None else set()
    lowered = error_text.lower()
    if "tools" not in tried and any(
        marker in lowered for marker in ("oneof", "anyof", "discriminator", "schema", "tool")
    ):
        tools = body.get("tools")
        if tools:
            new_body = dict(body)
            new_body["tools"] = copy.deepcopy(tools)
            if _flatten_tool_schemas(new_body["tools"]):
                tried.add("tools")
                logger.warning(
                    "Provider rejected tool schema; retrying with flattened anyOf (%s)",
                    error_text[:160],
                )
                return new_body
    for key, replacement in params if params is not None else _PARAM_FALLBACKS:
        if key not in body or key in tried:
            continue
        if key not in lowered and key.replace("_", " ") not in lowered:
            continue
        new_body = dict(body)
        value = new_body.pop(key)
        if replacement is not None:
            new_body.setdefault(replacement, value)
        tried.add(key)
        logger.warning("Provider rejected %r; retrying without it (%s)", key, error_text[:160])
        return new_body
    return None


def _is_transient_error(e: Exception) -> bool:
    msg = str(e).lower()
    # Status codes appear in the message built by the transport; a retryable
    # status must be retried here too, or a single 503 fails the whole turn
    # before the agent's own open-retry loop ever sees it.
    if any(f" {code}" in msg for code in (429, 500, 502, 503, 504, 529)):
        return True
    return any(
        s in msg
        for s in [
            "connection",
            "connect",
            "timeout",
            "timed out",
            "reset",
            "broken pipe",
            "eof",
            "network",
            "unavailable",
            "bad gateway",
            "gateway timeout",
            "service unavailable",
            "provider returned error",
            "overloaded",
            "capacity",
        ]
    )


async def _provider_retry_delay(
    sdk: OpenAISDK, status: int, headers: Any, body: str
) -> float | None:
    """Ask the provider error hooks whether this failure deserves a waited retry."""
    return await before_provider_retry(
        provider=sdk._provider_slug or "openai", status=status, headers=headers, body=body
    )


async def _retry_on_transient(coro_factory, max_retries: int = _MAX_RETRIES) -> Any:
    last_error = None
    for attempt in range(max_retries):
        try:
            return await coro_factory()
        except Exception as e:
            last_error = e
            # Hook-approved retries carry their own delay (e.g. a provider's
            # Retry-After on 409 session_busy); they must not fall back to the
            # exponential schedule, which is far shorter than the asked wait.
            if isinstance(e, ProviderRetryableError):
                if attempt == max_retries - 1:
                    raise
                logger.warning(
                    "Provider asked for a retry (attempt %d/%d) in %.1fs: %s",
                    attempt + 1,
                    max_retries,
                    e.delay,
                    str(e)[:200],
                )
                await asyncio.sleep(e.delay)
                continue
            if not _is_transient_error(e) or attempt == max_retries - 1:
                raise
            delay = _RETRY_BASE_DELAY * (2**attempt)
            logger.warning(
                "Transient error (attempt %d/%d), retrying in %.1fs: %s",
                attempt + 1,
                max_retries,
                delay,
                str(e)[:200],
            )
            await asyncio.sleep(delay)
    if last_error is not None:
        raise last_error


def _first_choice(completion: dict[str, Any]) -> dict[str, Any]:
    """The first choice, or a real error when the provider sent none.

    A 200 with an empty ``choices`` list happens (content filters, some
    gateways' error envelopes). Indexing it raised ``KeyError: 'choices'``,
    which the caller reported as a generation failure with no explanation.
    """
    choices = completion.get("choices")
    if not choices:
        detail = completion.get("error") or completion.get("detail") or completion
        raise RuntimeError(f"the provider returned no choices: {str(detail)[:300]}")
    return choices[0]


def _text_of(value: Any) -> str:
    """Coerce a wire content field to text (some gateways send part lists)."""
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "".join(
            part.get("text", "") if isinstance(part, dict) else str(part) for part in value
        )
    return str(value)


def _normalize_usage(usage: Any) -> dict[str, Any]:
    """Flatten OpenAI chat/completions usage into the SDK's canonical token names.

    ``model_dump()`` keeps cache and reasoning counts nested under
    ``prompt_tokens_details``/``completion_tokens_details``, but every consumer
    (``openai_sdk._process_stream``, ``tui/export``) reads flat keys.

    ``input_tokens`` is also made *exclusive* of the cached prefix. OpenAI
    reports ``prompt_tokens`` as the whole prompt, cached part included, while
    the rest of the codebase (and Anthropic) treats ``input_tokens`` and the
    cache counts as siblings that add up. Passing OpenAI's number straight
    through therefore double counts every cache read, in every total derived
    from it -- context meters, session totals, /usage, budgets. Cache
    *writes* are subtracted too, same reasoning; Anthropic's `input_tokens`
    excludes both already, so nothing is subtracted there.
    """
    try:
        data = usage.model_dump()
    except Exception:  # noqa: BLE001
        data = dict(usage) if isinstance(usage, dict) else {}
    prompt = data.get("prompt_tokens", 0) or data.get("input_tokens", 0)
    completion = data.get("completion_tokens", 0) or data.get("output_tokens", 0)
    ptd = data.get("prompt_tokens_details") or {}
    cached = ptd.get("cached_tokens") or 0
    written = ptd.get("cache_write_tokens") or ptd.get("cache_creation_input_tokens") or 0
    # Clamped: a gateway reporting overlapping detail fields must not be able
    # to drive input negative, which would then read as a huge cache total.
    out: dict[str, Any] = {
        "input_tokens": max(prompt - cached - written, 0),
        "output_tokens": completion,
        "total_tokens": data.get("total_tokens", prompt + completion),
    }
    if cached:
        out["cached_tokens"] = cached
    if written:
        out["cache_write_tokens"] = written
    ctd = data.get("completion_tokens_details") or {}
    if ctd.get("reasoning_tokens"):
        out["reasoning_tokens"] = ctd["reasoning_tokens"]
    return out


async def _openai_stream_chunks(
    stream: AsyncIterator[dict[str, Any]], *, state: SSEState | None = None
) -> AsyncGenerator[dict[str, Any], None]:
    from ctx.ai.phase_parser import (
        INLINE_THINK_SIGNATURE,
        ResponseDelta,
        ThinkDelta,
        ThinkEnd,
        ThinkingPhaseParser,
    )

    # Per tool call: accumulated ToolCallArgumentsStream plus the identity the
    # provider has emitted so far. Stream state stays off any content block.
    tool_calls_acc: dict[int, dict[str, Any]] = {}
    phase_parser = ThinkingPhaseParser()
    # Chars of the current thinking block already handed downstream, so the
    # end-of-think flush only sends the remainder.
    thinking_emitted = 0
    finish_reason: str | None = None
    emitted = False

    def _to_chunks(phase_events) -> list[dict[str, Any]]:
        """Turn splitter events into stream chunks, tracking what was shown.

        Shared by the per-delta path and the end-of-body flush so both account
        for emitted reasoning text the same way.
        """
        nonlocal thinking_emitted, emitted
        out: list[dict[str, Any]] = []
        for phase_event in phase_events:
            if isinstance(phase_event, ThinkDelta):
                thinking_emitted += len(phase_event.text)
                out.append(
                    {
                        "type": "reasoning",
                        "content": phase_event.text,
                        "signature": INLINE_THINK_SIGNATURE,
                    }
                )
            elif isinstance(phase_event, ThinkEnd):
                remaining = phase_event.full_thinking[thinking_emitted:]
                if remaining:
                    out.append(
                        {
                            "type": "reasoning",
                            "content": remaining,
                            "signature": INLINE_THINK_SIGNATURE,
                        }
                    )
                thinking_emitted = 0
            elif isinstance(phase_event, ResponseDelta):
                emitted = True
                out.append({"type": "text", "content": phase_event.text})
            # ThinkStart / ResponseStart / ResponseEnd carry no text of their own.
        return out

    def _feed_content(text: str) -> list[dict[str, Any]]:
        """Run assistant text through the inline-think splitter.

        A single delta can carry both reasoning and answer text (reasoning
        gateways do this), so this is called independently of the reasoning
        branch instead of in an ``elif`` that dropped the text.
        """
        return _to_chunks(phase_parser.feed(text))

    try:
        async for chunk in stream:
            # A mid-stream error frame is a failure, not a missing chunk: the
            # provider is telling us it stopped early (quota, policy, capacity).
            # Dropping it here is what made those turns end with half an answer
            # and no message at all.
            error = chunk.get("error")
            if error:
                message = error.get("message") if isinstance(error, dict) else str(error)
                code = error.get("code") if isinstance(error, dict) else None
                detail = f"{code}: {message}" if code else str(message)
                raise RuntimeError(f"provider stream error: {detail}")
            usage = chunk.get("usage")
            if usage:
                yield {"type": "usage", "usage": _normalize_usage(usage)}
            choices = chunk.get("choices")
            if not choices:
                continue
            choice = choices[0]
            if choice.get("finish_reason"):
                finish_reason = choice["finish_reason"]
            delta = choice.get("delta") or {}
            reasoning_delta = (
                delta.get("reasoning_content")
                or delta.get("reasoning")
                or delta.get("reasoning_text")
            )
            if reasoning_delta:
                emitted = True
                yield {
                    "type": "reasoning",
                    "content": reasoning_delta,
                    "signature": "reasoning_content",
                }
            if delta.get("content"):
                for phase_chunk in _feed_content(delta["content"]):
                    yield phase_chunk
            tc_deltas = delta.get("tool_calls")
            if tc_deltas:
                for tc_delta in tc_deltas:
                    idx = tc_delta.get("index") or 0
                    acc: dict[str, Any] | None = tool_calls_acc.get(idx)
                    if acc is None:
                        from ctx.ai.streaming_json import ToolCallArgumentsStream

                        acc = {
                            "id": "",
                            "name": "",
                            "args": ToolCallArgumentsStream(),
                            "started": False,
                        }
                        tool_calls_acc[idx] = acc
                    if tc_delta.get("id"):
                        acc["id"] = tc_delta["id"]
                    fn = tc_delta.get("function")
                    if fn is not None:
                        if fn.get("name"):
                            acc["name"] = fn["name"]
                        if fn.get("arguments"):
                            arguments_delta = fn["arguments"]
                            partial = acc["args"].append(arguments_delta)
                            if not acc["started"]:
                                acc["started"] = True
                                yield {
                                    "type": "tool_call_start",
                                    "index": idx,
                                    "id": acc["id"],
                                    "name": acc["name"],
                                }
                            emitted = True
                            yield {
                                "type": "tool_call_delta",
                                "index": idx,
                                "arguments_delta": arguments_delta,
                                "partial_arguments": partial,
                                "id": acc["id"],
                                "name": acc["name"],
                            }
                    elif not acc["started"] and (acc["id"] or acc["name"]):
                        # Identity arrived without arguments yet: open the call
                        # so the UI sees it before the first arg fragment.
                        acc["started"] = True
                        yield {
                            "type": "tool_call_start",
                            "index": idx,
                            "id": acc["id"],
                            "name": acc["name"],
                        }
        # End of the body: whatever the splitter was still holding is real
        # answer text, so it must be shown before the stream is judged.
        for phase_chunk in _to_chunks(phase_parser.flush()):
            yield phase_chunk

        # Judge completeness *before* finalising tool calls. A cut stream
        # leaves half-written JSON arguments, and finalising those handed the
        # agent a tool call that could only fail (or, worse, silently ran with
        # the arguments that happened to parse). A cut turn is now reported as
        # recoverable instead.
        cut = state is not None and state.looks_cut(finished=bool(finish_reason))
        if cut:
            raise StreamTruncatedError(
                "the response was cut off mid-stream (no [DONE] and no "
                f"finish_reason){'' if emitted else ' before any content'}:"
                " the connection was most likely reset, or the provider closed "
                "it early"
            )
        for idx in sorted(tool_calls_acc):
            acc = tool_calls_acc[idx]
            if not acc["started"]:
                yield {
                    "type": "tool_call_start",
                    "index": idx,
                    "id": acc["id"],
                    "name": acc["name"],
                }
            parsed = acc["args"].finish()
            yield {
                "type": "tool_call_end",
                "index": idx,
                "arguments": parsed.arguments,
                "arguments_error": parsed.arguments_error,
            }
        if finish_reason:
            yield {"type": "finish_reason", "finish_reason": finish_reason}
    except (GeneratorExit, asyncio.CancelledError):
        return
    except (aiohttp.ClientError, TimeoutError, ConnectionError) as exc:
        # The socket died mid-answer. Before this was caught, a reset mid-stream
        # surfaced as a raw aiohttp traceback (or, worse, as a normal end of
        # stream) instead of a resumable partial answer.
        if emitted or (state is not None and state.events):
            raise StreamTruncatedError(
                f"the connection dropped mid-stream: {type(exc).__name__}: {exc}"
            ) from exc
        raise
    finally:
        if hasattr(stream, "close"):
            try:
                from typing import cast as typing_cast

                await typing_cast(Any, stream).close()
            except BaseException:  # noqa: BLE001
                logger.debug("error closing stream", exc_info=True)


def _tool_param(tool: dict[str, Any]) -> dict[str, Any]:
    """One wire tool entry, preserving a grammar when the provider sent one.

    The transport is raw HTTP, so both the common case and the
    grammar-constrained case are plain dicts with the same shape; a grammar is
    simply an extra field on the function object.
    """
    function = tool.get("function", {})
    wire_function: dict[str, Any] = {
        "name": function["name"],
        "description": function.get("description", ""),
        "parameters": function["parameters"],
    }
    grammar = function.get("grammar")
    if grammar is not None:
        wire_function["grammar"] = grammar
    return {"type": "function", "function": wire_function}


class OpenAISDK(BaseLLMSDK):
    def __init__(
        self,
        api_key: str,
        base_url: str | None = None,
        rate_limit_hook=None,
        provider_slug: str | None = None,
        default_headers: dict[str, str] | None = None,
    ):
        resolved_url = base_url or "https://api.openai.com/v1"
        if resolved_url.startswith("http://"):
            resolved_url = "https://" + resolved_url[7:]
        super().__init__(api_key, resolved_url)
        self._async_client: aiohttp.ClientSession | None = None
        self._rate_limit_hook = rate_limit_hook
        self._provider_slug = (provider_slug or "").lower() or None
        self._default_headers = default_headers

    @property
    def client(self) -> aiohttp.ClientSession:
        if self._async_client is None:
            assert self.base_url is not None
            # Auth headers are built per request (below), not on the session:
            # a provider hook may need to delete the default Bearer, and a
            # per-request header map can override but never remove a session
            # default. DeepAI wants ``Api-Key`` and no Bearer at all.
            self._async_client = aiohttp.ClientSession(
                base_url=f"{self.base_url.rstrip('/')}/",
                # ``sock_read`` is deliberately unset. A reasoning model can
                # think for minutes before its first byte, and a read timeout
                # there aborted the stream mid-turn: the turn looked like a
                # provider that had answered nothing. Stall detection lives in
                # the turn runner, which knows how long the model may be quiet.
                timeout=aiohttp.ClientTimeout(total=None, connect=30, sock_read=None),
            )
        return self._async_client

    def _base_headers(self) -> dict[str, str]:
        headers = {"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"}
        if self._default_headers:
            headers.update(self._default_headers)
        return headers

    def _request_headers(
        self, extra: dict[str, str] | None, drop: set[str] | None
    ) -> dict[str, str]:
        """The default auth headers, minus what a listener deleted, plus what it set."""
        headers = self._base_headers()
        for name in drop or ():
            for key in [k for k in headers if k.lower() == name.lower()]:
                del headers[key]
        if extra:
            headers.update(extra)
        return headers

    async def aclose(self) -> None:
        if self._async_client is not None:
            await self._async_client.close()
            self._async_client = None

    def _chat_completions_url(self) -> str:
        assert self.base_url is not None
        return f"{self.base_url.rstrip('/')}/chat/completions"

    def _build_kwargs(
        self, messages: list[Message], config: GenerationConfig, tools: list[dict] | None = None
    ) -> dict[str, Any]:
        openai_messages = self.convert_messages_to_dict(messages)
        model = (
            config.model.strip()
            if config.model and config.model.strip()
            else os.getenv("CTX_MODEL", "").strip() or _DEFAULT_MODEL
        )
        kwargs: dict[str, Any] = {"model": model, "messages": openai_messages}
        if config.temperature is not None and config.temperature != 0.7:
            kwargs["temperature"] = config.temperature
        if config.max_tokens is not None:
            kwargs["max_completion_tokens"] = config.max_tokens
        if config.top_p is not None:
            kwargs["top_p"] = config.top_p
        if config.frequency_penalty is not None and config.frequency_penalty != 0.0:
            kwargs["frequency_penalty"] = config.frequency_penalty
        if config.presence_penalty is not None and config.presence_penalty != 0.0:
            kwargs["presence_penalty"] = config.presence_penalty
        if config.stop_sequences:
            kwargs["stop"] = config.stop_sequences
        if tools:
            kwargs["tools"] = [_tool_param(t) for t in tools]
            if config.tool_choice is not None:
                kwargs["tool_choice"] = config.tool_choice
        self._apply_thinking_kwargs(kwargs, config)
        return kwargs

    def _apply_thinking_kwargs(self, kwargs: dict[str, Any], config: GenerationConfig) -> None:
        """Translate ``config.thinking_level`` into Chat Completions wire
        params via the shared resolver (:mod:`ctx.ai.thinking`).

        Every ``openai_compat`` provider in the catalog speaks the same
        Chat Completions wire, so ``reasoning_effort`` is a standard field
        they all understand — gating it on a slug allow-list left the level
        silently unsent on every gateway, which is the same as the level not
        working at all. The resolver already drops anything the transport
        cannot express (explicitly unsupported levels, Anthropic-only token
        budgets), so a level is sent only when it is actually sendable.

        Note we send *only* the standard ``reasoning_effort`` field: an
        earlier attempt used ``extra_body={'thinking': ...}``, a non-standard
        shape that some gateways accepted while the model ignored it.
        """
        kwargs.update(
            resolve_reasoning_params(
                OPENAI_COMPLETIONS, config.thinking_level, level_map=config.thinking_level_map
            )
        )

    @asynccontextmanager
    async def _post_stream(
        self, url: str, body: dict[str, Any], headers: dict[str, str]
    ) -> AsyncGenerator[aiohttp.ClientResponse, None]:
        # The response must stay open until the SSE iterator is exhausted, so
        # the `async with` lives in this context manager instead of a helper
        # that would close it before the caller starts consuming the stream.
        async with self.client.post(url, json=body, headers=headers) as resp:
            if not 200 <= resp.status < 300:
                text = await resp.text()
                delay = await _provider_retry_delay(self, resp.status, resp.headers, text)
                if delay is not None:
                    raise ProviderRetryableError(
                        f"OpenAI API error {resp.status}: {text[:_ERROR_BODY_LIMIT]}", delay
                    )
                raise RuntimeError(f"OpenAI API error {resp.status}: {text[:_ERROR_BODY_LIMIT]}")
            yield resp

    async def _stream_chunks(
        self, url: str, body: dict[str, Any], headers: dict[str, str]
    ) -> AsyncGenerator[dict[str, Any], None]:
        stack = AsyncExitStack()
        state = SSEState()
        try:
            resp = await self._open_stream(stack, url, body, headers)
            async for chunk in _openai_stream_chunks(iter_sse_json(resp, state), state=state):
                yield chunk
        except (GeneratorExit, asyncio.CancelledError):
            return
        finally:
            await stack.aclose()

    async def _open_stream(
        self, stack: AsyncExitStack, url: str, body: dict[str, Any], headers: dict[str, str]
    ) -> aiohttp.ClientResponse:
        """Open the streaming response, shedding optional params the provider rejects.

        Gateways disagree about which optional fields exist: ``stream_options``
        breaks Mistral and older Azure, ``max_completion_tokens`` breaks most
        OpenAI-compatible servers, ``reasoning_effort`` breaks anything that
        predates it. A 400 for one unknown key used to fail the entire turn
        before a single token arrived. Retrying happens only while nothing has
        been read, so no output is ever duplicated.
        """
        for attempt in range(_MAX_PARAM_FALLBACKS + 1):
            current = body
            tried: set[str] = set()

            async def _open(current: dict[str, Any] = current) -> aiohttp.ClientResponse:
                return await stack.enter_async_context(self._post_stream(url, current, headers))

            try:
                return await _retry_on_transient(_open)
            except RuntimeError as exc:
                downgraded = _downgrade_body(current, str(exc), tried)
                if downgraded is None or attempt == _MAX_PARAM_FALLBACKS:
                    raise
                body = downgraded
        raise RuntimeError("OpenAI API request could not be built for this provider")

    async def _request_completion(
        self, url: str, body: dict[str, Any], headers: dict[str, str]
    ) -> dict[str, Any]:
        for attempt in range(_MAX_PARAM_FALLBACKS + 1):
            current = body
            tried: set[str] = set()

            async def _do_generate(current: dict[str, Any] = current) -> dict[str, Any]:
                async with self.client.post(url, json=current, headers=headers) as resp:
                    if not 200 <= resp.status < 300:
                        text = await resp.text()
                        delay = await _provider_retry_delay(self, resp.status, resp.headers, text)
                        if delay is not None:
                            raise ProviderRetryableError(
                                f"OpenAI API error {resp.status}: {text[:_ERROR_BODY_LIMIT]}",
                                delay,
                            )
                        raise RuntimeError(
                            f"OpenAI API error {resp.status}: {text[:_ERROR_BODY_LIMIT]}"
                        )
                    data = await resp.json(content_type=None)
                if not isinstance(data, dict):
                    raise RuntimeError("OpenAI API returned a non-object JSON response")
                return data

            try:
                return await _retry_on_transient(_do_generate)
            except RuntimeError as exc:
                downgraded = _downgrade_body(current, str(exc), tried)
                if downgraded is None or attempt == _MAX_PARAM_FALLBACKS:
                    raise
                body = downgraded
        raise RuntimeError("OpenAI API request could not be built for this provider")

    async def generate(
        self, messages: list[Message], config: GenerationConfig, stream: bool = False
    ) -> GenerationResponse | AsyncGenerator:
        try:
            body = self._build_kwargs(messages, config)
            body["stream"] = stream
            if stream:
                body["stream_options"] = {"include_usage": True}
            dropped: set[str] = set()
            extra_headers, body = await prepare_request(
                provider=self._provider_slug or "openai", payload=body, drop=dropped
            )
            headers = self._request_headers(extra_headers, dropped)
            url = self._chat_completions_url()
            if stream:
                return self._stream_chunks(url, body, headers)

            completion = await self._request_completion(url, body, headers)
            choice = _first_choice(completion)
            msg = choice.get("message") or {}
            content = _text_of(msg.get("content"))
            reasoning = _text_of(
                msg.get("reasoning_content") or msg.get("reasoning") or msg.get("reasoning_text")
            )
            usage = completion.get("usage")
            usage_dict: dict[str, Any] | None = _normalize_usage(usage) if usage else None
            return GenerationResponse(
                content=content,
                model=completion.get("model") or "",
                finish_reason=choice.get("finish_reason"),
                usage=usage_dict,
                reasoning_content=reasoning,
            )
        except Exception as e:
            error_msg = str(e).lower()
            if "rate limit" in error_msg or "too many requests" in error_msg or "429" in error_msg:
                raise RuntimeError(f"Rate limit exceeded: {e!s}") from e
            raise RuntimeError(f"OpenAI generation failed: {e!s}") from e

    async def generate_with_tools(
        self,
        messages: list[Message],
        tools: list[dict],
        config: GenerationConfig,
        stream: bool = False,
    ) -> GenerationResponse | AsyncGenerator:
        try:
            body = self._build_kwargs(messages, config, tools)
            body["stream"] = stream
            if stream:
                body["stream_options"] = {"include_usage": True}
            dropped: set[str] = set()
            extra_headers, body = await prepare_request(
                provider=self._provider_slug or "openai", payload=body, drop=dropped
            )
            headers = self._request_headers(extra_headers, dropped)
            url = self._chat_completions_url()
            if stream:
                return self._stream_chunks(url, body, headers)

            completion = await self._request_completion(url, body, headers)
            choice = _first_choice(completion)
            msg = choice.get("message") or {}
            content = _text_of(msg.get("content"))
            reasoning = _text_of(
                msg.get("reasoning_content") or msg.get("reasoning") or msg.get("reasoning_text")
            )
            tool_calls = []
            for tc in msg.get("tool_calls") or []:
                fn = tc.get("function") or {}
                tool_calls.append(
                    ToolCall(
                        id=tc.get("id") or "",
                        name=fn.get("name") or "",
                        arguments=fn.get("arguments") or "",
                    )
                )
            usage = completion.get("usage")
            usage_dict2: dict[str, Any] | None = _normalize_usage(usage) if usage else None
            return GenerationResponse(
                content=content,
                model=completion.get("model") or "",
                finish_reason=choice.get("finish_reason"),
                tool_calls=tool_calls or None,
                usage=usage_dict2,
                reasoning_content=reasoning,
            )
        except Exception as e:
            error_msg = str(e).lower()
            if "rate limit" in error_msg or "too many requests" in error_msg or "429" in error_msg:
                raise RuntimeError(f"Rate limit exceeded: {e!s}") from e
            raise RuntimeError(f"OpenAI tool generation failed: {e!s}") from e

    def get_available_models(self) -> list[str]:
        return ["gpt-4o", "gpt-4o-mini", "gpt-4-turbo", "gpt-4", "gpt-3.5-turbo"]
