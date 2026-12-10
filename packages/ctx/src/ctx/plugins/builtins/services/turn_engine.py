"""``ctx.turnEngine`` — one turn of the agent loop, as a pluggable stage.

The agent loop delegates every turn to this service. The default resolves the
sub-seams (``ctx.toolExecutor``, ``ctx.permissions``) from the same composition
and hands them to the stock turn driver, so a profile can swap the whole turn
engine, or only one stage inside it, without touching the loop.

A plugin that provides its own ``turnEngine`` replaces the turn entirely: it
receives the :class:`~ctx.agent.agent_runner.AgentRunSpec` and must yield the
same stream of events the loop consumes.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

from ctx.plugins.plugin import plugin


class TurnEngineService:
    """``ctx.turnEngine`` — run one agent turn."""

    def __init__(self, ctx: Any = None) -> None:
        self._ctx = ctx

    def _sub_seams(self, spec: Any) -> None:
        """Fill the spec's optional stages from the composition, if unset."""
        if self._ctx is None:
            return
        if getattr(spec, "tool_executor", None) is None:
            spec.tool_executor = self._get("toolExecutor")
        if getattr(spec, "permission_gate", None) is None:
            spec.permission_gate = self._get("permissions")

    def _get(self, key: str) -> Any | None:
        try:
            return self._ctx.get(key)
        except Exception:  # noqa: BLE001
            return None

    async def run(self, spec: Any) -> AsyncIterator[Any]:
        """Run one turn and yield its stream events."""
        from ctx.agent.agent_runner import run_agent_turn

        self._sub_seams(spec)
        async for event in run_agent_turn(spec):
            yield event


@plugin(name="turnEngine")
def apply(ctx, config):
    """The stock turn engine, bound to this composition's sub-seams."""
    ctx.provide("turnEngine", TurnEngineService(ctx))


PLUGIN = apply
