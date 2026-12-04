"""The agent inbox: ``next_step`` vs ``next_turn`` delivery lanes.

``steer``/``interject`` messages are claimed mid-turn before the next model
call; ``followup``/``inject`` messages are claimed at turn boundaries. These
tests drive a real :class:`Agent` against the mock provider and read what the
provider was actually sent.
"""

from __future__ import annotations

import pytest
from ctx.agent.loop import Agent
from ctx.agent.session import Session
from ctx.ai.providers.mock import MockProvider
from ctx.plugins.bus import ExtensionBus
from ctx.plugins.event_contract import AGENT_INBOX_CLAIMED, AGENT_INBOX_INSERTED
from ctx.protocol.types import Message


class RecordingProvider(MockProvider):
    """MockProvider that records every request's messages."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.calls: list[list[Message]] = []

    async def _stream_impl(self, messages, **kwargs):
        self.calls.append(list(messages))
        return await super()._stream_impl(messages, **kwargs)


def message_texts(messages: list[Message]) -> str:
    parts = []
    for m in messages:
        content = getattr(m, "content", m)
        if isinstance(content, str):
            parts.append(content)
        else:
            parts.extend(str(getattr(c, "text", c)) for c in content)
    return "\n".join(parts)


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


def watch(bus: ExtensionBus) -> tuple[list, list]:
    inserted: list = []
    claimed: list = []
    bus.on(AGENT_INBOX_INSERTED, lambda event, payload: inserted.append(payload))
    bus.on(AGENT_INBOX_CLAIMED, lambda event, payload: claimed.append(payload))
    return inserted, claimed


@pytest.mark.asyncio
async def test_steer_is_claimed_mid_turn_before_the_next_model_call(tmp_path):
    bus = ExtensionBus()
    inserted, claimed = watch(bus)
    provider = RecordingProvider(scenario="simple_text")
    agent = make_agent(tmp_path, provider=provider, bus=bus)

    agent.steer("steer note")
    [event async for event in agent.run("hello")]

    # The first request cannot see the steer; the mid-turn claim feeds it back
    # and the same turn makes a second model call that does.
    assert len(provider.calls) == 2
    assert "steer note" not in message_texts(provider.calls[0])
    assert "steer note" in message_texts(provider.calls[1])
    assert any(p["lane"] == "next_step" for p in inserted)
    assert any(p["lane"] == "next_step" for p in claimed)


@pytest.mark.asyncio
async def test_followup_and_inject_drain_at_the_turn_boundary(tmp_path):
    bus = ExtensionBus()
    inserted, claimed = watch(bus)
    provider = RecordingProvider(scenario="simple_text")
    agent = make_agent(tmp_path, provider=provider, bus=bus)

    agent.followup("follow note")
    agent.inject("inject note")
    agent.interject("interject note")
    [event async for event in agent.run("hello")]

    # next_turn messages are claimed before turn 1, so even the first request
    # sees them; the interject (next_step) only appears from call 2 on.
    assert len(provider.calls) == 2
    first, second = message_texts(provider.calls[0]), message_texts(provider.calls[1])
    assert "follow note" in first
    assert "inject note" in first
    assert "interject note" not in first
    assert "interject note" in second

    # Claimed next_turn messages are appended to the session.
    session_text = message_texts(agent.session.messages)
    assert "follow note" in session_text
    assert "inject note" in session_text

    lanes = [p["lane"] for p in claimed]
    assert lanes.count("next_turn") == 2
    assert lanes.count("next_step") == 1
    assert {p["lane"] for p in inserted} == {"next_turn", "next_step"}
