"""How many cells this terminal gives the glyphs the whole frame is drawn with.

Every rule, separator and box in the interface is an East-Asian-Ambiguous
character (``·``, ``─``, ``│``, ``→``, ``●``). A terminal set to draw those
double turns an 80-cell rule into 160 cells and wraps the pane, and no
environment variable says which terminals do it -- so the terminal is asked,
once, before anything is laid out.

The answer is remembered per terminal (see ``prefs.ambiguous_width``): asking
costs a round trip, and a terminal that never replies costs the probe's whole
timeout, which should not be paid again on every start.
"""

from __future__ import annotations

from typing import Any

from ctx.code import prefs
from ctx.code.tui.ext import seam
from ctx.term import ansi


@seam("width.resolve")
def resolve(term: Any) -> bytes:
    """Pin the width policy from a measurement, or from what was remembered.

    Returns any bytes that arrived while the terminal was being asked, which
    belong to the key decoder and not to the trash.
    """
    if ansi.ambiguous_pinned():
        return b""
    ident = prefs.terminal_identity()
    remembered = prefs.ambiguous_width(ident)
    if remembered is not None:
        # 0 records a terminal that never answered: keep the locale heuristic
        # and, more to the point, do not wait for it again.
        if remembered:
            ansi.set_ambiguous(remembered == 2)
        return b""
    width, leftover = term.probe_ambiguous()
    if width is not None:
        ansi.set_ambiguous(width == 2)
    prefs.set_ambiguous_width(ident, 0 if width is None else width)
    return leftover
