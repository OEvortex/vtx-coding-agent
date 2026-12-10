"""ctx-term — the product-neutral toolkit for building terminal UIs.

The pieces are layered so a host can import only what it paints with:

* :mod:`ctx.term.terminal` — raw mode, window size, the alternate screen.
* :mod:`ctx.term.keys` — stdin bytes to key events.
* :mod:`ctx.term.ansi` — cell widths, wrapping, clipping and SGR styles.
* :mod:`ctx.term.canvas` — absolute-row painting with a changed-row diff.
* :mod:`ctx.term.cache` — the paint generation a block's rows are keyed on.
* :mod:`ctx.term.theme` — vx's two palettes, and a slot map hosts can extend.
* :mod:`ctx.term.markdown`, :mod:`ctx.term.html`, :mod:`ctx.term.latex` —
  the renderers that turn source text into styled rows.
* :mod:`ctx.term.genui` — generative UI: a model-streamed declarative
  program (components, ``$variables``, ``@functions``) parsed incrementally
  and painted as rows, with a keyboard runtime for its inputs.
* :mod:`ctx.term.graphics` — images as cells (half block, quadrants, braille);
  needs the ``graphics`` extra (Pillow), everything else here is stdlib-only.
* :mod:`ctx.term.layout` — flex/grid rectangle allocation in cells; hosts
  paint each widget into the rectangle they are given.
* :mod:`ctx.term.composer` — a neutral text composer: wrapping, a caret,
  built-in scrolling for large buffers, and a paged window;
  :class:`ctx.term.composer.Composer` holds the editable buffer.
* :mod:`ctx.term.menu` — a neutral picker menu: items, a scrolling window, and
  three-column rows; :class:`ctx.term.menu.Menu` holds the selection and query.
* :mod:`ctx.term.viewport` — a block viewport: the row cache, the scroll
  anchor, search and the visible window against a :class:`ctx.term.viewport.Block`
  protocol; the host supplies spacing, pinned blocks and the fold marker.
* :mod:`ctx.term.chrome` — the frame every terminal UI repeats: rules, a
  status line, chips, a centred clickable pill, the composer block and a boot
  frame that fills the screen while the real UI loads.
* :mod:`ctx.term.fuzzy`, :mod:`ctx.term.clipboard`, :mod:`ctx.term.formatting`
  — small helpers the rest of a UI leans on.

Nothing here imports the agent, the CLI, or an application's config. This is
only the skeleton a terminal UI is built from; the agent-facing transcript,
composer, sidebar and panels live in the product's own ``ctx.code.tui``
package.

Submodules load lazily, numpy/torch style, so the short form works after a
plain package import::

    import ctx.term as term

    term.markdown.render("# Hi", 40)
    term.latex.render(r"$\\alpha$", 40)
    term.html.render("<p>hi</p>", 40)

``from ctx.term import markdown`` keeps working too — both spellings load
the same submodule, on first touch.
"""

from __future__ import annotations

import importlib as _importlib
from typing import Any as _Any

__all__ = [
    "ansi",
    "cache",
    "canvas",
    "chrome",
    "clipboard",
    "composer",
    "formatting",
    "fuzzy",
    "genui",
    "graphics",
    "html",
    "keys",
    "latex",
    "layout",
    "markdown",
    "menu",
    "terminal",
    "theme",
    "viewport",
]

__version__ = "2.0.0"


def __getattr__(name: str) -> _Any:
    # Lazy submodule loading (PEP 562): term.markdown, term.canvas, ...
    # resolve on first touch instead of needing a separate import line.
    if name in __all__:
        module = _importlib.import_module(f".{name}", __name__)
        globals()[name] = module
        return module
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    return sorted([*__all__, *[k for k in globals() if not k.startswith("_")]])
