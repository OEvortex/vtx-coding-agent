"""A neutral text composer: wrapping, a caret, and a paged window.

The composer owns nothing about the product it is embedded in. It lays a text
buffer out into visual rows against a cell width, remembers where the caret
lands after a wrap, and keeps the caret visible when the buffer is taller than
the box it is drawn in. A host can paint those rows with :mod:`ctx.term.canvas`
and drive them from :class:`Composer`, which holds the buffer, the caret and the
submitted history.

The prompt glyph and its two-cell continuation are the only chrome here; a host
that wants a different prompt passes one to :func:`composer_rows`.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from ctx.term import ansi

#: The prompt glyph on the first composer row.
PROMPT = "❯ "
#: Two spaces align a wrapped row under the text, past the glyph.
CONTINUATION = "  "
#: Cells the prompt and continuation occupy.
INDENT = 2


def wrap_input(text: str, cols: int, *, indent: int = INDENT) -> list[tuple[int, int]]:
    """Split ``text`` into visual rows; each row is a ``(start, end)`` range."""
    usable = max(1, cols - indent)
    rows: list[tuple[int, int]] = []
    start = 0
    used = 0
    i = 0
    for ch in text:
        if ch == "\n":
            rows.append((start, i))
            i += 1
            start = i
            used = 0
            continue
        cw = ansi.char_width(ch)
        if cw and used + cw > usable:
            rows.append((start, i))
            start = i
            used = 0
        used += cw
        i += 1
    rows.append((start, i))
    return rows


def cursor_visual(text: str, cursor: int, cols: int, *, indent: int = INDENT) -> tuple[int, int]:
    """``(visual row index, terminal column 0-based)`` of the caret."""
    rows = wrap_input(text, cols, indent=indent)
    for index, (start, end) in enumerate(rows):
        if cursor <= end:
            prefix = text[start:cursor]
            return index, indent + ansi.width(prefix)
    last_start = rows[-1][0]
    return len(rows) - 1, indent + ansi.width(text[last_start:cursor])


def composer_window(
    text: str, cursor: int, cols: int, max_rows: int, *, indent: int = INDENT
) -> tuple[int, int, int]:
    """``(total rows, caret row, first row that keeps the caret visible)``.

    A composer can hold more lines than it shows, so paging inside it needs the
    same numbers the drawing code uses.
    """
    rows = wrap_input(text, cols, indent=indent)
    caret_row, _ = cursor_visual(text, cursor, cols, indent=indent)
    visible = max(1, max_rows)
    total = len(rows)
    if total <= visible:
        return total, caret_row, 0
    return total, caret_row, max(0, min(caret_row - visible + 1, total - visible))


def composer_rows(
    text: str,
    cursor: int,
    cols: int,
    max_rows: int,
    *,
    secret: bool = False,
    scroll: int | None = None,
    prompt: str = PROMPT,
    continuation: str = CONTINUATION,
    indent: int = INDENT,
) -> tuple[list[str], int, int]:
    """Styled composer rows plus the caret's ``(row, column)`` inside them.

    ``scroll`` pins the first visible row; ``None`` follows the caret. When the
    pinned window does not contain the caret its row comes back negative, which
    the caller reads as "hide the cursor".
    """
    if secret:
        # A pasted secret must not echo; the caret still sits after the mask.
        text = "•" * len(text)
    visible = max(1, max_rows)
    total, cur_row, follow = composer_window(text, cursor, cols, max_rows, indent=indent)
    _, cur_col = cursor_visual(text, cursor, cols, indent=indent)
    first = follow
    if scroll is not None and total > visible:
        first = max(0, min(scroll, total - visible))
    rows = wrap_input(text, cols, indent=indent)
    window = rows[first : first + visible]
    out: list[str] = []
    for index, (start, end) in enumerate(window):
        prefix = prompt if first + index == 0 else continuation
        out.append(prefix + text[start:end])
    while len(out) < visible:
        out.append("")
    return out, cur_row - first, cur_col


def prompt_row(label: str, cols: int) -> str:
    """A dim question row above a one-line prompt."""
    from ctx.term import theme as _theme

    t = _theme.current()
    return f"  {t.dim_style}{ansi.clip_ellipsis(label, max(1, cols - 2))}{ansi.RESET}"


@dataclass
class Composer:
    """An editable text buffer with a caret and a submitted-prompt history.

    The state is plain data: a host owns rendering (via :func:`composer_rows`)
    and key dispatch, and calls the matching method. ``submit`` records the
    buffer in ``history`` and clears it, so the up arrow can walk back through
    what was sent.
    """

    text: str = ""
    cursor: int = 0
    history: list[str] = field(default_factory=list)
    #: Index into ``history`` while walking it, else ``None``.
    _history_index: int | None = field(default=None, repr=False)
    #: The buffer as it stood before the first up, restored on the way back.
    _draft: str = field(default="", repr=False)

    # -- reading -----------------------------------------------------------

    @property
    def empty(self) -> bool:
        return not self.text

    def take(self) -> tuple[str, str]:
        """Split the buffer at the caret: ``(before, after)``."""
        return self.text[: self.cursor], self.text[self.cursor :]

    # -- editing -----------------------------------------------------------

    def set(self, text: str, cursor: int | None = None) -> None:
        self.text = text
        self.cursor = len(text) if cursor is None else max(0, min(cursor, len(text)))
        self._history_index = None

    def insert(self, chunk: str) -> None:
        before, after = self.take()
        self.text = before + chunk + after
        self.cursor += len(chunk)
        self._history_index = None

    def backspace(self) -> bool:
        if self.cursor == 0:
            return False
        before, after = self.take()
        self.text = before[:-1] + after
        self.cursor -= 1
        self._history_index = None
        return True

    def delete(self) -> bool:
        if self.cursor >= len(self.text):
            return False
        before, after = self.take()
        self.text = before + after[1:]
        self._history_index = None
        return True

    def clear(self) -> None:
        self.text = ""
        self.cursor = 0
        self._history_index = None
        self._draft = ""

    # -- movement ----------------------------------------------------------

    def move(self, delta: int) -> bool:
        target = max(0, min(self.cursor + delta, len(self.text)))
        moved = target != self.cursor
        self.cursor = target
        return moved

    def left(self) -> bool:
        return self.move(-1)

    def right(self) -> bool:
        return self.move(1)

    def line_start(self) -> bool:
        start = self.text.rfind("\n", 0, self.cursor) + 1
        moved = start != self.cursor
        self.cursor = start
        return moved

    def line_end(self) -> bool:
        end = self.text.find("\n", self.cursor)
        end = len(self.text) if end < 0 else end
        moved = end != self.cursor
        self.cursor = end
        return moved

    def word_left(self) -> bool:
        pos = self.cursor
        while pos > 0 and not (self.text[pos - 1].isalnum() or self.text[pos - 1] == "_"):
            pos -= 1
        while pos > 0 and (self.text[pos - 1].isalnum() or self.text[pos - 1] == "_"):
            pos -= 1
        moved = pos != self.cursor
        self.cursor = pos
        return moved

    def word_right(self) -> bool:
        n = len(self.text)
        pos = self.cursor
        while pos < n and (self.text[pos].isalnum() or self.text[pos] == "_"):
            pos += 1
        while pos < n and not (self.text[pos].isalnum() or self.text[pos] == "_"):
            pos += 1
        moved = pos != self.cursor
        self.cursor = pos
        return moved

    # -- history -----------------------------------------------------------

    def submit(self) -> str:
        """Record the buffer as history and clear the composer."""
        sent = self.text
        if sent.strip() and (not self.history or self.history[-1] != sent):
            self.history.append(sent)
        self.clear()
        return sent

    def history_prev(self) -> bool:
        if not self.history:
            return False
        if self._history_index is None:
            self._draft = self.text
            self._history_index = len(self.history)
        if self._history_index == 0:
            return False
        self._history_index -= 1
        self._apply_history()
        return True

    def history_next(self) -> bool:
        if self._history_index is None:
            return False
        self._history_index += 1
        if self._history_index >= len(self.history):
            self._history_index = None
            self.text = self._draft
            self.cursor = len(self.text)
            return True
        self._apply_history()
        return True

    def _apply_history(self) -> None:
        assert self._history_index is not None
        self.text = self.history[self._history_index]
        self.cursor = len(self.text)
