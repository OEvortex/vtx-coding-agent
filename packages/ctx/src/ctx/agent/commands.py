"""Slash-command descriptors shared by the agent runtime, the agents system,
and the SDK.

A command is a name plus a handler that runs without a model turn. The agent
runtime composes the active set (built-ins plus the active agent's local
commands) and the TUI routes whatever the built-ins did not claim.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any


@dataclass
class CommandOutcome:
    """What a slash command returns to the runtime."""

    output: str = ""
    success: bool = True
    exit_after: bool = False  # True for a command that should end the session


@dataclass
class CommandDef:
    """A slash command an agent or a plugin registered."""

    name: str
    description: str = ""
    handler: Callable[..., Any] | None = None
    owner: str = ""
    #: Whether the command's argument is passed raw rather than as one string.
    submit_on_select: bool = True


def wrap_command_handler(handler: Callable[..., Any]) -> Callable[..., Any]:
    """Wrap a command handler so its return is a :class:`CommandOutcome`.

    A handler written ``lambda args: "hi"`` returns a string; one written
    ``lambda args: CommandOutcome(output="hi")`` returns the outcome directly.
    Both spellings are in the wild, so the string is lifted rather than rejected.
    """

    def run(*args: Any, **kwargs: Any) -> CommandOutcome:
        result = handler(*args, **kwargs)
        if isinstance(result, CommandOutcome):
            return result
        return CommandOutcome(output="" if result is None else str(result))

    return run


__all__ = ["CommandDef", "CommandOutcome", "wrap_command_handler"]
