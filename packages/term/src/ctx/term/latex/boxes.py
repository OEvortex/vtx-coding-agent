"""A tiny 2D box-layout engine for display math — the terminal analogue of
KaTeX's box model.

KaTeX lays math out as nested *boxes* (an hbox of atoms, a fraction is a
vertical stack with a rule at its baseline). A terminal cell grid can do the
same: a :class:`Box` is a rectangle of rows plus the index of the row that
sits on the surrounding baseline. :func:`hbox` aligns a row of boxes on that
shared baseline; :func:`frac_box` stacks a numerator over a rule over a
denominator.

The KaTeX-specific pieces live here too: :func:`spacer_box` is the *glue*
(fixed-width inter-atom spacing), :func:`delimited_box` wraps a box in
left/right delimiters that stretch over its rows (as far as a monospace grid
allows), :func:`binomial_box` is ``\\binom``, :func:`vbox` stacks boxes
vertically, and :func:`align_box` builds ``&``-aligned rows.

Padding uses non-breaking spaces so markdown's whitespace collapsing cannot
destroy the alignment.
"""

from __future__ import annotations

from dataclasses import dataclass

#: Padding is NBSP: ``ansi.wrap`` (and ``str.strip``) squash ordinary runs of
#: spaces, which would silently wreck a centred numerator.
_NBSP = "\u00a0"
#: The fraction rule — U+2500, KaTeX ``\frac`` rule weight.
_RULE = "─"
#: Overline / underline rule, same weight as fraction rule.
_OVER_RULE = "─"

#: Horizontal glue widths, in cells (KaTeX ``\,`` ``\:`` ``\;`` ``\thinspace``
#: ``\medspace`` ``\thickspace`` and the around-relations gaps).
_THIN_SPACE = 1
_MED_SPACE = 2
_THICK_SPACE = 3

#: Pieces used to stretch a delimiter over multiple rows: top, middle, bottom.
_TALL_DELIMS = {
    "(": ("⎛", "⎜", "⎝"),
    ")": ("⎞", "⎟", "⎠"),
    "[": ("⎡", "⎢", "⎣"),
    "]": ("⎤", "⎥", "⎦"),
    "{": ("⎧", "⎨", "⎩"),
    "}": ("⎫", "⎬", "⎭"),
    "│": ("│", "│", "│"),
    "‖": ("‖", "‖", "‖"),
    "|": ("│", "│", "│"),
}


@dataclass
class Box:
    """A rectangle of rows; ``baseline`` is the row that meets surrounding text."""

    lines: list[str]
    baseline: int = 0

    @property
    def width(self) -> int:
        return max((len(line) for line in self.lines), default=0)

    @property
    def height(self) -> int:
        return len(self.lines)


def text_box(text: str) -> Box:
    return Box([text], 0)


def spacer_box(width: int) -> Box:
    """Fixed-width horizontal glue: a row of NBSPs. ``width <= 0`` is a no-op."""
    if width <= 0:
        return Box([""], 0)
    return Box([_NBSP * width], 0)


def thin_space() -> Box:
    return spacer_box(_THIN_SPACE)


def med_space() -> Box:
    return spacer_box(_MED_SPACE)


def thick_space() -> Box:
    return spacer_box(_THICK_SPACE)


def _pad_right(line: str, width: int) -> str:
    return line + _NBSP * (width - len(line))


def _centre(line: str, width: int) -> str:
    gap = max(0, width - len(line))
    left = gap // 2
    return _NBSP * left + line + _NBSP * (gap - left)


def hbox(boxes: list[Box]) -> Box:
    """Concatenate boxes left-to-right, aligning them on one baseline."""
    live = [b for b in boxes if b.width > 0 or b.height > 1]
    if not live:
        return Box([""], 0)
    baseline = max(b.baseline for b in live)
    below = max(b.height - 1 - b.baseline for b in live)
    height = baseline + 1 + below
    rows = [""] * height
    for box in live:
        top = baseline - box.baseline
        for r in range(height):
            src = r - top
            line = box.lines[src] if 0 <= src < box.height else ""
            rows[r] += _pad_right(line, box.width)
    return Box(rows, baseline)


def vbox(boxes: list[Box], gap: int = 0) -> Box:
    """Stack boxes top-to-bottom (KaTeX ``vlist``).

    ``gap`` inserts blank rows between consecutive boxes. The result's baseline
    is the baseline of the *last* box — the natural choice for display rows.
    """
    live = [b for b in boxes if b.height > 0]
    if not live:
        return Box([""], 0)
    above = 0
    for box in live[:-1]:
        above += box.height + gap
    last = live[-1]
    baseline_offset = above + last.baseline
    below = last.height - 1 - last.baseline
    height = above + last.height + below
    lines = [""] * height
    width = 0
    top = 0
    for box in live:
        for r, line in enumerate(box.lines):
            row = top + r
            lines[row] += _pad_right(line, box.width)
        top += box.height + gap
    width = max((len(line) for line in lines), default=0)
    lines = [_pad_right(line, width) for line in lines]
    return Box(lines, baseline_offset)


def frac_box(numerator: Box, denominator: Box) -> Box:
    """A numerator over a rule over a denominator, baseline on the rule."""
    width = max(numerator.width, denominator.width, 1)
    lines = [_centre(line, width) for line in numerator.lines]
    lines.append(_RULE * width)
    lines.extend(_centre(line, width) for line in denominator.lines)
    return Box(lines, numerator.height)


def rule_box(width: int, height: int = 1) -> Box:
    """A solid rule box (KaTeX ``\\rule`` / fraction bar primitive)."""
    w = max(1, width)
    h = max(1, height)
    return Box([_RULE * w for _ in range(h)], 0)


def overline_box(body: Box) -> Box:
    """Draw a rule above ``body`` (KaTeX ``\\overline``)."""
    width = max(body.width, 1)
    lines = [_OVER_RULE * width] + [_pad_right(line, width) for line in body.lines]
    return Box(lines, body.baseline + 1)


def underline_box(body: Box) -> Box:
    """Draw a rule below ``body`` (KaTeX ``\\underline``)."""
    width = max(body.width, 1)
    lines = [_pad_right(line, width) for line in body.lines] + [_OVER_RULE * width]
    return Box(lines, body.baseline)


def stack_box(top: Box, bottom: Box) -> Box:
    """Centre ``top`` over ``bottom`` (used for ``\\sum``-style limits)."""
    width = max(top.width, bottom.width)
    lines = [_centre(line, width) for line in top.lines]
    lines.extend(_centre(line, width) for line in bottom.lines)
    return Box(lines, top.height)


def _pad_box(box: Box, width: int) -> Box:
    """Right-pad every line of ``box`` to ``width`` cells (NBSP)."""
    if box.width >= width:
        return box
    return Box([_pad_right(line, width) for line in box.lines], box.baseline)


def _stretch_delim(ch: str, rows: int) -> list[str]:
    """One-cell-wide delimiter stretched over ``rows`` cell rows."""
    if rows <= 0:
        return [""]
    if rows == 1:
        return [ch]
    pieces = _TALL_DELIMS.get(ch)
    if pieces is None:
        # Not stretchable: repeat the glyph; it stays readable in a monospace grid.
        return [ch] * rows
    top, mid, bottom = pieces
    if rows == 2:
        return [top, bottom]
    return [top] + [mid] * (rows - 2) + [bottom]


def delimited_box(body: Box, left: str = "(", right: str = ")") -> Box:
    """Wrap ``body`` in left/right delimiters stretched over its height.

    The delimiters sit on the body's baseline, so the result keeps the body's
    own baseline and gains the two delimiter columns.
    """
    height = body.height
    if height <= 0:
        return hbox([text_box(left), Box([""], 0), text_box(right)])
    lcol = _stretch_delim(left, height)
    rcol = _stretch_delim(right, height)
    lines = []
    for r in range(height):
        src = body.lines[r] if r < body.height else ""
        lines.append(lcol[r] + _pad_right(src, body.width) + rcol[r])
    return Box(lines, body.baseline)


def binomial_box(top: Box, bottom: Box, parens: bool = True) -> Box:
    """``\\binom{top}{bottom}``: two rows inside (optionally) parentheses."""
    width = max(top.width, bottom.width, 1)
    lines = [_centre(line, width) for line in top.lines]
    lines.append(_RULE * width)
    lines.extend(_centre(line, width) for line in bottom.lines)
    stack = Box(lines, top.height)
    if not parens:
        return stack
    return delimited_box(stack)


#: The radical vinculum — U+203E overline, drawn over the radicand only.
_VINCULUM = "‾"


def sqrt_box(body: Box, index: str = "") -> Box:
    """``\\sqrt{body}`` / ``\\sqrt[index]{body}`` as a cell grid.

    The vinculum runs over the radicand on its own top row, the radical sign
    occupies the column left of the body (``√`` on the body's first row, ``│``
    below it when the body stacks — a fraction, say), and a root index sits
    in the notch above the sign, superscript-style:

    ``\\sqrt{x+1}``::

         ‾‾‾
        √x + 1   (spaces shown; padding is NBSP)

    ``\\sqrt[3]{\\frac{a}{b}}`` keeps the fraction stacked inside, and the
    result's baseline is the body's baseline shifted down by the vinculum
    row, so ``y + \\sqrt{x}`` aligns on one shared baseline in an hbox.
    """
    index = index.strip()
    index_w = len(index)
    width = max(body.width, 1)
    top = index + _NBSP + _VINCULUM * width
    lines = [top]
    for r, line in enumerate(body.lines):
        sign = "√" if r == 0 else "│"
        lines.append(_NBSP * index_w + sign + _pad_right(line, width))
    if body.height == 0:
        lines.append(_NBSP * index_w + "√" + _NBSP * width)
    return Box(lines, body.baseline + 1)


#: Alias matching the TeX name for the construct.
radical_box = sqrt_box


def align_box(rows: list[list[Box]]) -> Box:
    """``&``-alignment columns: cells in a column share one width.

    Each row is an ``hbox`` of its cells padded to the column width, and the
    rows are stacked on a shared baseline — so ``&`` tabs line up across rows
    even when cells have different heights.
    """
    if not rows:
        return Box([""], 0)
    count = max(len(row) for row in rows)
    widths = [0] * count
    for row in rows:
        for i, cell in enumerate(row):
            widths[i] = max(widths[i], cell.width)
    row_boxes = []
    for row in rows:
        cells = [
            _pad_box(cell, widths[i])
            for i, cell in enumerate(row + [Box([""], 0)] * (count - len(row)))
        ]
        row_boxes.append(hbox(cells))
    return vbox(row_boxes)
