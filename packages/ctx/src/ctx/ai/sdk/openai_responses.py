"""OpenAI Responses API adapter.

Transported through **raw aiohttp** against ``POST {base_url}/responses``,
adapted to ctx's chunk vocabulary:

- conversation history lowers to ``input`` items: ``{role: system}``,
  user/assistant ``message`` items, ``function_call`` items for assistant
  tool calls, and ``function_call_output`` items keyed by ``call_id``
- system prompts ride as input items (the schema keeps them inline)
- tools are flattened ``{"type": "function", name, description,
  parameters}``
- reasoning effort resolves through the shared per-model map:
  clamp the requested level against the model's supported levels, look
  up ``thinking_level_map[level] ?? level``, and emit ``reasoning:
  {effort: ...}`` only when the model reasons and the level isn't "off"
- ``store: false`` by default (stateless sessions)
- streaming reads the SSE body incrementally via ``_sse.iter_sse_json``;
  plain event dicts are dispatched through the stream state machine:
  ``output_text.delta``, ``reasoning_*_delta``,
  ``function_call_arguments.delta/.done``, ``output_item.done``
  (function_call -> tool_calls chunk), ``response.completed/incomplete``
  (usage + finish reason), ``response.failed``/``error``
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
from collections.abc import AsyncGenerator
from typing import Any

import aiohttp

from ctx.ai.provider_hooks import ProviderRetryableError, before_provider_retry, prepare_request
from ctx.ai.sdk._sse import SSEState, StreamTruncatedError, iter_sse_json
from ctx.ai.sdk.base import BaseLLMSDK, GenerationConfig, GenerationResponse, Message, ToolCall
from ctx.ai.sdk.openai import _downgrade_body, _retry_on_transient
from ctx.ai.thinking import clamp_thinking_level, get_supported_thinking_levels, is_budget_level

logger = logging.getLogger(__name__)

_DEFAULT_MODEL = "gpt-5"
_MAX_PARAM_FALLBACKS = 3

#: (wire key, replacement or None). Gateways in front of the Responses API are
#: far from uniform, and a single rejected optional field used to fail the whole
#: turn before the model was ever called.
_PARAM_FALLBACKS: tuple[tuple[str, str | None], ...] = (
    ("include", None),
    ("store", None),
    ("truncation", None),
    ("text", None),
    ("reasoning", None),
    ("parallel_tool_calls", None),
    ("prompt_cache_key", None),
)


class OpenAIResponsesSDK(BaseLLMSDK):
    def __init__(
        self,
        api_key: str,
        base_url: str | None = None,
        provider_slug: str | None = None,
        default_headers: dict[str, str] | None = None,
    ):
        resolved = base_url or "https://api.openai.com/v1"
        super().__init__(api_key=api_key, base_url=resolved)
        self._client: aiohttp.ClientSession | None = None
        self._provider_slug = (provider_slug or "").lower() or None
        # Provider-declared headers (e.g. a gateway's required banner), applied
        # to every request just like the Chat Completions transport does.
        self._default_headers = dict(default_headers or {})

    @property
    def client(self) -> aiohttp.ClientSession:
        if self._client is None:
            assert self.base_url is not None
            # No default headers on the session: they cannot be removed by a
            # per-request map (aiohttp merges, request values only override
            # same-name session values). Every request therefore carries the
            # full header set built by ``_request_headers``, which lets a
            # ``before_provider_headers`` listener drop the bearer (DeepAI
            # authenticates with ``Api-Key`` and rejects the bearer).
            self._client = aiohttp.ClientSession(
                base_url=f"{self.base_url.rstrip('/')}/",
                # ``sock_read`` is deliberately unset: a reasoning model can be
                # silent for minutes before its first byte and a read timeout
                # there aborted the stream mid-turn. Stall detection lives in
                # the turn runner, which knows how long the model may be quiet.
                timeout=aiohttp.ClientTimeout(total=None, connect=30, sock_read=None),
            )
        return self._client

    def _base_headers(self) -> dict[str, str]:
        headers = {"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"}
        if self._default_headers:
            headers.update(self._default_headers)
        return headers

    def _request_headers(
        self, extra: dict[str, str] | None, drop: set[str] | None
    ) -> dict[str, str]:
        """The default headers, minus what a listener deleted, plus what it set."""
        headers = self._base_headers()
        for name in drop or ():
            for key in [k for k in headers if k.lower() == name.lower()]:
                del headers[key]
        if extra:
            headers.update(extra)
        return headers

    def _endpoint(self, path: str) -> str:
        """Build an absolute endpoint URL.

        aiohttp's yarl join drops a ``/v1``-style prefix when the path starts
        with ``/``, so always POST to the full URL instead of a relative one.
        """
        assert self.base_url is not None
        return f"{self.base_url.rstrip('/')}/{path.lstrip('/')}"

    @staticmethod
    def _http_request_args(
        payload: dict[str, Any], extra_headers: dict[str, str] | None = None
    ) -> tuple[dict[str, Any], dict[str, str] | None]:
        """Move SDK-only keys out of the JSON body into HTTP headers.

        ``prepare_request`` listeners (and older call sites) may leave an
        ``extra_headers`` mapping on the payload; the Responses wire format
        has no such field, so merge it into the request headers instead.
        """
        body = dict(payload)
        headers = dict(extra_headers or {})
        sdk_headers = body.pop("extra_headers", None)
        if isinstance(sdk_headers, dict):
            for key, value in sdk_headers.items():
                if value is not None:
                    headers[str(key)] = str(value)
        return body, headers or None

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.close()
            self._client = None

    # ------------------------------------------------------------------
    # Request lowering (payload building)
    # ------------------------------------------------------------------

    def _resolve_effort(self, config: GenerationConfig) -> str | None:
        """Clamp the level to the model's supported set, then map
        it through ``thinking_level_map``.

        ``off``/``none`` are checked before clamping on purpose: a model whose
        ``thinking_level_map`` marks ``off`` unsupported would otherwise have it
        clamped *up* to the nearest real effort, silently switching reasoning
        back on for a caller that explicitly asked for none.

        A catalog-verified ``none`` effort is returned as the string ``"none"``
        rather than ``None``: the Responses API accepts it as an explicit
        "do not reason" signal, whereas omitting ``reasoning`` leaves the model
        on its own default (i.e. still thinking). ``None`` therefore means
        "send no reasoning parameter".
        """
        level = config.thinking_level
        if not level:
            return None
        if level in ("none", "off"):
            mapped_off = (config.thinking_level_map or {}).get("off")
            if isinstance(mapped_off, str) and not is_budget_level(mapped_off):
                return mapped_off
            return None
        supported = get_supported_thinking_levels(
            reasoning=True, thinking_level_map=config.thinking_level_map
        )
        clamped = clamp_thinking_level(level, supported)
        if clamped == "off":
            return None
        mapped = (config.thinking_level_map or {}).get(clamped)
        return mapped if isinstance(mapped, str) and not is_budget_level(mapped) else clamped

    def _build_payload(
        self, messages: list[Message], config: GenerationConfig, tools: list[dict] | None = None
    ) -> dict[str, Any]:
        input_items: list[dict[str, Any]] = []
        for msg in messages:
            metadata = msg.metadata or {}
            role = msg.role
            # Replay encrypted reasoning items first (stateless store:false).
            # They arrive as serialized JSON in metadata["reasoning_items"] (see
            # _stream_step / provider ThinkPart round-trip).
            if role == "assistant" and metadata.get("reasoning_items"):
                for item_json in metadata["reasoning_items"]:
                    try:
                        item = json.loads(item_json) if isinstance(item_json, str) else item_json
                    except Exception:  # noqa: BLE001
                        logger.debug("reasoning item replay parse failed", exc_info=True)
                        continue
                    if isinstance(item, dict) and item.get("type") == "reasoning":
                        input_items.append(item)
            tool_calls = metadata.get("tool_calls")
            if role == "assistant" and tool_calls:
                if msg.content:
                    input_items.append(
                        {
                            "role": "assistant",
                            "content": [{"type": "output_text", "text": msg.content}],
                        }
                    )
                for tc in tool_calls:
                    # Metadata carries the OpenAI Chat shape
                    # {id, type: "function", function: {name, arguments}}.
                    fn = tc.get("function", {})
                    input_items.append(
                        {
                            "type": "function_call",
                            "call_id": tc.get("id", ""),
                            "name": fn.get("name", ""),
                            "arguments": fn.get("arguments", "{}"),
                        }
                    )
                continue
            if role == "tool":
                input_items.append(
                    {
                        "type": "function_call_output",
                        "call_id": metadata.get("tool_call_id", ""),
                        "output": msg.content,
                    }
                )
                continue
            if role == "system":
                input_items.append({"role": "system", "content": msg.content})
                continue
            # For plain assistant messages that already replayed reasoning_items,
            # avoid double-adding empty content when the turn was reasoning-only.
            if role == "assistant" and metadata.get("reasoning_items") and not msg.content:
                continue
            if msg.image_parts:
                # Responses wants typed content parts; a bare string would drop
                # the images without any error (the model then claims none was
                # attached).
                parts: list[dict[str, Any]] = []
                if msg.content:
                    parts.append({"type": "input_text", "text": msg.content})
                for image_url in msg.image_parts:
                    parts.append({"type": "input_image", "image_url": image_url})
                input_items.append({"role": role, "content": parts})
                continue
            input_items.append(
                {"role": "user" if role == "user" else "assistant", "content": msg.content}
            )

        model = (
            (config.model or "").strip() or os.getenv("CTX_MODEL", "").strip() or _DEFAULT_MODEL
        )
        payload: dict[str, Any] = {
            "model": model,
            "input": input_items,
            "stream": True,
            "store": False,
        }

        effort = self._resolve_effort(config)
        if effort is not None:
            payload["reasoning"] = {"effort": effort}
            if self._provider_slug == "codex":
                # The codex backend only emits reasoning_summary_* events when
                # a summary mode is requested; effort alone yields none.
                payload["reasoning"]["summary"] = "detailed"
            # Include encrypted reasoning so stateless turns can replay it
            # (store:false already default; encrypted_content populated by default
            # on ZDR/store:false per docs, but include keeps compat with older APIs).
            # Skipped for providers that only proxy the endpoint loosely
            # (DeepAI) — an unknown top-level parameter is a 400 there.
            if self._provider_slug != "deepai":
                payload["include"] = ["reasoning.encrypted_content"]

        if config.max_tokens and self._provider_slug != "codex":
            payload["max_output_tokens"] = config.max_tokens
        # Temperature rides the wire only when explicitly set (0.7 is the
        # unset default, same convention as the Chat Completions transport);
        # reasoning models reject it otherwise.
        if config.temperature is not None and config.temperature != 0.7:
            payload["temperature"] = config.temperature
        if tools:
            payload["tools"] = [
                {
                    "type": "function",
                    "name": t["function"]["name"],
                    "description": t["function"].get("description", ""),
                    "parameters": t["function"].get("parameters", {}),
                }
                for t in tools
            ]
            if config.tool_choice is not None:
                payload["tool_choice"] = config.tool_choice
        return payload

    # ------------------------------------------------------------------
    # Stream state machine (event dispatch)
    # ------------------------------------------------------------------

    @staticmethod
    def _new_stream_state() -> dict[str, Any]:
        return {
            # item_id -> {"call_id", "name", "index", "args", "started"}
            "calls": {},
            "tool_count": 0,
            "has_function_call": False,
            "usage": None,
            "finish_reason": None,
            # Number of reasoning summary parts seen, so the part separator only
            # appears between parts instead of in front of the first one.
            "summary_parts": 0,
        }

    def _open_tool_call(
        self, state: dict[str, Any], item_id: str, item: dict[str, Any]
    ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        """Register a function_call item and return (call, chunks to emit).

        Emits a ``tool_call_start`` chunk; any arguments already present on the
        item are fed through the arguments stream and emitted as a delta so the
        raw-text accumulator downstream stays consistent.
        """
        from ctx.ai.streaming_json import ToolCallArgumentsStream

        call = {
            "call_id": item.get("call_id", ""),
            "name": item.get("name", ""),
            "index": state["tool_count"],
            "args": ToolCallArgumentsStream(),
            "started": False,
        }
        state["tool_count"] += 1
        state["calls"][item_id] = call
        # The delta events address the item by ``item_id``, while ``output_item``
        # events may carry only the index. Registering both keys keeps the
        # argument stream attached whichever spelling arrives first.
        if item.get("id"):
            state["calls"].setdefault(str(item["id"]), call)
        state["has_function_call"] = True
        chunks = [
            {
                "type": "tool_call_start",
                "index": call["index"],
                "id": call["call_id"],
                "name": call["name"],
            }
        ]
        call["started"] = True
        initial = item.get("arguments") or ""
        if initial:
            partial = call["args"].append(initial)
            chunks.append(
                {
                    "type": "tool_call_delta",
                    "index": call["index"],
                    "arguments_delta": initial,
                    "partial_arguments": partial,
                    "id": call["call_id"],
                    "name": call["name"],
                }
            )
        return call, chunks

    def _stream_step(self, state: dict[str, Any], event: dict[str, Any]) -> list[dict[str, Any]]:
        """Handle one SSE event; returns chunks to yield (may be empty)."""
        etype = event.get("type", "")
        chunks: list[dict[str, Any]] = []

        if etype in ("response.output_text.delta", "response.refusal.delta"):
            if event.get("delta"):
                chunks.append({"type": "text", "content": event["delta"]})

        elif etype in (
            "response.reasoning_text.delta",
            "response.reasoning_summary.delta",
            "response.reasoning_summary_text.delta",
        ):
            delta = event.get("delta") or event.get("text") or ""
            if delta:
                state["summary_parts"] = state.get("summary_parts", 0) + 1
                chunks.append({"type": "reasoning", "content": delta})

        elif etype == "response.output_item.added":
            item = event.get("item") or {}
            if item.get("type") == "function_call":
                item_id = item.get("id") or f"idx-{event.get('output_index', 0)}"
                _call, open_chunks = self._open_tool_call(state, item_id, item)
                state["calls"].setdefault(f"idx-{event.get('output_index', 0)}", _call)
                chunks.extend(open_chunks)

        elif etype == "response.function_call_arguments.delta":
            item_id = event.get("item_id") or f"idx-{event.get('output_index', 0)}"
            call = state["calls"].get(item_id)
            if call is None and event.get("delta"):
                # A delta for an item we never saw announced used to be dropped,
                # which lost argument text and left the tool call truncated.
                call, open_chunks = self._open_tool_call(
                    state, item_id, {"id": item_id, "name": event.get("name", "")}
                )
                chunks.extend(open_chunks)
            if call is not None and event.get("delta"):
                partial = call["args"].append(event["delta"])
                chunks.append(
                    {
                        "type": "tool_call_delta",
                        "index": call["index"],
                        "arguments_delta": event["delta"],
                        "partial_arguments": partial,
                        "id": call["call_id"],
                        "name": call["name"],
                    }
                )

        elif etype == "response.function_call_arguments.done":
            item_id = event.get("item_id")
            call = state["calls"].get(item_id)
            if call is not None and event.get("arguments") is not None:
                # The done event carries the complete text; replace() returns
                # only the missing suffix as a delta when it continues ours.
                replaced_delta, partial = call["args"].replace(event["arguments"])
                if replaced_delta:
                    chunks.append(
                        {
                            "type": "tool_call_delta",
                            "index": call["index"],
                            "arguments_delta": replaced_delta,
                            "partial_arguments": partial,
                            "id": call["call_id"],
                            "name": call["name"],
                        }
                    )

        elif etype == "response.reasoning_summary_part.done":
            # Separator between summary parts — only once a part was actually
            # sent, otherwise the block opened with stray blank lines.
            if state.get("summary_parts"):
                chunks.append({"type": "reasoning", "content": "\n\n"})

        elif etype == "response.output_item.done":
            item = event.get("item") or {}
            if item.get("type") == "function_call":
                item_id = item.get("id") or f"idx-{event.get('output_index', 0)}"
                call = state["calls"].get(item_id)
                if call is None:
                    # output_item.done without a prior added: open the call so
                    # the start/delta/end sequence stays complete.
                    call, open_chunks = self._open_tool_call(state, item_id, item)
                    chunks.extend(open_chunks)
                else:
                    call["call_id"] = call["call_id"] or item.get("call_id", "")
                    call["name"] = call["name"] or item.get("name", "")
                if item.get("arguments"):
                    call["args"].replace(item["arguments"])
                parsed = call["args"].finish()
                chunks.append(
                    {
                        "type": "tool_call_end",
                        "index": call["index"],
                        "arguments": parsed.arguments,
                        "arguments_error": parsed.arguments_error,
                    }
                )
            elif item.get("type") == "reasoning":
                # Preserve full reasoning item for stateless replay (encrypted_content)
                with contextlib.suppress(Exception):
                    chunks.append({"type": "reasoning_item", "item": json.dumps(item)})

        elif etype in ("response.completed", "response.incomplete"):
            resp_obj = event.get("response") or {}
            usage = resp_obj.get("usage") or {}
            # input_tokens already includes the cached prefix, same as
            # chat/completions prompt_tokens; peel it off so the cache counts
            # stay siblings of input instead of being counted twice downstream.
            itd = usage.get("input_tokens_details") or {}
            otd = usage.get("output_tokens_details") or {}
            prompt = max(usage.get("input_tokens", 0) - (itd.get("cached_tokens") or 0), 0)
            usage_dict: dict[str, Any] = {
                "prompt_tokens": prompt,
                "completion_tokens": usage.get("output_tokens", 0),
                "total_tokens": usage.get(
                    "total_tokens", usage.get("input_tokens", 0) + usage.get("output_tokens", 0)
                ),
            }
            if itd.get("cached_tokens"):
                usage_dict["cached_tokens"] = itd["cached_tokens"]
            if otd.get("reasoning_tokens"):
                usage_dict["reasoning_tokens"] = otd["reasoning_tokens"]
            state["usage"] = usage_dict
            status = resp_obj.get("status", "completed")
            incomplete_reason = (
                resp_obj.get("incomplete_details", {}).get("reason")
                if status == "incomplete"
                else None
            )
            if status == "incomplete":
                # Only max_output_tokens maps to length; everything else stopped
                # the answer for a reason the user has to see.
                if incomplete_reason == "max_output_tokens":
                    state["finish_reason"] = "length"
                else:
                    details = resp_obj.get("incomplete_details") or {}
                    raise RuntimeError(
                        f"OpenAI Responses stopped early: {details.get('reason') or 'incomplete'}"
                    )
            else:
                state["finish_reason"] = "tool_calls" if state["has_function_call"] else "stop"
            # Terminal chunks are emitted in-step.
            if state["usage"]:
                chunks.append({"type": "usage", "usage": state["usage"]})
            chunks.append({"type": "finish_reason", "finish_reason": state["finish_reason"]})

        elif etype == "response.failed":
            err = (event.get("response") or {}).get("error") or {}
            raise RuntimeError(f"OpenAI Responses failed: {err.get('message', 'unknown error')}")

        elif etype == "error":
            # Official SDK's ResponseErrorEvent carries a top-level message.
            err = event.get("error") or {}
            msg = event.get("message") or err.get("message", "unknown")
            raise RuntimeError(f"OpenAI Responses stream error: {msg}")

        return chunks

    # ------------------------------------------------------------------
    # BaseLLMSDK interface
    # ------------------------------------------------------------------

    async def generate(
        self, messages: list[Message], config: GenerationConfig, stream: bool = False
    ) -> GenerationResponse | AsyncGenerator:
        if stream:
            return self._generate_stream(messages, config, tools=None)
        return await self._generate_blocking(messages, config, tools=None)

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

    async def _generate_blocking(
        self, messages: list[Message], config: GenerationConfig, tools: list[dict] | None
    ) -> GenerationResponse:
        payload = self._build_payload(messages, config, tools)
        payload.pop("stream", None)
        dropped: set[str] = set()
        extra_headers, payload = await prepare_request(
            provider=self._provider_slug or "openai", payload=payload, drop=dropped
        )
        body, sdk_headers = self._http_request_args(payload, extra_headers)
        request_kwargs: dict[str, Any] = {
            "json": body,
            "headers": self._request_headers(sdk_headers, dropped),
        }

        async def _post() -> dict[str, Any]:
            async with self.client.post(self._endpoint("responses"), **request_kwargs) as resp:
                if resp.status >= 400:
                    error_body = await resp.text()
                    delay = await before_provider_retry(
                        provider=self._provider_slug or "openai",
                        status=resp.status,
                        headers=resp.headers,
                        body=error_body,
                    )
                    if delay is not None:
                        raise ProviderRetryableError(
                            f"OpenAI Responses API error {resp.status}: {error_body[:300]}", delay
                        )
                    raise RuntimeError(
                        f"OpenAI Responses API error {resp.status}: {error_body[:300]}"
                    )
                return await resp.json(content_type=None)

        data = await _retry_on_transient(_post)

        content = ""
        reasoning = ""
        tool_calls: list[ToolCall] = []
        for item in data.get("output", []):
            item_type = item.get("type")
            if item_type == "message":
                for part in item.get("content", []):
                    if part.get("type") == "output_text":
                        content += part.get("text", "")
            elif item_type == "reasoning":
                for part in item.get("summary", []):
                    if part.get("type") == "summary_text":
                        reasoning += part.get("text", "")
            elif item_type == "function_call":
                tool_calls.append(
                    ToolCall(
                        id=item.get("call_id", ""),
                        name=item.get("name", ""),
                        arguments=item.get("arguments", "{}"),
                    )
                )

        usage = data.get("usage") or {}
        return GenerationResponse(
            content=content,
            model=data.get("model", payload["model"]),
            finish_reason="tool_calls" if tool_calls else "stop",
            usage={
                "input_tokens": usage.get("input_tokens", 0),
                "output_tokens": usage.get("output_tokens", 0),
                "total_tokens": usage.get(
                    "total_tokens", usage.get("input_tokens", 0) + usage.get("output_tokens", 0)
                ),
            },
            reasoning_content=reasoning,
            tool_calls=tool_calls or None,
        )

    async def _generate_stream(
        self, messages: list[Message], config: GenerationConfig, tools: list[dict] | None = None
    ) -> AsyncGenerator[dict[str, Any], None]:
        payload = self._build_payload(messages, config, tools)
        dropped: set[str] = set()
        extra_headers, payload = await prepare_request(
            provider=self._provider_slug or "openai", payload=payload, drop=dropped
        )
        headers = self._request_headers(extra_headers, dropped)
        async for chunk in self._stream_response(payload, headers):
            yield chunk

    async def _stream_response(
        self, payload: dict[str, Any], headers: dict[str, str] | None = None
    ) -> AsyncGenerator[dict[str, Any], None]:
        state = self._new_stream_state()
        # Without a state object the Responses transport could not tell a
        # finished stream from a cut one, and every reset connection was
        # reported as a normal end of turn.
        sse = SSEState()
        finish_emitted = False
        usage_emitted = False
        emitted = False
        body, sdk_headers = self._http_request_args(payload)
        body["stream"] = True
        request_headers = dict(headers or {})
        if sdk_headers:
            request_headers.update(sdk_headers)
        if not request_headers:
            request_headers = self._request_headers(None, None)
        try:
            response = await self._open_response(body, request_headers)
            try:
                async for event in iter_sse_json(response, sse):
                    for chunk in self._stream_step(state, event):
                        if chunk["type"] == "finish_reason":
                            finish_emitted = True
                        elif chunk["type"] == "usage":
                            usage_emitted = True
                        else:
                            emitted = True
                        yield chunk
            finally:
                # ``release()`` returns a partially-read body to the pool; a
                # cut stream must not be pooled as if it were complete.
                response.close()

            if not finish_emitted and not sse.done and (emitted or sse.events):
                raise StreamTruncatedError(
                    "the Responses stream ended without a terminal event "
                    "(response.completed / incomplete / failed): the connection "
                    "was most likely reset, or the provider closed it early"
                )

            # Terminal flush — only for streams that
            # never sent a terminal event.
            if state["usage"] and not usage_emitted:
                yield {"type": "usage", "usage": state["usage"]}
            if not finish_emitted:
                reason = "tool_calls" if state["has_function_call"] else "stop"
                yield {"type": "finish_reason", "finish_reason": reason}
        except (GeneratorExit, asyncio.CancelledError):
            return
        except (aiohttp.ClientError, TimeoutError, ConnectionError) as exc:
            if emitted or sse.events:
                raise StreamTruncatedError(
                    f"the connection dropped mid-stream: {type(exc).__name__}: {exc}"
                ) from exc
            raise

    async def _open_response(
        self, body: dict[str, Any], headers: dict[str, str]
    ) -> aiohttp.ClientResponse:
        """Open the streaming response, shedding optional params the gateway rejects."""
        for attempt in range(_MAX_PARAM_FALLBACKS + 1):
            current = body
            tried: set[str] = set()

            async def _open(current: dict[str, Any] = current) -> aiohttp.ClientResponse:
                response = await self.client.post(
                    self._endpoint("responses"), json=current, headers=headers
                )
                if response.status >= 400:
                    error_body = await response.text()
                    response.release()
                    delay = await before_provider_retry(
                        provider=self._provider_slug or "openai",
                        status=response.status,
                        headers=response.headers,
                        body=error_body,
                    )
                    if delay is not None:
                        raise ProviderRetryableError(
                            f"OpenAI Responses API error {response.status}: {error_body[:300]}",
                            delay,
                        )
                    raise RuntimeError(
                        f"OpenAI Responses API error {response.status}: {error_body[:300]}"
                    )
                return response

            try:
                return await _retry_on_transient(_open)
            except RuntimeError as exc:
                downgraded = _downgrade_body(current, str(exc), tried, _PARAM_FALLBACKS)
                if downgraded is None or attempt == _MAX_PARAM_FALLBACKS:
                    raise
                body = downgraded
        raise RuntimeError("OpenAI Responses request could not be built for this provider")

    def get_available_models(self) -> list[str]:
        return []
