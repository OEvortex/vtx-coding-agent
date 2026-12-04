"""The SDK transports: what goes on the wire, and when a stream is "done".

Two classes of bug live here and both ended answers early:

* Anthropic's lowering dropped the assistant's own ``tool_use`` blocks and
  every ``tool_result``, so the model was handed a conversation missing the
  turn it had just taken — and stopped.
* A stream cut by the network was reported as a finished one, because no
  transport checked for the provider's terminal marker.
"""

from __future__ import annotations

import asyncio
from typing import Any, cast

import pytest
from ctx.ai.base import ProviderConfig
from ctx.ai.providers.anthropic_sdk import AnthropicSDKProvider
from ctx.ai.sdk._sse import SSEState, StreamTruncatedError, iter_sse_json
from ctx.ai.sdk.anthropic import AnthropicSDK, _messages_to_anthropic
from ctx.ai.sdk.base import GenerationConfig, Message
from ctx.ai.sdk.openai import OpenAISDK
from ctx.ai.sdk.openai_responses import OpenAIResponsesSDK
from ctx.protocol.types import (
    AssistantMessage,
    TextContent,
    ToolCall,
    ToolResultMessage,
    UserMessage,
)


def lower(messages: list[Any]) -> tuple[str | None, list[dict]]:
    """Protocol messages -> the SDK message list -> the Messages API shape.

    Goes through the provider's own conversion so the hand-off between the two
    layers is exercised, not just the final lowering step.
    """
    provider = AnthropicSDKProvider(ProviderConfig(api_key="k", model="claude-sonnet-4-5"))
    return _messages_to_anthropic(provider._convert_messages(messages))


class FakeContent:
    def __init__(self, pieces: list[bytes]) -> None:
        self.pieces = pieces

    async def iter_any(self):
        for piece in self.pieces:
            yield piece


class FakeResponse:
    """The little of ``aiohttp.ClientResponse`` the transports touch."""

    def __init__(self, pieces: list[bytes], status: int = 200) -> None:
        self.content = FakeContent(pieces)
        self.status = status

    def close(self) -> None:
        pass

    def release(self) -> None:
        pass

    async def read(self) -> bytes:
        return b"".join(self.content.pieces)


class FakePost:
    def __init__(self, response: FakeResponse) -> None:
        self._response = response

    def __await__(self):
        async def _get() -> FakeResponse:
            return self._response

        return _get().__await__()

    async def __aenter__(self) -> FakeResponse:
        return self._response

    async def __aexit__(self, *exc: object) -> bool:
        return False


class FakeSession:
    def __init__(self, response: FakeResponse) -> None:
        self._response = response

    def post(self, *args: object, **kwargs: object) -> FakePost:
        return FakePost(self._response)


def with_response(monkeypatch: pytest.MonkeyPatch, cls: type, response: FakeResponse) -> None:
    monkeypatch.setattr(cls, "client", property(lambda self: FakeSession(response)))


def drain(gen: Any) -> list[Any]:
    async def run() -> list[Any]:
        return [item async for item in gen]

    return asyncio.run(run())


# ---------------------------------------------------------------------------
# Anthropic lowering
# ---------------------------------------------------------------------------


def tool_round_trip() -> list[UserMessage | AssistantMessage | ToolResultMessage]:
    return [
        UserMessage(content="read the file"),
        AssistantMessage(
            content=[
                TextContent(text="let me look"),
                ToolCall(id="call_1", name="read", arguments={"path": "a.py"}),
            ]
        ),
        ToolResultMessage(
            tool_call_id="call_1", tool_name="read", content=[TextContent(text="file body")]
        ),
        UserMessage(content="now summarise"),
    ]


def test_the_assistant_tool_use_is_replayed():
    _system, converted = lower(tool_round_trip())
    assistant = converted[1]
    assert assistant["role"] == "assistant"
    assert assistant["content"] == [
        {"type": "text", "text": "let me look"},
        {"type": "tool_use", "id": "call_1", "name": "read", "input": {"path": "a.py"}},
    ]


def test_the_tool_result_is_a_user_turn_after_the_call():
    # The Messages API has no "tool" role: a result is a user turn, and it must
    # follow the assistant turn that made the call. Consecutive user turns are
    # merged, so the result leads the next user message.
    _system, converted = lower(tool_round_trip())
    result_turn = converted[2]
    assert result_turn["role"] == "user"
    assert result_turn["content"][0] == {
        "type": "tool_result",
        "tool_use_id": "call_1",
        "content": "file body",
    }


def test_a_failed_tool_result_keeps_its_error_flag():
    messages = [
        UserMessage(content="go"),
        AssistantMessage(content=[ToolCall(id="c1", name="bash", arguments={})]),
        ToolResultMessage(
            tool_call_id="c1", tool_name="bash", content=[TextContent(text="boom")], is_error=True
        ),
    ]
    _system, converted = lower(messages)
    assert converted[-1]["content"][0]["is_error"] is True


def test_an_empty_assistant_turn_is_dropped_not_sent():
    messages = [UserMessage(content="hi"), AssistantMessage(content=[]), UserMessage(content="ok")]
    _system, converted = lower(messages)
    assert [m["role"] for m in converted] == ["user"]


def test_the_conversation_never_starts_with_an_assistant_turn():
    messages = [
        AssistantMessage(content=[TextContent(text="hello there")]),
        UserMessage(content="hi"),
    ]
    _system, converted = lower(messages)
    assert converted[0]["role"] == "user"


# ---------------------------------------------------------------------------
# Chat Completions wire hygiene
# ---------------------------------------------------------------------------


def test_metadata_is_not_splatted_onto_the_wire():
    # ``metadata`` carries replay payloads and internal flags; strict providers
    # reject the request outright if they end up in the JSON body.
    sdk = OpenAISDK(api_key="k", base_url="https://example.test/v1")
    wire = sdk.convert_messages_to_dict(
        [
            Message(
                role="assistant",
                content="",
                metadata={
                    "tool_calls": [{"id": "1", "function": {"name": "f", "arguments": "{}"}}],
                    "reasoning_items": [{"encrypted": "secret"}],
                    "is_error": True,
                },
            )
        ]
    )
    assert set(wire[0]) == {"role", "content", "tool_calls"}


# ---------------------------------------------------------------------------
# Anthropic streaming completeness
# ---------------------------------------------------------------------------

ANTHROPIC_START = b'data: {"type":"message_start","message":{"id":"m1"}}\n\n'
ANTHROPIC_TEXT = (
    b'data: {"type":"content_block_delta","index":0,"delta":'
    b'{"type":"text_delta","text":"half an answer"}}\n\n'
)
ANTHROPIC_DELTA = b'data: {"type":"message_delta","delta":{"stop_reason":"end_turn"}}\n\n'
ANTHROPIC_STOP = b'data: {"type":"message_stop"}\n\n'


def anthropic_stream(pieces: list[bytes]):
    sdk = AnthropicSDK(api_key="k", base_url="https://anthropic.test")
    return sdk._generate_stream(
        [Message(role="user", content="hi")], GenerationConfig(model="claude-sonnet-4-5")
    )


def test_an_anthropic_stream_without_message_stop_is_truncated(monkeypatch):
    with_response(monkeypatch, AnthropicSDK, FakeResponse([ANTHROPIC_START, ANTHROPIC_TEXT]))
    seen: list[dict] = []

    async def run() -> None:
        async for event in anthropic_stream([]):
            seen.append(event)

    with pytest.raises(StreamTruncatedError):
        asyncio.run(run())
    assert seen[-1]["type"] == "content_block_delta"


def test_an_anthropic_stream_with_message_stop_is_finished(monkeypatch):
    with_response(
        monkeypatch,
        AnthropicSDK,
        FakeResponse([ANTHROPIC_START, ANTHROPIC_TEXT, ANTHROPIC_DELTA, ANTHROPIC_STOP]),
    )
    events = drain(anthropic_stream([]))
    assert events[-1]["type"] == "message_stop"


def test_an_anthropic_error_event_stops_the_stream(monkeypatch):
    error = b'data: {"type":"error","error":{"type":"overloaded_error","message":"busy"}}\n\n'
    with_response(monkeypatch, AnthropicSDK, FakeResponse([ANTHROPIC_START, error]))

    async def run() -> None:
        async for _event in anthropic_stream([]):
            pass

    with pytest.raises(RuntimeError, match="busy"):
        asyncio.run(run())


# ---------------------------------------------------------------------------
# Responses streaming completeness
# ---------------------------------------------------------------------------

RESPONSES_TEXT = b'data: {"type":"response.output_text.delta","delta":"half an answer"}\n\n'
RESPONSES_DONE = (
    b'data: {"type":"response.completed","response":{"status":"completed",'
    b'"usage":{"input_tokens":3,"output_tokens":2}}}\n\n'
)


def responses_stream():
    sdk = OpenAIResponsesSDK(api_key="k", base_url="https://example.test/v1")
    return sdk._stream_response({"model": "gpt-5"})


def test_a_responses_stream_without_a_terminal_event_is_truncated(monkeypatch):
    with_response(monkeypatch, OpenAIResponsesSDK, FakeResponse([RESPONSES_TEXT]))
    seen: list[dict] = []

    async def run() -> None:
        async for chunk in responses_stream():
            seen.append(chunk)

    with pytest.raises(StreamTruncatedError):
        asyncio.run(run())
    assert seen[0]["content"] == "half an answer"


def test_a_completed_responses_stream_reports_its_finish_reason(monkeypatch):
    with_response(monkeypatch, OpenAIResponsesSDK, FakeResponse([RESPONSES_TEXT, RESPONSES_DONE]))
    chunks = drain(responses_stream())
    assert [c["type"] for c in chunks] == ["text", "usage", "finish_reason"]
    assert chunks[-1]["finish_reason"] == "stop"


def test_the_decoder_records_that_responses_never_sends_done():
    state = SSEState()
    response = FakeResponse([RESPONSES_TEXT, RESPONSES_DONE])

    async def run() -> list[dict]:
        return [event async for event in iter_sse_json(cast(Any, response), state)]

    assert len(asyncio.run(run())) == 2
    assert state.done is False


# ---------------------------------------------------------------------------
# Provider retry hook (409 session_busy and friends)
# ---------------------------------------------------------------------------


class TestProviderRetryableError:
    def test_retry_on_transient_honors_the_hook_delay(self, monkeypatch):
        from ctx.ai.provider_hooks import ProviderRetryableError
        from ctx.ai.sdk.openai import _retry_on_transient

        sleeps: list[float] = []

        async def fake_sleep(delay: float) -> None:
            sleeps.append(delay)

        monkeypatch.setattr("asyncio.sleep", fake_sleep)

        attempts = {"n": 0}

        async def factory():
            attempts["n"] += 1
            if attempts["n"] < 3:
                raise ProviderRetryableError("capacity busy", 7.5)
            return "ok"

        async def run():
            return await _retry_on_transient(factory)

        assert asyncio.run(run()) == "ok"
        assert attempts["n"] == 3
        assert sleeps == [7.5, 7.5]

    def test_retryable_error_is_raised_after_budget(self, monkeypatch):
        from ctx.ai.provider_hooks import ProviderRetryableError
        from ctx.ai.sdk.openai import _retry_on_transient

        sleeps: list[float] = []

        async def fake_sleep(delay: float) -> None:
            sleeps.append(delay)

        monkeypatch.setattr("asyncio.sleep", fake_sleep)

        async def factory():
            raise ProviderRetryableError("capacity busy", 1.0)

        async def run():
            await _retry_on_transient(factory, max_retries=2)

        with pytest.raises(ProviderRetryableError):
            asyncio.run(run())
        assert sleeps == [1.0]
