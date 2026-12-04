"""Step events and event-driven forced compaction in the agent loop.

``step_start``/``step_end`` are the dsh-aligned names for what this loop calls
a turn (one model request plus its tool batch). ``agent_pre_step`` decisions
may carry ``"compact": True`` to force a compaction before the model call, and
a ``TurnEndEvent.compact_requested`` (from an ``agent_request_error``
``{"compact": True}``) forces one between turns.
"""

from __future__ import annotations

import pytest
from ctx.agent.loop import Agent
from ctx.agent.session import Session
from ctx.ai.providers.mock import MockProvider
from ctx.core import AgentEndEvent, CompactionEndEvent, CompactionStartEvent
from ctx.plugins.bus import ExtensionBus
from ctx.plugins.event_contract import AGENT_PRE_STEP, STEP_END, STEP_START


async def run_agent(tmp_path, bus=None) -> list:
    provider = MockProvider(scenario="simple_text")
    session = Session.create(cwd=str(tmp_path), persist=False)
    agent = Agent(
        provider=provider,
        tools=[],
        session=session,
        cwd=str(tmp_path),
        system_prompt="Be terse.",
        extensions=bus,
    )
    return [event async for event in agent.run("hi")]


@pytest.mark.asyncio
async def test_step_events_fire_once_per_turn(tmp_path):
    bus = ExtensionBus()
    seen: list[tuple[str, dict]] = []
    bus.on(STEP_START, lambda event, payload: seen.append((event, dict(payload))))
    bus.on(STEP_END, lambda event, payload: seen.append((event, dict(payload))))
    events = await run_agent(tmp_path, bus)

    starts = [p for name, p in seen if name == STEP_START]
    ends = [p for name, p in seen if name == STEP_END]
    assert len(starts) == 1
    assert len(ends) == 1
    assert starts[0]["turn"] == 1
    assert ends[0]["turn"] == 1
    assert isinstance(events[-1], AgentEndEvent)


@pytest.mark.asyncio
async def test_step_events_absent_without_a_bus(tmp_path):
    # Standalone engines (no composition) emit no extension events at all;
    # with no bus there is simply nothing to observe — the run is unchanged.
    events = await run_agent(tmp_path, None)
    assert isinstance(events[-1], AgentEndEvent)


@pytest.mark.asyncio
async def test_pre_step_compact_forces_compaction_and_continues(tmp_path):
    bus = ExtensionBus()
    compactions: list[str] = []

    async def ask_compact(event, value, next_, **payload):
        await next_()
        return {"compact": True}

    def on_compact_start(event, payload):
        compactions.append("start")

    def on_compact_end(event, payload):
        compactions.append("end")

    from ctx.plugins.event_contract import COMPACTION_END, COMPACTION_START

    bus.on(AGENT_PRE_STEP, ask_compact)
    bus.on(COMPACTION_START, on_compact_start)
    bus.on(COMPACTION_END, on_compact_end)
    events = await run_agent(tmp_path, bus)

    assert "start" in compactions and "end" in compactions
    # The run still completed normally after the forced compaction.
    assert isinstance(events[-1], AgentEndEvent)
    assert any(isinstance(e, CompactionStartEvent) for e in events)
    assert any(isinstance(e, CompactionEndEvent) for e in events)
