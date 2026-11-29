"""A response cut off mid-stream is resumed, not silently accepted.

The transport now reports a cut body as a truncated ``StreamError``. What the
turn runner does with it decides whether an interrupted answer looks like a
finished one — so these tests drive a real :class:`Agent` against the mock
provider and read what the turn claims it did.
"""

from __future__ import annotations

import pytest
from ctx.agent.loop import Agent
from ctx.agent.session import Session
from ctx.ai.providers.mock import MockProvider
from ctx.core import ErrorEvent, TextDeltaEvent, TurnEndEvent


async def run_turn(tmp_path, scenario: str, prompt: str = "answer me") -> list:
    provider = MockProvider(scenario=scenario)
    session = Session.create(cwd=str(tmp_path), persist=False)
    agent = Agent(
        provider=provider, tools=[], session=session, cwd=str(tmp_path), system_prompt="Be terse."
    )
    return [event async for event in agent.run(prompt)]


def text_of(events: list) -> str:
    return "".join(e.delta for e in events if isinstance(e, TextDeltaEvent))


@pytest.mark.asyncio
async def test_a_cut_stream_is_resumed_and_reads_as_one_answer(tmp_path):
    events = await run_turn(tmp_path, "truncated_once")

    assert text_of(events) == "The answer begins here and continues to the end."
    assert not [e for e in events if isinstance(e, ErrorEvent)]
    end = next(e for e in events if isinstance(e, TurnEndEvent))
    assert end.stop_reason.value == "stop"
    said = "".join(c.text for c in end.assistant_message.content if hasattr(c, "text"))
    assert said == "The answer begins here and continues to the end."


@pytest.mark.asyncio
async def test_the_model_is_told_what_it_already_said(tmp_path):
    provider = MockProvider(scenario="truncated_once")
    session = Session.create(cwd=str(tmp_path), persist=False)
    agent = Agent(
        provider=provider, tools=[], session=session, cwd=str(tmp_path), system_prompt="Be terse."
    )
    [event async for event in agent.run("answer me")]
    # The retry's prompt must contain the partial reply as the assistant's own
    # words, or "continue where you left off" means nothing to the model.
    sent = provider._last_messages
    assert [m.role for m in sent][-2:] == ["assistant", "user"]
    assert "The answer begins here" in str(sent[-2].content)
    assert "Continue from exactly where it stopped" in str(sent[-1].content)


@pytest.mark.asyncio
async def test_a_connection_that_never_holds_surfaces_an_error(tmp_path):
    events = await run_turn(tmp_path, "truncated_always")

    errors = [e for e in events if isinstance(e, ErrorEvent)]
    assert len(errors) == 1
    assert "cut off mid-stream" in errors[0].error
    # The attempt cap is what stops it; the partial text is still on screen.
    assert text_of(events).count("Every time") == 3


@pytest.mark.asyncio
async def test_a_cut_tool_call_is_not_guessed_at(tmp_path):
    events = await run_turn(tmp_path, "truncated_in_tool_call")

    errors = [e for e in events if isinstance(e, ErrorEvent)]
    assert len(errors) == 1
    assert "cut off mid-stream" in errors[0].error
    end = next(e for e in events if isinstance(e, TurnEndEvent))
    # No half-read tool call was executed: the turn carries no tool results.
    assert end.tool_results == []
