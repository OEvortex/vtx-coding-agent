"""Turn-level ``finalize_content`` tool hook and the ``compact`` request-error signal.

``finalize_content`` is a tool-owned hook (not an extension event): after the
tool produces its ``ToolResultMessage`` and before ``tools_post_execute``, the
runner lets the tool return a replacement or ``None`` to keep the original.

``{"compact": True}`` from an ``agent_request_error`` waterfall decision ends
the turn gracefully with ``TurnEndEvent.compact_requested=True`` — no retry,
no error — so the loop can run forced compaction and continue.
"""

from __future__ import annotations

import pytest
from ctx.agent.agent_runner import AgentRunSpec, run_agent_turn
from ctx.agent.tools import define_tool
from ctx.ai.providers.mock import MockProvider
from ctx.core import TurnEndEvent
from ctx.plugins.bus import ExtensionBus
from ctx.plugins.event_contract import AGENT_REQUEST_ERROR
from ctx.protocol.types import (
    StopReason,
    StreamDone,
    TextContent,
    TextPart,
    ToolCallDelta,
    ToolCallStart,
    ToolResultMessage,
    UserMessage,
)

ECHO_PARAMETERS = {
    "type": "object",
    "properties": {"text": {"type": "string"}},
    "required": ["text"],
}


class EchoToolProvider(MockProvider):
    """First request calls ``echo``; later requests answer in text."""

    def _get_iterator(self):
        if self._attempt_count == 1:

            async def tool_iter():
                yield ToolCallStart(id="call-1", name="echo", index=0, arguments={})
                yield ToolCallDelta(index=0, arguments_delta='{"text": "hello"}')
                yield StreamDone(stop_reason=StopReason.TOOL_USE)

            return tool_iter()

        async def text_iter():
            yield TextPart(text="done")
            yield StreamDone(stop_reason=StopReason.STOP)

        return text_iter()


def make_echo_tool():
    return define_tool(
        name="echo",
        description="Echo the given text.",
        parameters=ECHO_PARAMETERS,
        execute=lambda args, ctx: args.get("text", ""),
        mutating=False,
    )


async def run_turn(provider, tools, bus=None, **spec_kwargs) -> list:
    spec = AgentRunSpec(
        provider=provider,
        messages=[UserMessage(content="go")],
        tools=tools,
        system_prompt="Be terse.",
        extensions=bus,
        retry_delays=[0, 0],
        **spec_kwargs,
    )
    return [event async for event in run_agent_turn(spec)]


def last_turn_end(events: list) -> TurnEndEvent:
    return next(e for e in reversed(events) if isinstance(e, TurnEndEvent))


@pytest.mark.asyncio
async def test_tool_finalize_content_rewrites_the_result():
    tool = make_echo_tool()

    def finalize(result):
        assert isinstance(result, ToolResultMessage)
        return ToolResultMessage(
            tool_call_id=result.tool_call_id,
            tool_name=result.tool_name,
            content=[TextContent(text="FINALIZED BY TOOL")],
        )

    tool.finalize_content = finalize
    events = await run_turn(EchoToolProvider(), [tool])

    result = last_turn_end(events).tool_results[0]
    first = result.content[0]
    assert isinstance(first, TextContent)
    assert first.text == "FINALIZED BY TOOL"


@pytest.mark.asyncio
async def test_tool_finalize_content_none_keeps_the_original():
    tool = make_echo_tool()
    tool.finalize_content = lambda result: None
    events = await run_turn(EchoToolProvider(), [tool])

    result = last_turn_end(events).tool_results[0]
    assert "hello" in str(result.content)


@pytest.mark.asyncio
async def test_tool_finalize_content_failure_keeps_the_original():
    tool = make_echo_tool()

    def broken(result):
        raise RuntimeError("boom")

    tool.finalize_content = broken
    events = await run_turn(EchoToolProvider(), [tool])

    result = last_turn_end(events).tool_results[0]
    assert "hello" in str(result.content)


@pytest.mark.asyncio
async def test_compact_signal_ends_turn_without_retry_or_error():
    class FailingProvider(MockProvider):
        def __init__(self):
            super().__init__(scenario="simple_text")
            self.calls = 0

        async def _stream_impl(self, messages, **kwargs):
            self.calls += 1
            if self.calls == 1:
                raise ConnectionError("upstream reset")
            return await super()._stream_impl(messages, **kwargs)

        def should_retry_for_error(self, error):
            return False

    provider = FailingProvider()
    bus = ExtensionBus()

    async def ask_compact(event, value, next_, **payload):
        await next_()
        return {"compact": True}

    bus.on(AGENT_REQUEST_ERROR, ask_compact)
    events = await run_turn(provider, [], bus)

    end = last_turn_end(events)
    assert end.compact_requested is True
    assert end.stop_reason == StopReason.STOP
    # No retry happened: the provider was called exactly once.
    assert provider.calls == 1
