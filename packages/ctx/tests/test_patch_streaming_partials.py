"""Streaming patch diffs need partial_arguments on every tool delta.

Regression: the Devin provider yielded raw argument fragments with no
parsed snapshot, and the turn runner forwarded the absence verbatim — so
the TUI, which renders the apply_patch diff from ``partial_arguments``
snapshots only, showed nothing until the call ended, while OpenAI-chat /
Responses / Anthropic providers streamed the diff live. The turn runner
now derives the snapshot itself when a provider omits it, and Devin
computes partials like every other provider.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from ctx.agent.turn import _TurnRunner
from ctx.ai.base import BaseProvider, LLMStream, ProviderConfig
from ctx.core.events import ToolArgsDeltaEvent
from ctx.protocol.types import ToolCallDelta

ARGS = {
    "ops": [
        {
            "type": "update",
            "path": "src/app.py",
            "hunks": [{"old": "def f():\n    return 1\n", "new": "def f():\n    return 2\n"}],
        }
    ]
}
TEXT = json.dumps(ARGS)
FRAGS = [TEXT[i : i + 17] for i in range(0, len(TEXT), 17)]


class _FakeProvider(BaseProvider):
    name = "fake"

    def __init__(self) -> None:
        super().__init__(ProviderConfig(provider="fake", model="m", base_url="http://x"))

    async def _stream_impl(self, *args, **kwargs): ...

    def should_retry_for_error(self, error: Exception) -> bool:
        return False


def _runner() -> _TurnRunner:
    return _TurnRunner(
        provider=_FakeProvider(),
        messages=[],
        tools=[],
        system_prompt=None,
        turn=0,
        cancel_event=None,
        retry_delays=[0],
    )


class TestTurnRunnerFallbackPartials:
    def test_append_deltas_without_partial_get_snapshot(self):
        runner = _runner()
        runner._on_tool_call_start(
            tool_call_id="c1", name="apply_patch", index=0, initial_arguments=None
        )

        events = []
        for frag in FRAGS:
            events.extend(
                runner._on_tool_call_delta(
                    index=0, delta=frag, replace=False, partial_arguments=None
                )
            )

        delta_events = [e for e in events if isinstance(e, ToolArgsDeltaEvent)]
        assert delta_events, "expected ToolArgsDeltaEvent stream"
        last = delta_events[-1]
        assert last.partial_arguments is not None
        assert last.partial_arguments["ops"][0]["hunks"][0]["new"] == "def f():\n    return 2\n"
        # Intermediate snapshots appear as the ops/hunks stream in.
        assert any(e.partial_arguments and "ops" in e.partial_arguments for e in delta_events[:-1])

    def test_replace_delta_without_partial_gets_snapshot(self):
        runner = _runner()
        runner._on_tool_call_start(
            tool_call_id="c1", name="apply_patch", index=0, initial_arguments=None
        )

        events = runner._on_tool_call_delta(
            index=0, delta=TEXT, replace=True, partial_arguments=None
        )

        [event] = [e for e in events if isinstance(e, ToolArgsDeltaEvent)]
        assert event.partial_arguments == ARGS

    def test_provider_partial_wins_over_fallback(self):
        runner = _runner()
        runner._on_tool_call_start(
            tool_call_id="c1", name="apply_patch", index=0, initial_arguments=None
        )

        provided = {"ops": [{"type": "update", "path": "x.py"}]}
        events = runner._on_tool_call_delta(
            index=0, delta=FRAGS[0], replace=False, partial_arguments=provided
        )

        [event] = [e for e in events if isinstance(e, ToolArgsDeltaEvent)]
        assert event.partial_arguments is provided


class TestDevinPartials:
    @pytest.mark.asyncio
    async def test_devin_deltas_carry_partials(self):
        from ctx.ai.oauth.devin import DevinSDKProvider

        provider = object.__new__(DevinSDKProvider)

        def frame(frag: str, first: bool = False):
            return SimpleNamespace(
                message_id=None,
                usage=None,
                delta_signature="",
                delta_thinking="",
                delta_text="",
                stop_reason=0,
                delta_tool_calls=[
                    SimpleNamespace(
                        id="c1" if first else "",
                        name="apply_patch" if first else "",
                        arguments_json=frag,
                    )
                ],
            )

        async def gen():
            yield frame(FRAGS[0], first=True)
            for frag in FRAGS[1:]:
                yield frame(frag)

        parts = [p async for p in provider._process_stream(gen(), LLMStream())]
        deltas = [p for p in parts if isinstance(p, ToolCallDelta)]
        assert len(deltas) == len(FRAGS)
        assert all(d.partial_arguments is not None for d in deltas)
        assert deltas[-1].partial_arguments == ARGS

    @pytest.mark.asyncio
    async def test_devin_end_uses_full_parse(self):
        from ctx.ai.oauth.devin import DevinSDKProvider
        from ctx.protocol.types import ToolCallEnd

        provider = object.__new__(DevinSDKProvider)

        def frame(frag: str, first: bool = False):
            return SimpleNamespace(
                message_id=None,
                usage=None,
                delta_signature="",
                delta_thinking="",
                delta_text="",
                stop_reason=0,
                delta_tool_calls=[
                    SimpleNamespace(
                        id="c1" if first else "",
                        name="apply_patch" if first else "",
                        arguments_json=frag,
                    )
                ],
            )

        async def gen():
            yield frame(TEXT, first=True)

        parts = [p async for p in provider._process_stream(gen(), LLMStream())]
        [end] = [p for p in parts if isinstance(p, ToolCallEnd)]
        assert end.arguments == ARGS
        assert end.arguments_error is None
