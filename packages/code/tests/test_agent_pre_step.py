"""The ``agent_pre_step`` / ``agent_turn_stopping`` extension hooks.

These tests drive a real :class:`Agent` against the mock provider with an
:class:`ExtensionBus` installed, proving the waterfall decision dict
(reject / system_prompt / inject) and the once-per-run stopping emit.
"""

from __future__ import annotations

import pytest
from ctx.agent.loop import Agent
from ctx.agent.session import Session
from ctx.ai.providers.mock import MockProvider
from ctx.core import AgentEndEvent
from ctx.plugins.bus import ExtensionBus
from ctx.plugins.event_contract import AGENT_PRE_STEP, AGENT_TURN_STOPPING
from ctx.protocol.types import StopReason, TextContent, UserMessage


class RecordingProvider(MockProvider):
    """MockProvider that also remembers the system prompt it was given."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.system_prompts: list[str | None] = []

    async def _stream_impl(self, messages, **kwargs):
        self.system_prompts.append(kwargs.get("system_prompt"))
        return await super()._stream_impl(messages, **kwargs)


def make_agent(tmp_path, provider=None, bus=None) -> Agent:
    provider = provider or MockProvider(scenario="simple_text")
    session = Session.create(cwd=str(tmp_path), persist=False)
    return Agent(
        provider=provider,
        tools=[],
        session=session,
        cwd=str(tmp_path),
        system_prompt="Be terse.",
        extensions=bus,
    )


@pytest.mark.asyncio
async def test_reject_stops_the_run_before_any_model_call(tmp_path):
    bus = ExtensionBus()

    async def reject(event, value, next_, **payload):
        return {"reject": True}

    bus.on(AGENT_PRE_STEP, reject)
    provider = MockProvider(scenario="simple_text")
    agent = make_agent(tmp_path, provider=provider, bus=bus)

    events = [event async for event in agent.run("hello")]

    assert provider._attempt_count == 0
    end = next(e for e in events if isinstance(e, AgentEndEvent))
    assert end.stop_reason == StopReason.STOP
    assert end.total_turns == 1


@pytest.mark.asyncio
async def test_system_prompt_decision_reaches_the_provider(tmp_path):
    bus = ExtensionBus()

    async def rewrite(event, value, next_, **payload):
        result = await next_()
        result = dict(result) if isinstance(result, dict) else {}
        result["system_prompt"] = "You are a pirate."
        return result

    bus.on(AGENT_PRE_STEP, rewrite)
    provider = RecordingProvider(scenario="simple_text")
    agent = make_agent(tmp_path, provider=provider, bus=bus)

    [event async for event in agent.run("hello")]

    assert provider.system_prompts == ["You are a pirate."]


@pytest.mark.asyncio
async def test_inject_appends_user_messages_to_the_session(tmp_path):
    bus = ExtensionBus()

    async def inject(event, value, next_, **payload):
        result = await next_()
        result = dict(result) if isinstance(result, dict) else {}
        result["inject"] = [
            {"role": "user", "content": "injected note"},
            UserMessage(content="injected object"),
            {"role": "assistant", "content": "not a user message"},
        ]
        return result

    bus.on(AGENT_PRE_STEP, inject)
    agent = make_agent(tmp_path, bus=bus)

    [event async for event in agent.run("hello")]

    texts = [
        "".join(c.text for c in m.content if isinstance(c, TextContent))
        if isinstance(m.content, list)
        else str(m.content)
        for m in agent.session.messages
        if isinstance(m, UserMessage)
    ]
    assert "injected note" in texts
    assert "injected object" in texts
    assert "not a user message" not in texts


@pytest.mark.asyncio
async def test_turn_stopping_fires_once_per_run(tmp_path):
    bus = ExtensionBus()
    calls = []

    def on_stopping(event, payload):
        calls.append(payload)

    bus.on(AGENT_TURN_STOPPING, on_stopping)
    agent = make_agent(tmp_path, bus=bus)

    [event async for event in agent.run("hello")]

    assert len(calls) == 1
    assert calls[0]["total_turns"] == 1
    assert calls[0]["stop_reason"] == StopReason.STOP
