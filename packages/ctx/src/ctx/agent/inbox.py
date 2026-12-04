"""Two-lane inbox for messages the agent loop has not consumed yet.

``next_step`` messages are claimed mid-turn, between tool batches and before
the next model call. ``next_turn`` messages are claimed at turn boundaries.
The inbox is dependency-free: it stores whatever message objects callers hand
it, and conversion to protocol messages happens at the
:class:`~ctx.agent.loop.Agent` boundary.
"""

from __future__ import annotations

from collections import deque
from typing import Any

LANE_NEXT_STEP = "next_step"
LANE_NEXT_TURN = "next_turn"

_LANES = (LANE_NEXT_STEP, LANE_NEXT_TURN)


class Inbox:
    def __init__(self) -> None:
        self._lanes: dict[str, deque[Any]] = {lane: deque() for lane in _LANES}

    @staticmethod
    def _check_lane(lane: str) -> None:
        if lane not in _LANES:
            raise ValueError(f"unknown inbox lane {lane!r}; expected one of {_LANES}")

    def insert(self, lane: str, message: Any) -> None:
        self._check_lane(lane)
        self._lanes[lane].append(message)

    def claim(self, lane: str) -> list[Any]:
        """Remove and return every message queued on ``lane``, in order."""
        self._check_lane(lane)
        queued = self._lanes[lane]
        claimed = list(queued)
        queued.clear()
        return claimed

    def pending(self, lane: str) -> bool:
        self._check_lane(lane)
        return bool(self._lanes[lane])

    def clear(self) -> None:
        for queued in self._lanes.values():
            queued.clear()
