"""The product-neutral harness: loop, turns, sessions, tools, commands, SDK.

``ctx.agent`` owns the engine. The product layer (``ctx.code``) injects
everything engine-side: the system-prompt builder, the context loader, the tool
registry, and the user's configuration.

The names re-exported here are the ones call sites have always imported from
``ctx.agent``. They now live in :mod:`ctx.agent.commands` and
:mod:`ctx.plugins.event_contract`; this module keeps the historical import path
working rather than breaking every caller.

The re-exports are lazy: importing this package used to mount the whole plugin
kernel, so reaching any leaf like ``ctx.agent.context.skills`` through it cost
~550ms the leaf does not use. Submodule imports (``from ctx.agent import
revert``) are unaffected — they fall through to the real submodule.
"""

import importlib
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from ctx.agent.commands import CommandDef, CommandOutcome
    from ctx.agent.tools.schema_tool import OwnedTool
    from ctx.plugins.event_contract import AGENT_CHANGED, AGENT_START

# Historical import order, so a name exported by more than one source still
# resolves to the object the eager re-exports produced.
_SOURCES = ("ctx.agent.commands", "ctx.agent.tools.schema_tool", "ctx.plugins.event_contract")


def __getattr__(name: str) -> Any:
    for module_name in _SOURCES:
        module = importlib.import_module(module_name)
        if (value := getattr(module, name, None)) is not None:
            globals()[name] = value
            return value
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    return sorted(__all__)


__all__ = ["AGENT_CHANGED", "AGENT_START", "CommandDef", "CommandOutcome", "OwnedTool"]
