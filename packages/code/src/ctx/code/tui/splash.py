"""The instant first frame.

``vx`` used to spend about a second importing ``ctx`` before a single cell was
painted, so the terminal sat empty. This module paints the same shell the app
paints (welcome line, rules, composer, hint row) using only ``ctx.code.tui``, and the
real frame simply replaces it once the runtime is up.
"""

from __future__ import annotations

from ctx.code.brand import ITALIC_BRAND, VERSION
from ctx.code.tui import footer
from ctx.code.tui.ext import seam
from ctx.term import ansi, chrome, theme
from ctx.term.canvas import Painter
from ctx.term.terminal import Terminal


@seam("splash.welcome")
def _welcome_rows(width: int) -> list[str]:
    """The welcome line, drawn without importing ``ctx.code.tui.blocks`` (~55 ms).

    ``blocks.Welcome`` renders exactly this; the splash is the one frame that
    must be on screen before anything else loads, so it repeats the two lines
    rather than paying for the block library first.
    """
    t = theme.current()
    return ansi.wrap(
        f"{t.subtitle_style}{ITALIC_BRAND}{ansi.RESET}"
        f"{t.dim_style} v{VERSION} · Run /help for commands{ansi.RESET}",
        width,
    )


@seam("splash.paint")
def paint(term: Terminal, *, cwd: str, note: str = "starting") -> Painter:
    """Draw the boot frame and return the painter it left behind."""
    theme.apply_theme()
    painter = Painter()
    rows, cols = term.size()
    cols = max(20, cols)
    rows = max(4, rows)

    composer, _caret = chrome.input_block("", 0, cols=cols, max_rows=1)
    hint = footer.hint_row(
        cols=cols,
        permission="",
        model="",
        effort="",
        context_used=0,
        context_total=None,
        workspace=cwd,
        branch=None,
        right=note,
    )
    foot = [*composer, chrome.rule(cols), hint]
    term.write(painter.paint(chrome.frame(_welcome_rows(cols), foot, rows=rows), cols, None))
    return painter
