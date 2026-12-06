"""OpenAI SDK provider - wraps the SDK layer into ctx's BaseProvider interface."""

import asyncio
import logging
from collections.abc import AsyncIterator
from typing import Any

import aiohttp

from ctx.ai.base import BaseProvider, LLMStream, ProviderConfig, resolve_api_key
from ctx.ai.provider_catalog import get as get_provider_info
from ctx.ai.provider_catalog import is_oauth_provider
from ctx.ai.providers.sanitize import sanitize_surrogates
from ctx.ai.sdk.base import GenerationConfig
from ctx.ai.sdk.base import Message as SDKMessage
from ctx.ai.sdk.openai import OpenAISDK, StreamTruncatedError
from ctx.ai.thinking import OPENAI_COMPLETIONS
from ctx.protocol.errors import format_error
from ctx.protocol.types import (
    AssistantMessage,
    ImageContent,
    Message,
    StopReason,
    StreamDone,
    StreamError,
    StreamPart,
    TextContent,
    TextPart,
    ThinkingContent,
    ThinkPart,
    ToolCall,
    ToolCallDelta,
    ToolCallEnd,
    ToolCallStart,
    ToolDefinition,
    ToolResultMessage,
    Usage,
    UserMessage,
)

logger = logging.getLogger(__name__)


class OpenAISDKProvider(BaseProvider):
    name = "openai"
    reasoning_style = OPENAI_COMPLETIONS

    def __init__(self, config: ProviderConfig):
        super().__init__(config)

        provider = (config.provider or "").lower()
        p = get_provider_info(provider)
        provider_env_var = (p.api_key_env if p and p.api_key_env else None) or "OPENAI_API_KEY"

        api_key = config.api_key
        if not api_key and is_oauth_provider(provider):
            # OAuth login wins over env vars for these providers: e.g. the
            # codex backend rejects plain OPENAI_API_KEY values outright.
            api_key = self._resolve_dynamic_key_for(config)
        if not api_key:
            api_key = resolve_api_key(
                config.api_key,
                env_vars=(provider_env_var,),
                base_url=config.base_url,
                auth_mode=config.openai_compat_auth_mode,
            )
        if not api_key:
            api_key = self._resolve_dynamic_key_for(config)
        if not api_key:
            raise ValueError(
                f"No API key found for {config.provider or self.name}. "
                f"Set {provider_env_var} environment variable or pass api_key in config, "
                'or configure llm.auth.openai_compat = "auto"/"none" for local endpoints.'
            )

        self._sdk = OpenAISDK(
            api_key=api_key,
            base_url=config.base_url,
            provider_slug=config.provider,
            default_headers=config.default_headers,
        )

    async def aclose(self) -> None:
        await self._sdk.aclose()

    @staticmethod
    def _resolve_dynamic_key_for(config: ProviderConfig) -> str | None:
        from ctx.ai.oauth.dynamic import get_dynamic_api_key

        return get_dynamic_api_key(config.provider or "")

    def _convert_messages(
        self, messages: list[Message], system_prompt: str | None
    ) -> list[SDKMessage]:
        result: list[SDKMessage] = []

        if system_prompt:
            result.append(SDKMessage(role="system", content=sanitize_surrogates(system_prompt)))

        for msg in messages:
            if isinstance(msg, UserMessage):
                result.append(self._convert_user_message(msg))
            elif isinstance(msg, AssistantMessage):
                result.append(self._convert_assistant_message(msg))
            elif isinstance(msg, ToolResultMessage):
                result.append(self._convert_tool_result(msg))

        return result

    def _convert_user_message(self, msg: UserMessage) -> SDKMessage:
        if isinstance(msg.content, str):
            content = sanitize_surrogates(msg.content)
            if not content or content.isspace():
                raise ValueError("User message content cannot be empty or whitespace-only")
            return SDKMessage(role="user", content=content)

        parts: list[str] = []
        image_parts: list[str] = []
        for item in msg.content:
            if isinstance(item, TextContent):
                text = sanitize_surrogates(item.text)
                if text and not text.isspace():
                    parts.append(text)
            elif isinstance(item, ImageContent):
                image_parts.append(f"data:{item.mime_type};base64,{item.data}")

        content = "\n".join(parts) if parts else ""
        if not content and not image_parts:
            raise ValueError("User message content cannot be empty or whitespace-only")

        return SDKMessage(role="user", content=content, image_parts=image_parts or None)

    def _convert_assistant_message(self, msg: AssistantMessage) -> SDKMessage:
        import json

        from ctx.ai.phase_parser import INLINE_THINK_SIGNATURE

        content_parts: list[str] = []
        metadata: dict[str, Any] = {}
        tool_calls: list[dict[str, Any]] = []
        for item in msg.content:
            if isinstance(item, TextContent):
                if item.text.strip():
                    content_parts.append(sanitize_surrogates(item.text))
            elif isinstance(item, ThinkingContent):
                if item.signature == INLINE_THINK_SIGNATURE:
                    content_parts.append(f"<think>{item.thinking}</think>")
                elif item.signature == "reasoning_content":
                    metadata["reasoning_content"] = item.thinking
                elif item.signature and item.signature.strip().startswith("{"):
                    # Responses API encrypted reasoning item (JSON serialized).
                    # Store verbatim for stateless replay via OpenAIResponsesSDK.
                    try:
                        obj = json.loads(item.signature)
                        if isinstance(obj, dict) and obj.get("type") == "reasoning":
                            metadata.setdefault("reasoning_items", []).append(item.signature)
                            continue
                    except Exception:  # noqa: BLE001
                        logger.debug("encrypted reasoning item parse failed", exc_info=True)
                    # Fallback: treat as generic signature
                    metadata.setdefault("reasoning_items", []).append(item.signature)
            elif isinstance(item, ToolCall):
                tool_calls.append(
                    {
                        "id": item.id,
                        "type": "function",
                        "function": {"name": item.name, "arguments": json.dumps(item.arguments)},
                    }
                )

        if tool_calls:
            metadata["tool_calls"] = tool_calls

        return SDKMessage(
            role="assistant",
            content="".join(content_parts) if content_parts else "",
            metadata=metadata or None,
        )

    def _convert_tool_result(self, msg: ToolResultMessage) -> SDKMessage:
        text_parts = [item.text for item in msg.content if isinstance(item, TextContent)]
        has_images = any(isinstance(item, ImageContent) for item in msg.content)

        if text_parts:
            content = "\n".join(text_parts)
        elif has_images:
            content = "(see attached image)"
        else:
            content = "(no output)"

        return SDKMessage(
            role="tool", content=content, metadata={"tool_call_id": msg.tool_call_id}
        )

    def _convert_tools(self, tools: list[ToolDefinition]) -> list[dict[str, Any]]:
        converted: list[dict[str, Any]] = []
        for tool in tools:
            function: dict[str, Any] = {
                "name": tool.name,
                "description": tool.description,
                "parameters": tool.parameters,
            }
            grammar = (
                tool.constrained_sampling.for_provider(self.config.provider)
                if tool.constrained_sampling
                else None
            )
            if grammar is not None:
                # Carried alongside the function so the SDK can decide the wire
                # shape; a provider with no dialect leaves the tool unconstrained
                # rather than guessing at a format.
                function["grammar"] = {"type": "lark", "definition": grammar}
            converted.append({"type": "function", "function": function})
        return converted

    async def _stream_impl(
        self,
        messages: list[Message],
        *,
        system_prompt: str | None = None,
        tools: list[ToolDefinition] | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
        thinking_level: str | None = None,
    ) -> LLMStream:
        if (self.config.provider or "").lower() == "freepi":
            from ctx.ai.oauth.freepi import ensure_freepi_ad_impression

            sid = (
                self.config.default_headers.get("x-session-id") or self.config.session_id or "ctx"
            )
            # The last user turn is the only targeting signal the ads endpoint
            # accepts, and it is what the CLI sends; without it the creative is
            # untargeted rather than missing.
            prompt = next(
                (
                    m.content
                    for m in reversed(messages)
                    if m.role == "user" and isinstance(m.content, str) and m.content.strip()
                ),
                None,
            )
            await ensure_freepi_ad_impression(sid, prompt=prompt)

        sdk_messages = self._convert_messages(messages, system_prompt)
        sdk_tools = self._convert_tools(tools) if tools else None
        temp = temperature if temperature is not None else self.config.temperature
        max_tok = max_tokens if max_tokens is not None else self.config.max_tokens

        config = GenerationConfig(
            model=self.config.model,
            # ``temp or 0.7`` silently turned an explicit 0.0 (the deterministic
            # setting) back into 0.7.
            temperature=temp if temp is not None else 0.7,
            max_tokens=max_tok,
            thinking_level=thinking_level or self.config.thinking_level,
            thinking_level_map=self.config.thinking_level_map,
        )

        if sdk_tools:
            raw_stream = await self._sdk.generate_with_tools(
                sdk_messages, sdk_tools, config, stream=True
            )
        else:
            raw_stream = await self._sdk.generate(sdk_messages, config, stream=True)

        llm_stream = LLMStream()
        llm_stream.set_iterator(self._process_stream(raw_stream, llm_stream))
        return llm_stream

    async def _process_stream(
        self, response: Any, llm_stream: LLMStream
    ) -> AsyncIterator[StreamPart]:
        stop_reason: StopReason = StopReason.STOP

        try:
            async for chunk in response:
                chunk_type = chunk.get("type")

                if chunk_type == "usage":
                    usage_data = chunk.get("usage", {})
                    llm_stream._usage = Usage(
                        input_tokens=usage_data.get("prompt_tokens", 0)
                        or usage_data.get("input_tokens", 0),
                        output_tokens=usage_data.get("completion_tokens", 0)
                        or usage_data.get("output_tokens", 0),
                        cache_read_tokens=usage_data.get("cached_tokens", 0)
                        or usage_data.get("cache_read_tokens", 0),
                        cache_write_tokens=usage_data.get("cache_write_tokens", 0),
                        reasoning_tokens=usage_data.get("reasoning_tokens", 0),
                    )
                elif chunk_type == "reasoning":
                    yield ThinkPart(
                        think=chunk.get("content", ""),
                        signature=chunk.get("signature", "reasoning_content"),
                    )
                elif chunk_type == "reasoning_item":
                    # Encrypted reasoning for stateless replay — signature-only ThinkPart
                    # (agent loop stores _think_signature without opening a UI block)
                    item = chunk.get("item", "")
                    if item:
                        yield ThinkPart(think="", signature=item)
                elif chunk_type == "text" or chunk_type == "content":
                    yield TextPart(text=chunk.get("content", ""))
                elif chunk_type == "tool_calls":
                    tool_calls = chunk.get("tool_calls", [])
                    for i, tc in enumerate(tool_calls):
                        yield ToolCallStart(id=tc.id, name=tc.name, index=i)
                        yield ToolCallDelta(index=i, arguments_delta=tc.arguments)
                elif chunk_type == "tool_call_start":
                    yield ToolCallStart(
                        id=chunk.get("id", ""),
                        name=chunk.get("name", ""),
                        index=chunk.get("index", 0),
                        arguments=chunk.get("arguments"),
                    )
                elif chunk_type == "tool_call_delta":
                    yield ToolCallDelta(
                        index=chunk.get("index", 0),
                        arguments_delta=chunk.get("arguments_delta", ""),
                        partial_arguments=chunk.get("partial_arguments"),
                        id=chunk.get("id"),
                        name=chunk.get("name"),
                    )
                elif chunk_type == "tool_call_end":
                    yield ToolCallEnd(
                        index=chunk.get("index", 0),
                        arguments=chunk.get("arguments") or {},
                        arguments_error=chunk.get("arguments_error"),
                    )
                elif chunk_type == "finish_reason":
                    stop_reason = self._map_finish_reason(chunk.get("finish_reason", ""))

            yield StreamDone(stop_reason=stop_reason)

        except StreamTruncatedError as e:
            # The connection died mid-answer: what arrived is real text, so the
            # turn runner is told it can continue instead of ending here.
            yield StreamError(error=format_error(e), truncated=True)
        except Exception as e:  # noqa: BLE001
            yield StreamError(error=format_error(e))

    @staticmethod
    def _map_finish_reason(reason: str) -> StopReason:
        match reason:
            case "stop" | "null" | "":
                return StopReason.STOP
            case "length" | "max_tokens":
                return StopReason.LENGTH
            case "tool_calls" | "tool_use":
                return StopReason.TOOL_USE
            case "error":
                return StopReason.ERROR
            case _:
                return StopReason.STOP

    def should_retry_for_error(self, error: Exception) -> bool:
        from ctx.ai.rate_limit import is_rate_limit_error

        if is_rate_limit_error(error):
            return False
        if isinstance(error, (aiohttp.ClientConnectionError, OSError)):
            return True
        if isinstance(error, aiohttp.ClientResponseError):
            return error.status >= 500
        if isinstance(error, (aiohttp.ServerTimeoutError, asyncio.TimeoutError)):
            return True
        msg = str(error).lower()
        return any(s in msg for s in ("provider returned error", "overloaded", "capacity"))
