"""Generic terminal chrome: rules, status lines, chips, pills and boot frames.

Every terminal UI draws the same handful of shapes — a rule above the composer,
a status row with a right-aligned note, a row of chips, a centred clickable
pill, and a boot frame that fills the screen while the real UI loads. None of
them carry product semantics: the host supplies the words and the colours come
from :mod:`ctx.term.theme`.

The layout is cell-accurate: widths are measured with :mod:`ctx.term.ansi`, so a
row clipped here never wraps a lone wide glyph onto the next line.
"""

from __future__ import annotations

from collections.abc import Sequence

from ctx.term import ansi
from ctx.term import theme as _theme
from ctx.term.composer import composer_rows, prompt_row


def rule(cols: int) -> str:
    """A full-width divider in the theme's divider slot."""
    t = _theme.current()
    bar = ansi.repeat("─", max(1, cols))
    return f"{t.divider_style}{bar}{ansi.RESET}"


def status_line(*, cols: int, left: str, right: str = "") -> str:
    """``left`` clipped into the width, ``right`` pinned to the right edge.

    The left side keeps whatever cells the right note leaves it; when the note
    is wider than the row the left side is clipped instead and the note is
    dropped, because half a status line is worse than a short one.
    """
    t = _theme.current()
    right_width = ansi.width(right)
    left_budget = cols - right_width - 1 if right and cols > right_width else cols
    left_text = ansi.clip_ellipsis(left, max(0, left_budget))
    row = f"{t.statusline_style}{left_text}{ansi.RESET}"
    if right:
        pad = cols - ansi.width(left_text) - right_width
        if pad > 0:
            row += " " * pad + f"{t.dim_style}{right}{ansi.RESET}"
        else:
            row = f"{t.statusline_style}{ansi.clip_ellipsis(left, cols)}{ansi.RESET}"
    return ansi.pad(row, cols) if ansi.width(row) < cols else ansi.clip(row, cols)


def centered_pill(label: str, *, cols: int, uri: str | None = None) -> str:
    """``label`` centred in a coloured pill, clickable when ``uri`` is set."""
    t = _theme.current()
    label = ansi.clip_ellipsis(label, max(1, cols - 2))
    text = f" {label} "
    left = max(0, (cols - ansi.width(text)) // 2)
    right = max(0, cols - ansi.width(text) - left)
    body = f"{t.tooltip_style}{text}{ansi.RESET}"
    if uri:
        body = ansi.osc8(uri, body)
    return " " * left + body + " " * right


def chip_row(chips: Sequence[str], *, cols: int, hint: str = "", marker: str = "⧉ ") -> str:
    """A row of ``marker``-prefixed chips, with a dim ``hint`` after them."""
    t = _theme.current()
    text = "  ".join(f"{marker}{chip}" for chip in chips)
    body = f"{text}   {ansi.DIM_OFF}{hint}" if text and hint else text or hint
    return ansi.clip_ellipsis(f"  {t.tag_style}{body}{ansi.RESET}", cols)


def composer_block(
    text: str,
    cursor: int,
    *,
    cols: int,
    max_rows: int,
    prompt: str | None = None,
    above: Sequence[str] = (),
    secret: bool = False,
    scroll: int | None = None,
) -> tuple[list[str], tuple[int, int] | None]:
    """Rules, an optional prompt label, extra rows, the composer, and the caret.

    Returns the rows and the caret's ``(row, column)`` inside them, or ``None``
    when a pinned window leaves the caret off screen. ``above`` is for a host's
    own strip, such as a row of attachments, that belongs between the prompt and
    the text.
    """
    rows = [rule(cols)]
    if prompt is not None:
        rows.append(prompt_row(prompt, cols))
    rows.extend(above)
    composer, caret_row, caret_col = composer_rows(
        text, cursor, cols, max_rows, secret=secret, scroll=scroll
    )
    at = len(rows)
    rows.extend(composer)
    caret: tuple[int, int] | None = (
        None if caret_row < 0 or caret_row >= len(composer) else (at + caret_row, caret_col)
    )
    return rows, caret


def frame(head: Sequence[str], foot: Sequence[str], *, rows: int) -> list[str]:
    """Top-align ``head`` above ``foot`` and clip or pad to exactly ``rows``.

    A boot frame and the real frame are the same shape: content grows downward
    from the head, the composer owns the last rows, and the result is always
    the terminal's height so a repaint never scrolls the screen.
    """
    rows = max(1, rows)
    area = max(1, rows - len(foot))
    body = list(head)[:area]
    body += [""] * (area - len(body))
    out = body + list(foot)
    if len(out) > rows:
        return out[:rows]
    return [*out, *([""] * (rows - len(out)))]
