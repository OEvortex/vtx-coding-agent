"""OpenAI Chat Completions SDK using raw HTTP via aiohttp."""

from __future__ import annotations

import asyncio
import logging
import os
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from typing import Any

import aiohttp

from ctx.ai.provider_hooks import prepare_request
from ctx.ai.sdk._sse import SSEState, iter_sse_json
from ctx.ai.sdk.base import BaseLLMSDK, GenerationConfig, GenerationResponse, Message, ToolCall
from ctx.ai.thinking import OPENAI_COMPLETIONS, resolve_reasoning_params

logger = logging.getLogger(__name__)

_DEFAULT_MODEL = "gpt-4o"
_MAX_RETRIES = 3
_RETRY_BASE_DELAY = 1.0
_ERROR_BODY_LIMIT = 300


def _is_transient_error(e: Exception) -> bool:
    msg = str(e).lower()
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


async def _retry_on_transient(coro_factory, max_retries: int = _MAX_RETRIES) -> Any:
    last_error = None
    for attempt in range(max_retries):
        try:
            return await coro_factory()
        except Exception as e:
            last_error = e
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
    except Exception:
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


class StreamTruncatedError(RuntimeError):
    """The response body ended before the provider said it was finished.

    A cut stream used to look exactly like a completed one: the last delta was
    displayed, the connection closed, and the turn ended mid-sentence with no
    error anywhere. There is no way to tell the two apart from the chunks
    alone, so the transport records it and this is what gets raised — the
    caller turns it into a visible error instead of a half answer saved as a
    successful turn.
    """


async def _openai_stream_chunks(
    stream: AsyncIterator[dict[str, Any]], *, state: SSEState | None = None
) -> AsyncGenerator[dict[str, Any], None]:
    from ctx.ai.phase_parser import (
        INLINE_THINK_SIGNATURE,
        ResponseDelta,
        ResponseEnd,
        ResponseStart,
        ThinkDelta,
        ThinkEnd,
        ThinkingPhaseParser,
        ThinkStart,
    )

    # Per tool call: accumulated ToolCallArgumentsStream plus the identity the
    # provider has emitted so far. Stream state stays off any content block.
    tool_calls_acc: dict[int, dict[str, Any]] = {}
    phase_parser = ThinkingPhaseParser()
    think_emitted_len = 0
    finish_reason: str | None = None
    emitted = False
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
            elif delta.get("content"):
                for phase_event in phase_parser.feed(delta["content"]):
                    if isinstance(phase_event, ThinkStart):
                        pass
                    elif isinstance(phase_event, ThinkDelta):
                        think_emitted_len += len(phase_event.text)
                        yield {
                            "type": "reasoning",
                            "content": phase_event.text,
                            "signature": INLINE_THINK_SIGNATURE,
                        }
                    elif isinstance(phase_event, ThinkEnd):
                        remaining = phase_event.full_thinking[think_emitted_len:]
                        if remaining:
                            yield {
                                "type": "reasoning",
                                "content": remaining,
                                "signature": INLINE_THINK_SIGNATURE,
                            }
                        think_emitted_len = 0
                    elif isinstance(phase_event, ResponseStart):
                        pass
                    elif isinstance(phase_event, ResponseDelta):
                        emitted = True
                        yield {"type": "text", "content": phase_event.text}
                    elif isinstance(phase_event, ResponseEnd):
                        pass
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
        for phase_event in phase_parser.flush():
            if isinstance(phase_event, ThinkDelta):
                think_emitted_len += len(phase_event.text)
                yield {
                    "type": "reasoning",
                    "content": phase_event.text,
                    "signature": INLINE_THINK_SIGNATURE,
                }
            elif isinstance(phase_event, ThinkEnd):
                remaining = phase_event.full_thinking[think_emitted_len:]
                if remaining:
                    yield {
                        "type": "reasoning",
                        "content": remaining,
                        "signature": INLINE_THINK_SIGNATURE,
                    }
                think_emitted_len = 0
            elif isinstance(phase_event, ResponseDelta):
                emitted = True
                yield {"type": "text", "content": phase_event.text}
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
        elif state is not None and (emitted or state.incomplete_tail) and not state.done:
            # Nothing said the response was complete: no ``[DONE]``, no
            # ``finish_reason``, and the body ended in the middle of a line or
            # after content. That is a cut connection, not a finished answer.
            raise StreamTruncatedError(
                "the response was cut off mid-stream (no [DONE] and no "
                "finish_reason): the connection was most likely reset, "
                "or the provider closed it early"
            )
    except (GeneratorExit, asyncio.CancelledError):
        return
    finally:
        if hasattr(stream, "close"):
            try:
                from typing import cast as typing_cast

                await typing_cast(Any, stream).close()
            except BaseException:
                pass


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
                timeout=aiohttp.ClientTimeout(total=None, connect=30, sock_read=60),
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
                raise RuntimeError(f"OpenAI API error {resp.status}: {text[:_ERROR_BODY_LIMIT]}")
            yield resp

    async def _stream_chunks(
        self, url: str, body: dict[str, Any], headers: dict[str, str]
    ) -> AsyncGenerator[dict[str, Any], None]:
        stack = AsyncExitStack()
        state = SSEState()
        try:

            async def _open() -> aiohttp.ClientResponse:
                return await stack.enter_async_context(self._post_stream(url, body, headers))

            resp = await _retry_on_transient(_open)
            async for chunk in _openai_stream_chunks(iter_sse_json(resp, state), state=state):
                yield chunk
        except (GeneratorExit, asyncio.CancelledError):
            return
        finally:
            await stack.aclose()

    async def _request_completion(
        self, url: str, body: dict[str, Any], headers: dict[str, str]
    ) -> dict[str, Any]:
        async def _do_generate() -> dict[str, Any]:
            async with self.client.post(url, json=body, headers=headers) as resp:
                if not 200 <= resp.status < 300:
                    text = await resp.text()
                    raise RuntimeError(
                        f"OpenAI API error {resp.status}: {text[:_ERROR_BODY_LIMIT]}"
                    )
                data = await resp.json(content_type=None)
            if not isinstance(data, dict):
                raise RuntimeError("OpenAI API returned a non-object JSON response")
            return data

        return await _retry_on_transient(_do_generate)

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
            choice = completion["choices"][0]
            msg = choice["message"]
            content = msg.get("content") or ""
            reasoning = (
                msg.get("reasoning_content")
                or msg.get("reasoning")
                or msg.get("reasoning_text")
                or ""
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
            choice = completion["choices"][0]
            msg = choice["message"]
            content = msg.get("content") or ""
            reasoning = (
                msg.get("reasoning_content")
                or msg.get("reasoning")
                or msg.get("reasoning_text")
                or ""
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
