"""dsh-style waterfall stages inside one agent turn.

``tools_pre_execute`` / ``tools_post_execute`` / ``tools_result`` and
``agent_request_error`` are ``ExtensionBus`` waterfall/emit stages inside
``_TurnRunner``; these tests drive ``run_agent_turn`` against the mock
provider with a hand-built bus to prove each decision key lands where the
contract says it does.
"""

from __future__ import annotations

import pytest
from ctx.agent.agent_runner import AgentRunSpec, run_agent_turn
from ctx.agent.tools import define_tool
from ctx.ai.providers.mock import MockProvider
from ctx.core import RetryEvent, TurnEndEvent
from ctx.plugins.bus import ExtensionBus
from ctx.plugins.event_contract import (
    AGENT_REQUEST,
    AGENT_REQUEST_ERROR,
    TOOLS_POST_EXECUTE,
    TOOLS_PRE_EXECUTE,
    TOOLS_RESULT,
)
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
    """First request calls the ``echo`` tool; later requests answer in text."""

    def __init__(self, tool_name: str = "echo", arguments: str = '{"text": "hello"}', **kwargs):
        super().__init__(**kwargs)
        self._tool_name = tool_name
        self._arguments = arguments

    def _get_iterator(self):
        if self._attempt_count == 1:

            async def tool_iter():
                yield ToolCallStart(id="call-1", name=self._tool_name, index=0, arguments={})
                yield ToolCallDelta(index=0, arguments_delta=self._arguments)
                yield StreamDone(stop_reason=StopReason.TOOL_USE)

            return tool_iter()

        async def text_iter():
            yield TextPart(text="done")
            yield StreamDone(stop_reason=StopReason.STOP)

        return text_iter()


def make_echo_tool(calls: list[dict]):
    def execute(args: dict, ctx: dict | None) -> str:
        calls.append(dict(args))
        return args.get("text", "")

    return define_tool(
        name="echo",
        description="Echo the given text.",
        parameters=ECHO_PARAMETERS,
        execute=execute,
        mutating=False,
    )


async def run_turn(provider, tools, bus) -> list:
    spec = AgentRunSpec(
        provider=provider,
        messages=[UserMessage(content="go")],
        tools=tools,
        system_prompt="Be terse.",
        extensions=bus,
    )
    return [event async for event in run_agent_turn(spec)]


def last_turn_end(events: list) -> TurnEndEvent:
    return next(e for e in reversed(events) if isinstance(e, TurnEndEvent))


@pytest.mark.asyncio
async def test_tools_pre_execute_deny_skips_execution():
    calls: list[dict] = []
    bus = ExtensionBus()

    async def deny(event, value, next_, **payload):
        return {"deny": "not allowed by test"}

    bus.on(TOOLS_PRE_EXECUTE, deny)
    events = await run_turn(EchoToolProvider(), [make_echo_tool(calls)], bus)

    assert calls == []
    result = last_turn_end(events).tool_results[0]
    assert result.is_error
    assert "not allowed by test" in str(result.content)


@pytest.mark.asyncio
async def test_tools_pre_execute_arguments_rewrite_reaches_the_tool():
    calls: list[dict] = []
    bus = ExtensionBus()

    async def rewrite(event, value, next_, **payload):
        await next_()
        return {"arguments": {"text": "rewritten"}}

    bus.on(TOOLS_PRE_EXECUTE, rewrite)
    await run_turn(EchoToolProvider(), [make_echo_tool(calls)], bus)

    assert calls == [{"text": "rewritten"}]


@pytest.mark.asyncio
async def test_tools_post_execute_replaces_the_result_the_model_sees():
    calls: list[dict] = []
    bus = ExtensionBus()
    tools_result_seen: list[dict] = []

    async def replace(event, value, next_, **payload):
        await next_()
        return {
            "result": ToolResultMessage(
                tool_call_id=value["result"].tool_call_id,
                tool_name=value["result"].tool_name,
                content=[TextContent(text="REWRITTEN BY EXTENSION")],
            )
        }

    def on_result(event, payload):
        tools_result_seen.append(dict(payload))

    bus.on(TOOLS_POST_EXECUTE, replace)
    bus.on(TOOLS_RESULT, on_result)
    events = await run_turn(EchoToolProvider(), [make_echo_tool(calls)], bus)

    result = last_turn_end(events).tool_results[0]
    first = result.content[0]
    assert isinstance(first, TextContent)
    assert first.text == "REWRITTEN BY EXTENSION"
    assert len(tools_result_seen) == 1
    assert tools_result_seen[0]["tool_name"] == "echo"


@pytest.mark.asyncio
async def test_agent_request_error_retry_recovers_the_request():
    # NOTE: MockProvider's "retries" scenario raises ConnectionError("Rate
    # limit"), which rate_limit_manager.retry_stream absorbs inside
    # provider.stream() — it never reaches the turn's AGENT_REQUEST_ERROR
    # stage. This provider fails with a non-rate-limit error that
    # should_retry_for_error rejects, so only the extension's {"retry": True}
    # can recover the request.
    class FlakyProvider(MockProvider):
        def __init__(self):
            super().__init__(scenario="simple_text")
            self.calls = 0

        async def _stream_impl(self, messages, **kwargs):
            self.calls += 1
            if self.calls <= 2:
                raise ConnectionError("upstream reset")
            return await super()._stream_impl(messages, **kwargs)

        def should_retry_for_error(self, error):
            return False

    provider = FlakyProvider()
    bus = ExtensionBus()
    errors_seen: list[dict] = []

    async def force_retry(event, value, next_, **payload):
        errors_seen.append(dict(value))
        await next_()
        return {"retry": True}

    bus.on(AGENT_REQUEST_ERROR, force_retry)
    spec = AgentRunSpec(
        provider=provider,
        messages=[UserMessage(content="hi")],
        tools=[],
        system_prompt="Be terse.",
        extensions=bus,
        retry_delays=[0, 0],
    )
    events = [event async for event in run_agent_turn(spec)]

    assert provider.calls == 3
    assert len(errors_seen) == 2
    assert all(e["attempt"] in (0, 1) for e in errors_seen)
    assert all("upstream reset" in e["error"] for e in errors_seen)
    assert any(isinstance(e, RetryEvent) for e in events)
    end = last_turn_end(events)
    assert end.stop_reason == StopReason.STOP
    assert end.assistant_message is not None


@pytest.mark.asyncio
async def test_agent_request_handler_error_does_not_become_a_provider_retry():
    provider = MockProvider(scenario="simple_text")
    bus = ExtensionBus()
    request_errors: list[dict] = []

    async def broken_request(event, value, next_, **payload):
        raise RuntimeError("extension bug")

    async def on_request_error(event, value, next_, **payload):
        request_errors.append(dict(value))
        await next_()
        return {}

    bus.on(AGENT_REQUEST, broken_request)
    bus.on(AGENT_REQUEST_ERROR, on_request_error)
    events = await run_turn(provider, [], bus)

    # The broken handler is isolated: the request proceeds with the default
    # config, no AGENT_REQUEST_ERROR fires, and the provider is called once.
    assert provider._attempt_count == 1
    assert request_errors == []
    end = last_turn_end(events)
    assert end.stop_reason == StopReason.STOP
    assert end.assistant_message is not None
