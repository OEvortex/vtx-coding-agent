"""ctx-term — the product-neutral toolkit for building terminal UIs.

The pieces are layered so a host can import only what it paints with:

* :mod:`ctx.term.terminal` — raw mode, window size, the alternate screen.
* :mod:`ctx.term.keys` — stdin bytes to key events.
* :mod:`ctx.term.ansi` — cell widths, wrapping, clipping and SGR styles.
* :mod:`ctx.term.canvas` — absolute-row painting with a changed-row diff.
* :mod:`ctx.term.cache` — the paint generation a block's rows are keyed on.
* :mod:`ctx.term.theme` — fx's two palettes, and a slot map hosts can extend.
* :mod:`ctx.term.markdown`, :mod:`ctx.term.html`, :mod:`ctx.term.latex` —
  the renderers that turn source text into styled rows.
* :mod:`ctx.term.graphics` — images as cells (half block, quadrants, braille).
* :mod:`ctx.term.fuzzy`, :mod:`ctx.term.clipboard`, :mod:`ctx.term.formatting`
  — small helpers the rest of a UI leans on.

Nothing here imports the agent, the CLI, or an application's config; the
``ctx.code.tui`` package builds vx's transcript on top of this base.
"""

from __future__ import annotations

__all__ = [
    "ansi",
    "cache",
    "canvas",
    "clipboard",
    "formatting",
    "fuzzy",
    "graphics",
    "html",
    "keys",
    "latex",
    "markdown",
    "terminal",
    "theme",
]

__version__ = "0.1.0"
