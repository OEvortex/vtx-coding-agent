"""A neutral text composer: wrapping, a caret, and a paged window.

The composer owns nothing about the product it is embedded in. It lays a text
buffer out into visual rows against a cell width, remembers where the caret
lands after a wrap, and keeps the caret visible when the buffer is taller than
the box it is drawn in. A host can paint those rows with :mod:`ctx.term.canvas`
and drive them from :class:`Composer`, which holds the buffer, the caret and the
submitted history.

Scrolling large content is built in: :class:`Composer` remembers its scroll
offset and its last rendered ``(cols, max_rows)`` view. Rendering follows the
caret until the host calls ``scroll.up()``/``scroll.down()`` (or sets ``scroll``),
which *pins* the window; the next edit or caret move unpins it and following
resumes. Hosts that prefer to own the offset keep using :func:`render_rows`
with its ``scroll`` argument, which behaves exactly as before.

The prompt glyph and its two-cell continuation are the only chrome here; a host
that wants a different prompt passes one to :func:`render_rows`.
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


def caret_visual(text: str, cursor: int, cols: int, *, indent: int = INDENT) -> tuple[int, int]:
    """``(visual row index, terminal column 0-based)`` of the caret."""
    rows = wrap_input(text, cols, indent=indent)
    for index, (start, end) in enumerate(rows):
        if cursor <= end:
            prefix = text[start:cursor]
            return index, indent + ansi.width(prefix)
    last_start = rows[-1][0]
    return len(rows) - 1, indent + ansi.width(text[last_start:cursor])


def caret_window(
    text: str, cursor: int, cols: int, max_rows: int, *, indent: int = INDENT
) -> tuple[int, int, int]:
    """``(total rows, caret row, first row that keeps the caret visible)``.

    A composer can hold more lines than it shows, so paging inside it needs the
    same numbers the drawing code uses.
    """
    rows = wrap_input(text, cols, indent=indent)
    caret_row, _ = caret_visual(text, cursor, cols, indent=indent)
    visible = max(1, max_rows)
    total = len(rows)
    if total <= visible:
        return total, caret_row, 0
    return total, caret_row, max(0, min(caret_row - visible + 1, total - visible))


def clamp_scroll(text: str, cols: int, max_rows: int, scroll: int, *, indent: int = INDENT) -> int:
    """Clamp a first-visible-row offset to the range ``text`` can scroll."""
    total = len(wrap_input(text, cols, indent=indent))
    return max(0, min(int(scroll), max(0, total - max(1, max_rows))))


def _with_scrollbar(rows: list[str], cols: int, first: int, total: int, visible: int) -> list[str]:
    """Overlay ▲/▼/↕ in the last cell of each row when content is off-screen."""
    if total <= visible or visible <= 0:
        return rows
    markers = [" "] * visible
    if first > 0 and first + visible < total:
        markers[0], markers[-1] = "▲", "▼"
        if visible == 1:
            markers[0] = "↕"
    elif first > 0:
        markers[0] = "▲"
    else:
        markers[-1] = "▼"
    out = []
    for i, row in enumerate(rows[:visible]):
        marker = markers[i] if i < len(markers) else " "
        out.append(ansi.pad(ansi.clip(row, max(0, cols - 1)), max(0, cols - 1)) + marker)
    return out


def render_rows(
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
    scrollbar: bool = False,
) -> tuple[list[str], int, int]:
    """Styled composer rows plus the caret's ``(row, column)`` inside them.

    ``scroll`` pins the first visible row; ``None`` follows the caret. When the
    pinned window does not contain the caret its row comes back negative, which
    the caller reads as "hide the cursor". ``scrollbar`` marks the last cell
    with ▲/▼ when rows are scrolled out of view.
    """
    if secret:
        # A pasted secret must not echo; the caret still sits after the mask.
        text = "•" * len(text)
    visible = max(1, max_rows)
    total, cur_row, follow = caret_window(text, cursor, cols, max_rows, indent=indent)
    _, cur_col = caret_visual(text, cursor, cols, indent=indent)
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
    if scrollbar:
        out = _with_scrollbar(out, cols, first, total, visible)
    return out, cur_row - first, cur_col


def prompt_row(label: str, cols: int) -> str:
    """A dim question row above a one-line prompt."""
    from ctx.term import theme as _theme

    t = _theme.current()
    return f"  {t.dim_style}{ansi.clip_ellipsis(label, max(1, cols - 2))}{ansi.RESET}"


class _Page:
    """Screenful scrolling for a composer: ``box.scroll.page.up()`` / ``.down()``."""

    def __init__(self, owner: Composer) -> None:
        self._owner = owner

    def up(self, cols: int | None = None, max_rows: int | None = None) -> int:
        """Pin the window one screenful up (view height, else 10 rows)."""
        _, rows, _ = self._owner._resolve_view(cols, max_rows, None)
        return self._owner._scroll_by(-(rows or 10), cols, max_rows)

    def down(self, cols: int | None = None, max_rows: int | None = None) -> int:
        """Pin the window one screenful down."""
        _, rows, _ = self._owner._resolve_view(cols, max_rows, None)
        return self._owner._scroll_by(rows or 10, cols, max_rows)


class Scroll(int):
    """A composer's scroll offset: an int with methods on it.

    ``box.scroll`` reads, compares, and assigns like the plain int it is
    (assigning pins the window). The scrolling operations live here
    instead of as flat ``Composer.scroll.up()``-style methods:

    ``box.scroll.up()``, ``box.scroll.down()``, ``box.scroll.by(n)``,
    ``box.scroll.page.up()``, ``box.scroll.top()``, ``box.scroll.bottom()``,
    ``box.scroll.follow()``, ``box.scroll.reveal()``; ``box.scroll.pinned``
    says whether the window is pinned away from the caret.
    """

    _owner: Composer

    def __new__(cls, owner: Composer, value: int = 0) -> Scroll:
        obj = super().__new__(cls, int(value))
        obj._owner = owner
        return obj

    @property
    def pinned(self) -> bool:
        """Whether the window is pinned away from the caret by scrolling."""
        return self._owner._scroll_pinned

    def up(self, amount: int = 1, cols: int | None = None, max_rows: int | None = None) -> int:
        """Pin the window ``amount`` rows up (toward earlier text)."""
        return self._owner._scroll_by(-int(amount), cols, max_rows)

    def down(self, amount: int = 1, cols: int | None = None, max_rows: int | None = None) -> int:
        """Pin the window ``amount`` rows down (toward later text)."""
        return self._owner._scroll_by(int(amount), cols, max_rows)

    def by(
        self,
        delta: int,
        cols: int | None = None,
        max_rows: int | None = None,
        *,
        indent: int | None = None,
    ) -> int:
        """Pin the window ``delta`` rows further (negative = up)."""
        return self._owner._scroll_by(delta, cols, max_rows, indent=indent)

    @property
    def page(self) -> _Page:
        """Screenful scrolling: ``box.scroll.page.up()`` / ``.down()``."""
        return _Page(self._owner)

    def top(self) -> int:
        """Pin the window to the first row."""
        self._owner._store_scroll(0, pinned=True)
        return self._owner.scroll

    def bottom(
        self, cols: int | None = None, max_rows: int | None = None, *, indent: int | None = None
    ) -> int:
        """Pin the window to the last row; needs dimensions or a prior render."""
        return self._owner._to_bottom(cols, max_rows, indent=indent)

    def follow(
        self, cols: int | None = None, max_rows: int | None = None, *, indent: int | None = None
    ) -> int:
        """Unpin and scroll so the caret is visible."""
        return self._owner._follow_caret(cols, max_rows, indent=indent)

    def reveal(
        self, cols: int | None = None, max_rows: int | None = None, *, indent: int | None = None
    ) -> int:
        """Scroll to the caret unless the window is pinned away from it."""
        return self._owner._reveal_caret(cols, max_rows, indent=indent)


@dataclass
class Composer:
    """An editable text buffer with a caret and a submitted-prompt history.

    The state is plain data: a host owns rendering (via :func:`render_rows`
    or :meth:`rows`) and key dispatch, and calls the matching method.
    ``submit`` records the buffer in ``history`` and clears it, so the up arrow
    can walk back through what was sent.

    Scrolling: ``scroll`` is the first visible row, an int with methods on
    it (see :class:`Scroll`). It follows the caret unless pinned by
    ``scroll.up()``/``scroll.down()``/``scroll.by()``/``scroll.top()``/
    ``scroll.bottom()`` — or by assigning ``scroll`` directly. Any edit or
    caret move unpins it, so typing always scrolls back to the caret.
    ``rows(cols, max_rows)`` renders with the current state and remembers
    that view, so the scroll methods can be called without dimensions
    afterwards.
    """

    text: str = ""
    cursor: int = 0
    history: list[str] = field(default_factory=list)
    #: Backing store for :attr:`scroll`; first visible row when positive.
    _scroll: int = field(default=0, repr=False)
    #: Index into ``history`` while walking it, else ``None``.
    _history_index: int | None = field(default=None, repr=False)
    #: The buffer as it stood before the first up, restored on the way back.
    _draft: str = field(default="", repr=False)
    _scroll_pinned: bool = field(default=False, repr=False)
    #: ``(cols, max_rows, indent)`` of the most recent :meth:`rows` call.
    _view: tuple[int, int, int] | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        if self._scroll:
            self._scroll_pinned = True

    @property
    def scroll(self) -> Scroll:
        """First visible visual row, with ``up()``/``down()``/… on it."""
        return Scroll(self, self._scroll)

    @scroll.setter
    def scroll(self, value: int) -> None:
        # Assigning a scroll offset pins the window, like hosting code
        # scrolling by hand. Internal updates use _store_scroll instead.
        self._scroll_pinned = True
        self._scroll = int(value)

    def _store_scroll(self, value: int, *, pinned: bool) -> None:
        self._scroll_pinned = pinned
        self._scroll = max(0, int(value))

    def _unpin(self) -> None:
        object.__setattr__(self, "_scroll_pinned", False)

    # -- reading -----------------------------------------------------------

    @property
    def empty(self) -> bool:
        return not self.text

    def take(self) -> tuple[str, str]:
        """Split the buffer at the caret: ``(before, after)``."""
        return self.text[: self.cursor], self.text[self.cursor :]

    # -- scrolling ---------------------------------------------------------

    def _resolve_view(
        self, cols: int | None, max_rows: int | None, indent: int | None
    ) -> tuple[int | None, int | None, int]:
        if self._view is not None:
            view_cols, view_rows, view_indent = self._view
        else:
            view_cols = view_rows = None
            view_indent = INDENT
        if indent is None:
            indent = view_indent if cols is None and max_rows is None else INDENT
        return (
            cols if cols is not None else view_cols,
            max_rows if max_rows is not None else view_rows,
            indent,
        )

    def _max_first(self, cols: int, max_rows: int, indent: int) -> int:
        total = len(wrap_input(self.text, cols, indent=indent))
        return max(0, total - max(1, max_rows))

    def _follow_caret(
        self, cols: int | None = None, max_rows: int | None = None, *, indent: int | None = None
    ) -> int:
        """Unpin and scroll so the caret is visible; returns the new offset."""
        cols, max_rows, indent = self._resolve_view(cols, max_rows, indent)
        if cols is None or max_rows is None:
            raise ValueError("pass cols/max_rows or call rows() first")
        _, _, first = caret_window(self.text, self.cursor, cols, max_rows, indent=indent)
        self._store_scroll(first, pinned=False)
        return self.scroll

    def _reveal_caret(
        self, cols: int | None = None, max_rows: int | None = None, *, indent: int | None = None
    ) -> int:
        """Scroll to the caret unless the host has pinned the window away."""
        if self._scroll_pinned:
            cols, max_rows, indent = self._resolve_view(cols, max_rows, indent)
            if cols is not None and max_rows is not None:
                self._store_scroll(
                    clamp_scroll(self.text, cols, max_rows, self.scroll, indent=indent),
                    pinned=True,
                )
            return self.scroll
        return self._follow_caret(cols, max_rows, indent=indent)

    def _scroll_by(
        self,
        delta: int,
        cols: int | None = None,
        max_rows: int | None = None,
        *,
        indent: int | None = None,
    ) -> int:
        """Pin the window ``delta`` rows further; returns the new offset.

        Without known dimensions (no arguments and no prior :meth:`rows`
        call) the offset is pinned unbounded and clamped on the next render.
        """
        cols, max_rows, indent = self._resolve_view(cols, max_rows, indent)
        target = self.scroll + int(delta)
        if cols is not None and max_rows is not None:
            target = min(target, self._max_first(cols, max_rows, indent))
        self._store_scroll(target, pinned=True)
        return self.scroll

    def _to_bottom(
        self, cols: int | None = None, max_rows: int | None = None, *, indent: int | None = None
    ) -> int:
        """Pin the window to the last row; needs dimensions or a prior render."""
        cols, max_rows, indent = self._resolve_view(cols, max_rows, indent)
        if cols is None or max_rows is None:
            raise ValueError("pass cols/max_rows or call rows() first")
        self._store_scroll(self._max_first(cols, max_rows, indent), pinned=True)
        return self.scroll

    def rows(
        self,
        cols: int,
        max_rows: int,
        *,
        secret: bool = False,
        prompt: str = PROMPT,
        continuation: str = CONTINUATION,
        indent: int = INDENT,
        scrollbar: bool = False,
    ) -> tuple[list[str], int, int]:
        """Render like :func:`render_rows`, using this composer's scroll state.

        Follows the caret unless pinned (see the class docstring); updates
        ``scroll`` to the first row actually shown and remembers the view for
        later ``scroll_*`` calls. A pinned window away from the caret reports
        a negative caret row, as :func:`render_rows` does.
        """
        self._view = (cols, max_rows, indent)
        layout = "•" * len(self.text) if secret else self.text
        _, _, follow = caret_window(layout, self.cursor, cols, max_rows, indent=indent)
        first = (
            clamp_scroll(layout, cols, max_rows, self.scroll, indent=indent)
            if self._scroll_pinned
            else follow
        )
        self._store_scroll(first, pinned=self._scroll_pinned)
        out, caret_row, caret_col = render_rows(
            self.text,
            self.cursor,
            cols,
            max_rows,
            secret=secret,
            scroll=first,
            prompt=prompt,
            continuation=continuation,
            indent=indent,
            scrollbar=scrollbar,
        )
        return out, caret_row, caret_col

    def move_row(self, delta: int, cols: int, *, indent: int = INDENT) -> bool:
        """Move the caret ``delta`` *visual* (wrapped) rows, keeping its column.

        This is Up/Down inside a wrapped multi-line buffer — as opposed to
        history, which up/down mean when the caret is already on the first or
        last visual row. Unpins scrolling, like every caret move.
        """
        wrapped = wrap_input(self.text, cols, indent=indent)
        cur_row, cur_col = caret_visual(self.text, self.cursor, cols, indent=indent)
        target_col = max(0, cur_col - indent)
        target_row = max(0, min(cur_row + int(delta), len(wrapped) - 1))
        start, end = wrapped[target_row]
        pos = end
        used = 0
        for i in range(start, end):
            cw = ansi.char_width(self.text[i])
            if used + cw > target_col:
                pos = i
                break
            used += cw
        moved = pos != self.cursor
        if moved:
            self.cursor = pos
            self._unpin()
        return moved

    # -- editing -----------------------------------------------------------

    def set(self, text: str, cursor: int | None = None) -> None:
        self.text = text
        self.cursor = len(text) if cursor is None else max(0, min(cursor, len(text)))
        self._history_index = None
        self._unpin()

    def insert(self, chunk: str) -> None:
        before, after = self.take()
        self.text = before + chunk + after
        self.cursor += len(chunk)
        self._history_index = None
        self._unpin()

    def backspace(self) -> bool:
        if self.cursor == 0:
            return False
        before, after = self.take()
        self.text = before[:-1] + after
        self.cursor -= 1
        self._history_index = None
        self._unpin()
        return True

    def delete(self) -> bool:
        if self.cursor >= len(self.text):
            return False
        before, after = self.take()
        self.text = before + after[1:]
        self._history_index = None
        self._unpin()
        return True

    def clear(self) -> None:
        self.text = ""
        self.cursor = 0
        self._history_index = None
        self._draft = ""
        self._store_scroll(0, pinned=False)

    # -- movement ----------------------------------------------------------

    def move(self, delta: int) -> bool:
        target = max(0, min(self.cursor + delta, len(self.text)))
        moved = target != self.cursor
        self.cursor = target
        if moved:
            self._unpin()
        return moved

    def left(self) -> bool:
        return self.move(-1)

    def right(self) -> bool:
        return self.move(1)

    def line_start(self) -> bool:
        start = self.text.rfind("\n", 0, self.cursor) + 1
        moved = start != self.cursor
        self.cursor = start
        if moved:
            self._unpin()
        return moved

    def line_end(self) -> bool:
        end = self.text.find("\n", self.cursor)
        end = len(self.text) if end < 0 else end
        moved = end != self.cursor
        self.cursor = end
        if moved:
            self._unpin()
        return moved

    def word_left(self) -> bool:
        pos = self.cursor
        while pos > 0 and not (self.text[pos - 1].isalnum() or self.text[pos - 1] == "_"):
            pos -= 1
        while pos > 0 and (self.text[pos - 1].isalnum() or self.text[pos - 1] == "_"):
            pos -= 1
        moved = pos != self.cursor
        self.cursor = pos
        if moved:
            self._unpin()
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
        if moved:
            self._unpin()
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
            self._unpin()
            return True
        self._apply_history()
        return True

    def _apply_history(self) -> None:
        assert self._history_index is not None
        self.text = self.history[self._history_index]
        self.cursor = len(self.text)
        self._unpin()
