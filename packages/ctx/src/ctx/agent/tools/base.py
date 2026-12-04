import asyncio
from abc import ABC, abstractmethod
from typing import Any, Protocol, runtime_checkable

from pydantic import BaseModel

from ctx.protocol.types import ToolResult


@runtime_checkable
class CodemodeWiredTool(Protocol):
    """The wiring surface the runtime uses to point ``codemode`` at a live session.

    Declared in the harness so :mod:`ctx.agent.runtime` can recognise the
    session-wired tools by shape. The tools themselves ship in the product
    package (:mod:`ctx.code.tools`), and the harness never imports a
    product, so an ``isinstance`` against the concrete class is not available.
    """

    tool_source: Any
    extensions: Any
    permission: Any

    def refresh(self) -> None: ...


@runtime_checkable
class ToolSearchWiredTool(Protocol):
    """The wiring surface for ``tool_search``. See :class:`CodemodeWiredTool`."""

    tool_source: Any
    activate: Any


class BaseTool[T: BaseModel](ABC):
    # UI model for tool blocks:
    # - format_call(params): short call text shown on the tool header
    # - ToolResult.ui_summary: one-line result summary appended to that header
    # - ToolResult.ui_details: multiline result body shown below the header
    # - format_preview(params): approval-time preview shown before execution
    name: str
    params: type[T]
    description: str
    mutating: bool = True
    #: Whether this tool is safe to run concurrently with sibling tool calls
    #: from the same assistant turn. Opt in only for genuinely side-effect-free
    #: reads (``read``, ``grep``, ``find``, ``web``): mutating, interactive, and
    #: shared-state tools stay serial so their ordering and UI stay predictable.
    parallel_safe: bool = False
    tool_icon: str = "→"
    prompt_guidelines: tuple[str, ...] = ()
    needs_approval: bool = False
    """Set by SDK users via ``@tool(needs_approval=True)``.
    The SDK runner pauses the run for human approval when this is True."""
    _ui_block: type | None = None
    """Optional Textual widget class the TUI instantiates instead of the
    default :class:`ctx.term.blocks.ToolBlock` for this tool. Subclasses
    must accept the same ``__init__`` kwargs as ``ToolBlock`` plus the
    optional ``tool`` kwarg (the bound :class:`BaseTool` instance, for
    introspection). The chat log sets ``block.tool`` after construction
    so custom blocks can call back into the tool (``self.tool.format_call``,
    ``self.tool.format_preview``, etc.)."""

    @property
    def ui_block(self) -> type | None:
        """The Textual widget class the TUI uses for this tool's log block."""
        return self._ui_block

    @abstractmethod
    async def execute(
        self, params: T, cancel_event: asyncio.Event | None = None
    ) -> ToolResult: ...

    async def finalize_content(self, result: Any) -> Any | None:
        """Tool-owned result finalization (the dsh ``finalizeContent`` stage).

        Called by the turn runner after the tool produces its result and
        before the post-execute stage. Return a replacement result object to
        rewrite what the model sees, or ``None`` to keep the original. The
        default is a no-op; override only when the tool owns result shaping
        (e.g. pruning, redaction, truncation). May be sync or async — the
        runner awaits awaitables.
        """
        return None

    def format_call(self, params: T) -> str:
        data = params.model_dump(exclude_none=True)
        if not data:
            return ""
        parts = [f"{k}={v}" for k, v in data.items()]
        return " / ".join(parts)

    def format_preview(self, params: T) -> str | None:
        """Extended preview shown only during approval prompts. Returns None by default."""
        return None
