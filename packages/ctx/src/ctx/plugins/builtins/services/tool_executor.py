"""``ctx.toolExecutor`` — one tool call, as a pluggable stage.

The turn engine delegates every tool execution to this service. The default
delegates straight back to the turn runner's stock implementation, so the row
exists as a seam: a plugin that provides its own ``toolExecutor`` can wrap,
log, sandbox, or replace how a single tool call runs without touching the turn
loop or the permission gate.

The executor receives the pending call and the turn runner; it yields the same
stream events the loop consumes (tool-call deltas, approval requests, results).
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

from ctx.plugins.plugin import plugin


class ToolExecutorService:
    """``ctx.toolExecutor`` — execute one pending tool call."""

    async def execute(self, pending: Any, *, runner: Any) -> AsyncIterator[Any]:
        """Run ``pending`` and yield its stream events.

        The stock implementation is the runner's own
        :meth:`~ctx.agent.turn._TurnRunner._run_one_tool_default`; a plugin that
        delegates to it keeps the default behaviour while adding its own
        cross-cutting concerns. The extension waterfalls
        (``tools_pre_execute`` / ``tools_post_execute`` / ``tools_result``)
        fire inside that default pipeline, so delegating here gets them for
        free.
        """
        async for event in runner._run_one_tool_default(pending):
            yield event


@plugin(name="toolExecutor")
def apply(ctx, config):
    ctx.provide("toolExecutor", ToolExecutorService())


PLUGIN = apply
