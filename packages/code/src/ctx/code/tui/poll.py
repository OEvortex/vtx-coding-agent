"""One background fetch at a time, for a contributor that refreshes itself.

A contributor is asked on every ticker pass, which is twenty times a second, and
each pass is on the frame's critical path. So the fetching is scheduled, never
awaited here: the tick returns, the frame keeps drawing, and the reply lands when
it lands. A second pass while the first is still out is dropped rather than
queued, because two identical reads answer the same question.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Coroutine
from typing import Any

log = logging.getLogger("ctx.code.tui.poll")


class Polled:
    """A value refreshed in the background, one fetch in flight at a time."""

    #: The in-flight task, or ``None``. Never read by the frame.
    _task: Any = None

    def kick(self, fetch: Callable[[], Coroutine[Any, Any, Any]]) -> None:
        """Run ``fetch`` in the background unless one is already running."""
        task = self._task
        if task is not None and not task.done():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            # No loop: a synchronous caller asked for a refresh. Doing nothing is
            # right — the next pass with a loop will fetch.
            log.debug("no running loop; refresh skipped")
            return
        self._task = loop.create_task(fetch())


__all__ = ["Polled"]
