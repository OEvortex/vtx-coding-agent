"""Anthropic-native SDK. Direct HTTP via aiohttp."""

from __future__ import annotations

import asyncio
import copy
import json
import logging
import os
from collections.abc import AsyncGenerator
from contextlib import AsyncExitStack, asynccontextmanager
from typing import Any

import aiohttp

from ctx.ai.provider_hooks import prepare_request
from ctx.ai.sdk._sse import SSEState, StreamTruncatedError, iter_sse_json
from ctx.ai.sdk.base import BaseLLMSDK, GenerationConfig, GenerationResponse, Message, ToolCall
from ctx.ai.sdk.openai import _flatten_tool_schemas
from ctx.ai.thinking import ANTHROPIC_MESSAGES, resolve_reasoning_params

logger = logging.getLogger(__name__)

ANTHROPIC_API_ROOT = "https://api.anthropic.com"
ANTHROPIC_VERSION = "2023-06-01"
_RETRY_BASE_DELAY = 1.0
_MAX_RETRIES = 3
_DEFAULT_MAX_TOKENS = 16384
_ERROR_BODY_LIMIT = 300
_MAX_PARAM_FALLBACKS = 3

#: Roles that carry a tool result rather than user text.
_TOOL_RESULT_ROLES = frozenset({"tool", "function"})

#: (wire key, replacement key or None to drop it). Anthropic itself rejects
#: unknown keys outright, and the proxies in front of it disagree about which
#: optional fields they implement: dropping one rejected key and retrying beats
#: failing a whole turn before the model is even called.
_PARAM_FALLBACKS: tuple[tuple[str, str | None], ...] = (
    ("cache_control", None),
    ("output_config", None),
    ("thinking", None),
    ("tool_choice", None),
    ("stop_sequences", None),
    ("temperature", None),
    ("top_p", None),
)


class _AnthropicHTTPError(RuntimeError):
    """A non-2xx answer, carrying its status so retries can tell 429 and 5xx apart."""

    def __init__(self, status: int, body: str) -> None:
        super().__init__(f"Anthropic API error {status}: {body[:_ERROR_BODY_LIMIT]}")
        self.status = status


def _is_anthropic_api(base_url: str | None) -> bool:
    if not base_url:
        return True
    lower = base_url.lower()
    return "api.anthropic.com" in lower


def _is_transient(exc: Exception) -> bool:
    if isinstance(exc, _AnthropicHTTPError):
        return exc.status >= 500 or exc.status == 429
    if isinstance(exc, aiohttp.ClientResponseError):
        return exc.status >= 500 or exc.status == 429
    if isinstance(
        exc,
        (
            aiohttp.ClientConnectorError,
            asyncio.TimeoutError,
            aiohttp.ServerTimeoutError,
            aiohttp.ClientPayloadError,
            aiohttp.ClientOSError,
        ),
    ):
        return True
    msg = str(exc).lower()
    return any(
        s in msg
        for s in (
            "connection",
            "timeout",
            "timed out",
            "reset",
            "broken pipe",
            "network",
            "unavailable",
            "bad gateway",
            "overloaded",
        )
    )


def _downgrade_body(
    body: dict[str, Any], error_text: str, tried: set[str] | None = None
) -> dict[str, Any] | None:
    """A copy of ``body`` with the parameter the API rejected removed."""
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
                    "Anthropic rejected tool schema; retrying with flattened anyOf (%s)",
                    error_text[:160],
                )
                return new_body
    for key, replacement in _PARAM_FALLBACKS:
        if key not in body or key in tried:
            continue
        if key not in lowered and key.replace("_", " ") not in lowered:
            continue
        new_body = dict(body)
        value = new_body.pop(key)
        if replacement is not None:
            new_body.setdefault(replacement, value)
        tried.add(key)
        logger.warning("Anthropic rejected %r; retrying without it (%s)", key, error_text[:160])
        return new_body
    return None


def _text_of(content: Any) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(
            part.get("text", "") if isinstance(part, dict) else str(part) for part in content
        )
    return str(content)


def _content_to_anthropic(content: str | list[dict[str, Any]]) -> str | list[dict[str, Any]]:
    if isinstance(content, str):
        return content
    out: list[dict[str, Any]] = []
    for part in content:
        if not isinstance(part, dict):
            continue
        kind = part.get("type")
        if kind == "text":
            out.append({"type": "text", "text": part.get("text", "")})
        elif kind == "image_url":
            url = (part.get("image_url") or {}).get("url", "")
            if url.startswith("data:"):
                try:
                    header, b64 = url.split(",", 1)
                except ValueError:
                    continue
                media = header[len("data:") :].split(";", 1)[0]
                out.append(
                    {
                        "type": "image",
                        "source": {"type": "base64", "media_type": media, "data": b64},
                    }
                )
            elif url.startswith(("http://", "https://")):
                # Anthropic accepts remote images by URL; dropping them silently
                # made image follow-ups behave as if the image was never sent.
                out.append({"type": "image", "source": {"type": "url", "url": url}})
    return out


def _thinking_blocks(metadata: dict[str, Any] | None) -> list[dict[str, Any]]:
    """Replayed thinking blocks, which Anthropic requires verbatim when thinking is on."""
    out: list[dict[str, Any]] = []
    for tb in (metadata or {}).get("thinking_blocks") or []:
        if not isinstance(tb, dict):
            continue
        if tb.get("type") == "redacted_thinking":
            out.append({"type": "redacted_thinking", "data": tb.get("data", "")})
        elif tb.get("type") == "thinking":
            block: dict[str, Any] = {"type": "thinking", "thinking": tb.get("thinking", "")}
            sig = tb.get("signature")
            if sig:
                block["signature"] = sig
            out.append(block)
    return out


def _tool_use_blocks(metadata: dict[str, Any] | None) -> list[dict[str, Any]]:
    """The assistant's own ``tool_use`` blocks.

    These were missing entirely, which broke every tool round trip: the next
    request carried a ``tool_result`` for a ``tool_use_id`` that appeared
    nowhere in the conversation, and Anthropic answered 400 ("unexpected
    tool_use_id"). The assistant turn also lost the call it had made, so the
    model had no idea why it was being asked to continue — and stopped.
    """
    out: list[dict[str, Any]] = []
    for tc in (metadata or {}).get("tool_calls") or []:
        if not isinstance(tc, dict):
            continue
        fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
        name = fn.get("name") or tc.get("name") or ""
        raw = fn.get("arguments") if "arguments" in fn else tc.get("arguments")
        if isinstance(raw, str):
            try:
                args = json.loads(raw) if raw.strip() else {}
            except json.JSONDecodeError:
                logger.warning("Replaying tool call %r with unparsable arguments", name)
                args = {}
        elif isinstance(raw, dict):
            args = raw
        else:
            args = {}
        if not isinstance(args, dict):
            args = {}
        tool_id = tc.get("id") or ""
        if not name or not tool_id:
            continue
        out.append({"type": "tool_use", "id": tool_id, "name": name, "input": args})
    return out


def _messages_to_anthropic(messages: list[Message]) -> tuple[str | None, list[dict[str, Any]]]:
    system_parts: list[str] = []
    converted: list[dict[str, Any]] = []
    pending_tool_results: list[dict[str, Any]] = []

    def flush_tool_results() -> None:
        if pending_tool_results:
            converted.append({"role": "user", "content": list(pending_tool_results)})
            pending_tool_results.clear()

    for m in messages:
        role = (m.role or "").lower()
        if role == "system":
            text = _text_of(m.content)
            if text:
                system_parts.append(text)
            continue
        if role in _TOOL_RESULT_ROLES:
            # A tool result is a *user* turn in the Messages API, and it must
            # directly follow the assistant turn that made the call. The old
            # code required the previous converted message to already be a
            # user message, which is never true after an assistant tool call,
            # so every tool result was silently discarded.
            meta = m.metadata or {}
            block: dict[str, Any] = {
                "type": "tool_result",
                "tool_use_id": str(meta.get("tool_call_id") or ""),
                "content": _text_of(m.content),
            }
            if meta.get("is_error"):
                block["is_error"] = True
            pending_tool_results.append(block)
            continue
        flush_tool_results()
        if role not in ("user", "assistant"):
            continue
        if role == "assistant":
            blocks: list[dict[str, Any]] = []
            blocks.extend(_thinking_blocks(m.metadata))
            text = _text_of(m.content)
            if text:
                blocks.append({"type": "text", "text": text})
            blocks.extend(_tool_use_blocks(m.metadata))
            if not blocks:
                # An assistant turn with no content and no blocks is rejected by
                # the API ("all messages must have non-empty content"), which
                # used to fail the *next* request instead of this one.
                continue
            converted.append({"role": "assistant", "content": blocks})
            continue
        anthropic_content = _content_to_anthropic(m.content if m.content is not None else "")
        if not anthropic_content:
            continue
        converted.append({"role": "user", "content": anthropic_content})

    flush_tool_results()

    merged: list[dict[str, Any]] = []
    for msg in converted:
        if merged and merged[-1]["role"] == msg["role"]:
            prev = merged[-1]["content"]
            cur = msg["content"]
            if isinstance(prev, str):
                prev = [{"type": "text", "text": prev}] if prev else []
            if isinstance(cur, str):
                cur = [{"type": "text", "text": cur}] if cur else []
            merged[-1]["content"] = prev + cur
        else:
            merged.append(msg)
    # The first message must be a user turn (the system prompt has its own field).
    if merged and merged[0]["role"] != "user":
        merged.insert(0, {"role": "user", "content": [{"type": "text", "text": "(continue)"}]})
    system = "\n\n".join(system_parts) if system_parts else None
    return system, merged


def _tools_to_anthropic(tools: list[dict[str, Any]] | None) -> list[dict[str, Any]] | None:
    if not tools:
        return None
    out: list[dict[str, Any]] = []
    for t in tools:
        if t.get("type") == "function" and "function" in t:
            fn = t["function"]
            out.append(
                {
                    "name": fn.get("name", ""),
                    "description": fn.get("description", ""),
                    "input_schema": fn.get("parameters", {"type": "object", "properties": {}}),
                }
            )
        else:
            out.append(t)
    return out


def _normalize_anthropic_usage(usage: dict[str, Any]) -> dict[str, Any] | None:
    if not usage:
        return None
    usage_dict: dict[str, Any] = {
        "input_tokens": usage.get("input_tokens", 0) or 0,
        "output_tokens": usage.get("output_tokens", 0) or 0,
        "total_tokens": (usage.get("input_tokens", 0) or 0) + (usage.get("output_tokens", 0) or 0),
    }
    if usage.get("cache_creation_input_tokens"):
        usage_dict["cache_write_tokens"] = usage["cache_creation_input_tokens"]
    if usage.get("cache_read_input_tokens"):
        usage_dict["cache_read_tokens"] = usage["cache_read_input_tokens"]
    # Newer API nests cache_creation.ephemeral_*
    cc = usage.get("cache_creation") or {}
    if isinstance(cc, dict) and cc.get("ephemeral_1h_input_tokens"):
        usage_dict["cache_write_tokens"] = cc["ephemeral_1h_input_tokens"]
    return usage_dict


def _parse_anthropic_response(data: dict[str, Any], model: str) -> GenerationResponse:
    content = data.get("content") or []
    if not isinstance(content, list):
        content = []
    text_parts: list[str] = []
    tool_calls: list[ToolCall] = []
    thinking_parts: list[str] = []
    for block in content:
        if not isinstance(block, dict):
            continue
        kind = block.get("type")
        if kind == "text":
            text_parts.append(block.get("text", ""))
        elif kind == "tool_use":
            tool_calls.append(
                ToolCall(
                    id=block.get("id", ""),
                    name=block.get("name", ""),
                    arguments=json.dumps(block.get("input", {})),
                )
            )
        elif kind == "thinking":
            thinking_parts.append(block.get("thinking", ""))
        elif kind == "redacted_thinking":
            thinking_parts.append("[Reasoning redacted]")
    return GenerationResponse(
        content="\n".join(text_parts),
        model=model,
        finish_reason=data.get("stop_reason"),
        tool_calls=tool_calls or None,
        usage=_normalize_anthropic_usage(data.get("usage") or {}),
        reasoning_content="\n".join(thinking_parts),
    )


class AnthropicSDK(BaseLLMSDK):
    def __init__(self, api_key: str, base_url: str | None = None, **_: Any):
        url: str = base_url or ANTHROPIC_API_ROOT
        super().__init__(api_key, url)
        self._client: aiohttp.ClientSession | None = None

    @property
    def client(self) -> aiohttp.ClientSession:  # pyright: ignore[reportIncompatibleMethodOverride]
        if self._client is None:
            assert self.base_url is not None
            self._client = aiohttp.ClientSession(
                base_url=self.base_url,
                # ``sock_read`` stays unset: extended thinking can leave the
                # socket quiet for minutes and a read timeout there cut the
                # answer in half. The turn runner owns stall detection.
                timeout=aiohttp.ClientTimeout(total=None, connect=60, sock_read=None),
                headers={
                    "x-api-key": self.api_key,
                    "anthropic-version": ANTHROPIC_VERSION,
                    "content-type": "application/json",
                },
            )
        return self._client

    def _resolve_model(self, config: GenerationConfig) -> str:
        model = (config.model or "").strip() or os.getenv("CTX_MODEL", "").strip()
        if model:
            return model
        return "claude-3-5-sonnet-latest"

    def _build_payload(
        self,
        messages: list[Message],
        config: GenerationConfig,
        tools: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        system, converted = _messages_to_anthropic(messages)
        model = self._resolve_model(config)
        max_tokens = config.max_tokens if config.max_tokens is not None else _DEFAULT_MAX_TOKENS
        payload: dict[str, Any] = {"model": model, "max_tokens": max_tokens, "messages": converted}
        # System as block with cache_control — only for official API
        if system:
            if _is_anthropic_api(self.base_url):
                payload["system"] = [
                    {"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}
                ]
            else:
                payload["system"] = system
        # Suppress temperature/top_p when thinking is enabled — Opus 4.7+ rejects
        # temperature != 1 and top_p/top_k with 400 (per docs).
        #
        # ``max_tokens`` is the *resolved* value: passing ``config.max_tokens``
        # (often ``None``) meant the thinking budget was never clamped against
        # the max_tokens actually sent, so a large level pushed
        # budget_tokens >= max_tokens and the API rejected the request outright.
        thinking_params = resolve_reasoning_params(
            ANTHROPIC_MESSAGES,
            config.thinking_level,
            level_map=config.thinking_level_map,
            max_tokens=max_tokens,
        )
        has_thinking = bool(thinking_params.get("thinking"))
        if not has_thinking:
            if config.temperature is not None:
                payload["temperature"] = config.temperature
            if config.top_p is not None:
                payload["top_p"] = config.top_p
        if config.stop_sequences:
            payload["stop_sequences"] = config.stop_sequences
        anthropic_tools = _tools_to_anthropic(tools)
        if anthropic_tools:
            # Place cache_control on the last tool definition
            if _is_anthropic_api(self.base_url) and anthropic_tools:
                anthropic_tools[-1] = {
                    **anthropic_tools[-1],
                    "cache_control": {"type": "ephemeral"},
                }
            payload["tools"] = anthropic_tools
            tc = config.tool_choice
            if isinstance(tc, str) and tc in ("auto", "any", "none"):
                payload["tool_choice"] = {"type": tc}
            elif isinstance(tc, dict):
                payload["tool_choice"] = tc
        # Cache the last user message's last content block
        if _is_anthropic_api(self.base_url) and payload["messages"]:
            last_msg = payload["messages"][-1]
            content = last_msg.get("content")
            if isinstance(content, list) and content:
                last_block = content[-1]
                if isinstance(last_block, dict) and "cache_control" not in last_block:
                    last_block["cache_control"] = {"type": "ephemeral"}
        # Apply thinking last so it can override max_tokens-derived budget
        payload.update(thinking_params)
        return payload

    async def _retry(self, factory) -> Any:
        last_exc: Exception | None = None
        for attempt in range(_MAX_RETRIES):
            try:
                return await factory()
            except Exception as exc:
                last_exc = exc
                if not _is_transient(exc) or attempt == _MAX_RETRIES - 1:
                    raise
                delay = _RETRY_BASE_DELAY * (2**attempt)
                logger.warning(
                    "Anthropic transient error (attempt %d/%d), retrying in %.1fs: %s",
                    attempt + 1,
                    _MAX_RETRIES,
                    delay,
                    str(exc)[:200],
                )
                await asyncio.sleep(delay)
        if last_exc is not None:
            raise last_exc
        raise RuntimeError("unreachable")

    @asynccontextmanager
    async def _post_stream(
        self, payload: dict[str, Any], headers: dict[str, str] | None
    ) -> AsyncGenerator[aiohttp.ClientResponse, None]:
        """Open ``/v1/messages`` and keep the body open for the SSE iterator."""
        async with self.client.post("/v1/messages", json=payload, headers=headers or None) as resp:
            if resp.status >= 400:
                body = (await resp.read()).decode("utf-8", errors="replace")
                raise _AnthropicHTTPError(resp.status, body)
            yield resp

    async def generate(
        self, messages: list[Message], config: GenerationConfig, stream: bool = False
    ) -> GenerationResponse | AsyncGenerator:
        if stream:
            return self._generate_stream(messages, config)
        return await self._generate_blocking(messages, config)

    async def _generate_blocking(
        self,
        messages: list[Message],
        config: GenerationConfig,
        tools: list[dict[str, Any]] | None = None,
    ) -> GenerationResponse:
        payload = self._build_payload(messages, config, tools)
        extra_headers, payload = await prepare_request(provider="anthropic", payload=payload)
        model = payload["model"]
        for attempt in range(_MAX_PARAM_FALLBACKS + 1):
            current = payload
            tried: set[str] = set()

            async def _do(current: dict[str, Any] = current) -> dict[str, Any]:
                async with self.client.post(
                    "/v1/messages", json=current, headers=extra_headers or None
                ) as resp:
                    if resp.status >= 400:
                        body = (await resp.read()).decode("utf-8", errors="replace")
                        raise _AnthropicHTTPError(resp.status, body)
                    # content_type=None: proxies in front of the API often
                    # answer ``text/plain`` and the strict check raised
                    # ContentTypeError on an otherwise valid body.
                    data = await resp.json(content_type=None)
                if not isinstance(data, dict):
                    raise RuntimeError("Anthropic returned a non-object JSON response")
                return data

            try:
                data = await self._retry(_do)
                return _parse_anthropic_response(data, model)
            except RuntimeError as exc:
                downgraded = _downgrade_body(current, str(exc), tried)
                if downgraded is None or attempt == _MAX_PARAM_FALLBACKS:
                    raise
                payload = downgraded
        raise RuntimeError("Anthropic request could not be built for this provider")

    async def _generate_stream(
        self,
        messages: list[Message],
        config: GenerationConfig,
        tools: list[dict[str, Any]] | None = None,
    ) -> AsyncGenerator[dict[str, Any], None]:
        payload = self._build_payload(messages, config, tools)
        payload["stream"] = True
        extra_headers, payload = await prepare_request(provider="anthropic", payload=payload)
        stack = AsyncExitStack()
        state = SSEState()
        terminal = False
        try:
            resp = await self._open_stream(stack, payload, extra_headers)
            async for event in iter_sse_json(resp, state):
                event_type = event.get("type") or ""
                if event_type == "message_stop":
                    terminal = True
                elif event_type == "message_delta" and (event.get("delta") or {}).get(
                    "stop_reason"
                ):
                    # ``message_delta`` carries the stop reason; a stream cut
                    # between it and ``message_stop`` still finished cleanly.
                    terminal = True
                elif event_type == "error":
                    error = event.get("error") or {}
                    if isinstance(error, dict):
                        detail = error.get("message") or error.get("type") or str(error)
                    else:
                        detail = str(error)
                    # Was silently dropped, so an overloaded / policy error
                    # mid-stream arrived as a normal end of the answer.
                    raise RuntimeError(f"Anthropic stream error: {detail}")
                yield event
            if not terminal and state.events:
                raise StreamTruncatedError(
                    "the Anthropic stream ended without message_stop: the "
                    "connection was most likely reset, or the provider closed it early"
                )
        except (GeneratorExit, asyncio.CancelledError):
            return
        except (aiohttp.ClientError, TimeoutError, ConnectionError) as exc:
            if state.events:
                raise StreamTruncatedError(
                    f"the connection dropped mid-stream: {type(exc).__name__}: {exc}"
                ) from exc
            raise
        finally:
            await stack.aclose()

    async def _open_stream(
        self, stack: AsyncExitStack, payload: dict[str, Any], headers: dict[str, str] | None
    ) -> aiohttp.ClientResponse:
        for attempt in range(_MAX_PARAM_FALLBACKS + 1):
            current = payload
            tried: set[str] = set()

            async def _open(current: dict[str, Any] = current) -> aiohttp.ClientResponse:
                return await stack.enter_async_context(self._post_stream(current, headers))

            try:
                return await self._retry(_open)
            except RuntimeError as exc:
                downgraded = _downgrade_body(current, str(exc), tried)
                if downgraded is None or attempt == _MAX_PARAM_FALLBACKS:
                    raise
                payload = downgraded
        raise RuntimeError("Anthropic request could not be built for this provider")

    async def generate_with_tools(
        self,
        messages: list[Message],
        tools: list[dict],
        config: GenerationConfig,
        stream: bool = False,
    ) -> GenerationResponse | AsyncGenerator:
        if stream:
            return self._generate_stream(messages, config, tools=tools)
        return await self._generate_blocking(messages, config, tools=tools)

    def get_available_models(self) -> list[str]:
        return ["claude-3-5-sonnet-latest", "claude-3-5-haiku-latest", "claude-3-opus-latest"]

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.close()
            self._client = None
