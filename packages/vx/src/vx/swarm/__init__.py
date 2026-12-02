"""Swarm support for vx: a shared board and the agents that talk on it."""

from __future__ import annotations

from vx.swarm.board import Board, MemberRow, Post, format_mention, render_posts
from vx.swarm.engine import (
    MAX_ACTIVITY,
    MAX_MEMBERS,
    ActivityEvent,
    Member,
    SwarmEngine,
    SwarmError,
    close_all_engines,
    current_engine,
    engine_for,
    forget_engine,
    peek_engine,
)
from vx.swarm.mentions import ALL, COORDINATOR, addressed, group_of

__all__ = [
    "ALL",
    "COORDINATOR",
    "MAX_ACTIVITY",
    "MAX_MEMBERS",
    "ActivityEvent",
    "Board",
    "Member",
    "MemberRow",
    "Post",
    "SwarmEngine",
    "SwarmError",
    "addressed",
    "close_all_engines",
    "current_engine",
    "engine_for",
    "forget_engine",
    "format_mention",
    "group_of",
    "peek_engine",
    "render_posts",
]
