"""vx's transcript viewport: the neutral viewport bound to this agent's blocks.

The cache, the scroll anchor and the window arithmetic live in
:mod:`ctx.term.viewport`. This module is only the wiring: it teaches the
toolkit how much air vx leaves between blocks, which block is the pinned
welcome banner, and what marker stands in for rows a history limit dropped.
"""

from __future__ import annotations

from ctx.code.tui import blocks
from ctx.code.tui import ext as _ext
from ctx.term.viewport import Block as _Block
from ctx.term.viewport import Viewport as _Viewport


class Viewport(_Viewport):
    """A :class:`ctx.term.viewport.Viewport` for vx's transcript."""

    def __init__(self) -> None:
        super().__init__(
            spacing=blocks.spacing,
            pinned=lambda block: isinstance(block, blocks.Welcome),
            fold=lambda dropped: blocks.HistoryFold(dropped=dropped),
        )

    def add(self, block: _Block) -> None:
        """Add a block, and let a patch rewrite the rows it draws.

        Binding here rather than in every block keeps the transform in one
        place: a plugin that wants a timestamp in front of every notice patches
        the transcript, not each block class.
        """
        _ext.bind_block(block)
        super().add(block)
