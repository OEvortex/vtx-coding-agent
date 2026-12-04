"""A stream that goes quiet mid-answer must end, not hang with half the text.

The HTTP client runs with no socket read timeout so a reasoning model may think
for minutes before its first byte. That leaves the turn runner as the only
watchdog, and it used to apply its idle clock only while a *tool call* streamed
arguments. A text stream that stopped (a proxy resetting the body, a gateway
closing at a byte budget) had no deadline at all: the partial reply stayed on
screen and the spinner turned forever.
"""

from __future__ import annotations

import asyncio

import pytest
from ctx.agent import turn as turn_mod
from ctx.agent.turn import _TurnRunner
from ctx.ai.base import BaseProvider, ProviderConfig
from ctx.core import ErrorEvent, TextDeltaEvent, TextEndEvent, TurnEndEvent
from ctx.protocol.types import TextPart


class _StallingStream:
    """One text chunk, then a connection that never delivers another byte."""

    def __init__(self) -> None:
        self._sent = False
        self.closed = False
        self.usage = None
        self.id = None

    def __aiter__(self) -> _StallingStream:
        return self

    async def __anext__(self) -> TextPart:
        if not self._sent:
            self._sent = True
            return TextPart(text="partial")
        await asyncio.sleep(3600)  # a body that went silent without closing
        raise StopAsyncIteration

    async def aclose(self) -> None:
        self.closed = True


class _StallingProvider(BaseProvider):
    name = "stall"

    def __init__(self) -> None:
        super().__init__(ProviderConfig(provider="stall", model="m", base_url="http://x"))
        self.streams: list[_StallingStream] = []

    async def stream(self, *args, **kwargs):
        stream = _StallingStream()
        self.streams.append(stream)
        return stream

    async def _stream_impl(self, *args, **kwargs): ...

    def should_retry_for_error(self, error: Exception) -> bool:
        return False


@pytest.mark.asyncio
async def test_stalled_text_stream_terminates_with_a_partial_reply(monkeypatch):
    monkeypatch.setattr(turn_mod, "request_idle_timeout_seconds", lambda: 0.05)
    monkeypatch.setattr(turn_mod, "tool_call_idle_timeout_seconds", lambda: 0.05)

    provider = _StallingProvider()
    runner = _TurnRunner(
        provider=provider,
        messages=[],
        tools=[],
        system_prompt=None,
        turn=0,
        cancel_event=None,
        retry_delays=[0],
    )

    events = []

    async def drain() -> None:
        async for event in runner.run():
            events.append(event)

    # Before the fix this awaited forever; a stalled text stream had no deadline.
    await asyncio.wait_for(drain(), timeout=3.0)

    deltas = "".join(e.delta for e in events if isinstance(e, TextDeltaEvent))
    assert "partial" in deltas
    assert any(isinstance(e, TextEndEvent) for e in events)
    # Recovery is bounded: the fake always stalls, so the turn ends in a visible
    # error instead of spinning.
    assert any(isinstance(e, ErrorEvent) for e in events)
    assert any(isinstance(e, TurnEndEvent) for e in events)
    # Every cut attempt was closed rather than leaked.
    assert provider.streams and all(s.closed for s in provider.streams)
