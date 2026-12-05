"""Transcript viewport: block cache, spacing, scroll and the visible window.

A viewport owns a list of blocks — anything that can render itself to rows at a
given width — and keeps the painted window in sync with them. It caches each
block's rows against its signature so a streamed token re-renders one block
instead of the whole transcript, holds the reader's place when rows arrive
below them, and prunes the oldest blocks once a scrollback limit is reached.

The host supplies the three things that are product-specific: how much air two
blocks get (:func:`spacing`), which leading blocks are pinned (:func:`pinned`),
and the marker that stands in for what a limit dropped (:func:`fold`). Nothing
here imports the agent, the CLI, or an application's config.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Protocol

from ctx.term import ansi, cache


class Block(Protocol):
    """Anything the viewport can paint: a list of rows at a width."""

    kind: str

    def rows(self, width: int) -> list[str]: ...

    def parts(self) -> tuple[Any, ...]: ...

    def cacheable(self) -> bool: ...

    def signature(self) -> tuple | int: ...


class Fold(Protocol):
    """The marker a pruned viewport inserts in place of what it dropped."""

    dropped: int


#: Blank rows vx leaves between two blocks, given the previous and next kind.
Spacing = Callable[[str | None, str], int]
#: Whether a leading block is pinned above the scrolling tail.
Pinned = Callable[[Any], bool]
#: Build the marker for ``dropped`` rows, or ``None`` for no marker.
MakeFold = Callable[[int], Any]


@dataclass
class _CachedRows:
    """One block's rendered rows, and what they were rendered from."""

    block: Block
    width: int
    generation: int
    signature: tuple | int
    rows: list[str]


class _Page:
    """Screenful scrolling for a viewport: ``vp.scroll.page.up()`` / ``.down()``."""

    def __init__(self, owner: Viewport) -> None:
        self._owner = owner

    def up(self, width: int | None = None, height: int | None = None) -> None:
        """Scroll back one screenful (``height - 2`` rows)."""
        self._owner._page(1, width, height)

    def down(self, width: int | None = None, height: int | None = None) -> None:
        """Scroll toward the tail one screenful."""
        self._owner._page(-1, width, height)


class Scroll(int):
    """A viewport's scroll offset: an int with methods on it.

    ``viewport.scroll`` reads, compares, and assigns like the plain int it
    is (rows back from the tail; 0 = tail on screen). Scrolling happens
    here: ``viewport.scroll.up()`` (into history), ``.down()`` (toward the
    tail), ``.by(delta)``, ``.page.up()``, ``.page.down()``, ``.bottom()``.
    Dimensions come from the last ``visible()`` call when not passed.
    """

    _owner: Viewport

    def __new__(cls, owner: Viewport, value: int = 0) -> Scroll:
        obj = super().__new__(cls, int(value))
        obj._owner = owner
        return obj

    def up(self, amount: int = 1, width: int | None = None, height: int | None = None) -> None:
        """Scroll ``amount`` rows back into history."""
        self._owner._scroll_by(int(amount), width, height)

    def down(self, amount: int = 1, width: int | None = None, height: int | None = None) -> None:
        """Scroll ``amount`` rows toward the tail."""
        self._owner._scroll_by(-int(amount), width, height)

    def by(self, delta: int, width: int | None = None, height: int | None = None) -> None:
        """Scroll by ``delta`` rows (positive = back into history)."""
        self._owner._scroll_by(delta, width, height)

    @property
    def page(self) -> _Page:
        """Screenful scrolling: ``viewport.scroll.page.up()`` / ``.down()``."""
        return _Page(self._owner)

    def bottom(self) -> None:
        """Return to the tail and clear the new-rows counter."""
        self._owner._bottom()


class Viewport:
    """Blocks, their rows, and the window the terminal shows.

    The transcript is kept whole unless a scrollback limit says otherwise: the
    host owns the scrollback (the alternate screen has none of the terminal's),
    so bounding it is a preference, the way tmux's ``history-limit`` bounds a
    pane.
    """

    def __init__(
        self,
        *,
        spacing: Spacing | None = None,
        pinned: Pinned | None = None,
        fold: MakeFold | None = None,
    ) -> None:
        self.blocks: list[Block] = []
        self.scroll: Scroll = Scroll(self, 0)
        #: Rows to keep; 0 keeps every block.
        self.history_rows = 0
        #: Rows the limit has dropped so far, and where its marker sits.
        self.dropped_rows = 0
        self.fold: Fold | None = None
        self._spacing: Spacing = spacing or (lambda previous, kind: 0)
        self._pinned: Pinned = pinned or (lambda block: False)
        self._make_fold: MakeFold | None = fold
        #: Last (width, height) from visible()/scroll calls, for scroll.up() etc.
        self._view_size: tuple[int, int] | None = None
        self._width = 0
        self._rows: list[str] = []
        #: Rendered rows per block, keyed by ``id()`` and validated by identity:
        #: an id can be reused once its block is dropped.
        self._cache: dict[int, _CachedRows] = {}
        self._dirty = True
        self._pinned_rows = 2
        #: ``scroll == 0`` means the tail is on screen. Scrolling up sets this
        #: false; new rows then count up instead of yanking the window down.
        self.follow = True
        self.unseen = 0
        #: Incremental search (ctrl+f): (row, start, end) spans into the rows.
        self.search = ""
        self.search_matches: list[tuple[int, int, int]] = []
        self.search_index = 0
        #: Full-transcript row behind each visible row, for highlighting.
        self._window: list[int | None] = []

    def __setattr__(self, name: str, value: Any) -> None:
        if name == "scroll":
            value = Scroll(self, int(value))
        object.__setattr__(self, name, value)

    # -- content -----------------------------------------------------------

    def add(self, block: Block) -> None:
        """Append a block, keeping the reader's place if they scrolled up.

        Resetting the scroll here would yank the view back to the tail every
        time a token or a tool call arrived, which makes reading scrollback
        impossible while a turn is running. ``_rebuild`` moves the anchor by
        the new rows instead, so the visible text does not shift.
        """
        self.blocks.append(block)
        self._dirty = True

    def remove(self, block: Block) -> bool:
        """Drop one block by identity; True when it was still there.

        A block is replaced and dismissed while the transcript keeps growing
        under it, so it cannot assume it is the tail. Identity, not equality:
        two blocks read the same, and the one that goes is the one on screen.
        """
        for index, existing in enumerate(self.blocks):
            if existing is block:
                del self.blocks[index]
                self._cache.pop(id(block), None)
                self._dirty = True
                return True
        return False

    def clear(self) -> None:
        self.blocks.clear()
        self._rows = []
        self._cache.clear()
        self.scroll = Scroll(self, 0)
        self.dropped_rows = 0
        self.fold = None
        self._dirty = False
        self.follow = True
        self.unseen = 0
        self.search = ""
        self.search_matches = []
        self.search_index = 0
        self._window = []

    def limit_history(self, rows: int) -> None:
        """Bound the transcript to ``rows`` of scrollback; 0 keeps everything."""
        self.history_rows = max(0, rows)
        self._dirty = True

    def touch(self) -> None:
        self._dirty = True

    def invalidate(self) -> None:
        """Re-render every block, for a change no block's fields record.

        The theme and any global expansion a block reads while drawing are not
        part of its fields, so a repaint that kept their cached rows would show
        them in a state the user already left. The generation bump makes every
        entry a miss; a plain ``touch()`` only rebuilds the window from the
        cache.
        """
        cache.bump_generation()
        self._dirty = True

    def tail(self) -> Block | None:
        return self.blocks[-1] if self.blocks else None

    # -- measurement -------------------------------------------------------

    def _build(self, width: int) -> tuple[list[str], list[int]]:
        """Rows, and how many rows each block (plus its gap) took.

        Rows are reused from the cache while the block's signature, the width
        and the paint generation all still match, so a streamed token re-renders
        one block instead of the whole transcript: the same deal a ratatui or
        Textual widget gets from its own buffer.
        """
        rows: list[str] = []
        heights: list[int] = []
        previous: str | None = None
        generation = cache.generation()
        live: set[int] = set()
        cacheable = 0
        for block in self.blocks:
            key = id(block)
            live.add(key)
            cached = block.cacheable()
            cacheable += 1 if cached else 0
            signature = block.signature()
            entry = self._cache.get(key)
            if (
                cached
                and entry is not None
                and entry.block is block
                and entry.width == width
                and entry.generation == generation
                and entry.signature == signature
            ):
                block_rows = entry.rows
            else:
                block_rows = block.rows(width)
                if cached:
                    self._cache[key] = _CachedRows(block, width, generation, signature, block_rows)
                else:
                    self._cache.pop(key, None)
            if not block_rows:
                heights.append(0)
                continue
            gap = self._spacing(previous, block.kind)
            heights.append(gap + len(block_rows))
            for _ in range(gap):
                rows.append("")
            rows.extend(block_rows)
            previous = block.kind
        if len(self._cache) != cacheable:
            # Blocks that left (a prune, a replaced block) take their rows with
            # them; the sweep is rare enough to be free when it is a no-op.
            self._cache = {key: entry for key, entry in self._cache.items() if key in live}
        return rows, heights

    def _rebuild(self, width: int) -> None:
        rows, heights = self._build(width)
        dropped = 0
        if self.history_rows and len(rows) > self.history_rows:
            # The fold marker is added by the prune, so it has to fit too.
            excess = len(rows) - self.history_rows + (0 if self.fold is not None else 2)
            dropped = self._prune(width, excess, heights)
            if dropped:
                rows, _ = self._build(width)
        reflowed = width != self._width
        # Rows appended below the window are what moves the reader's text down;
        # rows dropped above it shift every index but not what is on screen, so
        # they are added back rather than counted as growth.
        grown = len(rows) - len(self._rows) + dropped
        if not self.follow and not reflowed:
            # Hold the reader's place: rows appended below the window would
            # otherwise slide the text they are looking at out from under them.
            self.scroll = Scroll(self, max(0, self.scroll + grown))
            self.unseen += max(0, grown)
        self._rows = rows
        self._width = width
        self._dirty = False
        self._find_matches()

    def _first_droppable(self) -> int:
        """Index of the first block the limit may drop.

        Leading pinned blocks and the fold marker that stands in for what was
        dropped are part of the frame, so pruning starts after them.
        """
        index = 0
        while index < len(self.blocks) and self._pinned(self.blocks[index]):
            index += 1
        if self.fold is not None and index < len(self.blocks) and self.blocks[index] is self.fold:
            index += 1
        return index

    def _prune(self, width: int, excess: int, heights: list[int]) -> int:
        """Drop the oldest blocks until ``excess`` rows are gone; rows dropped."""
        start = self._first_droppable()
        # The tail stays: it is where the running turn draws.
        cut = start
        removed_rows = 0
        while cut < len(self.blocks) - 1 and removed_rows < excess:
            removed_rows += heights[cut]
            cut += 1
        if cut == start:
            return 0
        for block in self.blocks[start:cut]:
            self._cache.pop(id(block), None)
        del self.blocks[start:cut]
        self.dropped_rows += removed_rows
        if self._make_fold is not None:
            if self.fold is None:
                self.fold = self._make_fold(self.dropped_rows)
                self.blocks.insert(start, self.fold)
            else:
                self.fold.dropped = self.dropped_rows
        return removed_rows

    def lines(self, width: int) -> list[str]:
        if self._dirty or width != self._width:
            self._rebuild(width)
        return self._rows

    def total(self, width: int) -> int:
        return len(self.lines(width))

    # -- search ------------------------------------------------------------

    def _find_matches(self) -> None:
        query = self.search.strip()
        self.search_matches = []
        if query:
            needle = query.lower()
            for row_index, row in enumerate(self._rows):
                plain = ansi.strip_ansi(row).lower()
                start = 0
                while True:
                    found = plain.find(needle, start)
                    if found < 0:
                        break
                    self.search_matches.append((row_index, found, found + len(needle)))
                    start = found + max(1, len(needle))
        self.search_index = min(self.search_index, max(0, len(self.search_matches) - 1))

    def set_search(self, query: str, width: int) -> None:
        self.search = query
        self.search_index = 0
        self.lines(width)  # a fresh query must see the current rows
        self._find_matches()

    def search_next(self, delta: int, width: int, height: int) -> tuple[int, int, int] | None:
        """Cycle matches (``n``/``N``) and bring the current one into view."""
        self._view_size = (width, height)
        if not self.search_matches:
            return None
        self.search_index = (self.search_index + delta) % len(self.search_matches)
        match = self.search_matches[self.search_index]
        total = self.total(width)
        body = max(1, height - 1)
        tail_space = max(1, body - self._pinned_rows)
        end = min(total, match[0] + max(1, tail_space // 2) + 1)
        self.scroll = Scroll(self, max(0, min(self._max_scroll(width, height), total - end)))
        self._set_follow()
        return match

    def highlight(self, rows: list[str]) -> list[str]:
        """Reverse-video the matches currently on screen."""
        if not self.search_matches or len(self._window) != len(rows):
            return rows
        where = {full: vis for vis, full in enumerate(self._window) if full is not None}
        spans: dict[int, list[tuple[int, int]]] = {}
        for row_index, start, end in self.search_matches:
            visible_index = where.get(row_index)
            if visible_index is not None:
                spans.setdefault(visible_index, []).append((start, end))
        return [
            ansi.mark_matches(row, spans[index]) if index in spans else row
            for index, row in enumerate(rows)
        ]

    # -- window ------------------------------------------------------------

    def visible(self, width: int, height: int) -> list[str]:
        """Exactly ``height`` rows for the transcript area.

        Content is top-aligned (the transcript grows downward from the pinned
        head), the last row stays blank as the idle gap above the divider, and
        once content overflows the pinned blocks stay above the scrolling tail.
        """
        height = max(1, height)
        self._view_size = (width, height)
        rows = self.lines(width)
        body = max(1, height - 1)  # keep one blank row as the footer gap

        if len(rows) <= body:
            window = list(rows)
            where: list[int | None] = list(range(len(rows)))
            window += [""] * (body - len(rows))
            where += [None] * (body - len(rows))
            self._window = [*where, None]
            return [*window, ""]

        pinned = min(self._pinned_rows, body - 1, len(rows))
        tail_space = max(1, body - pinned)
        self.scroll = Scroll(self, max(0, min(self.scroll, self._max_scroll(width, height))))
        if self.scroll == 0 and not self.follow:
            self._set_follow()
        end = len(rows) - self.scroll
        start = max(pinned, end - tail_space)
        window = list(rows[:pinned]) + list(rows[start:end])
        window = window[:body]
        where: list[int | None] = []
        where.extend(range(pinned))
        where.extend(range(start, start + len(window) - pinned))
        where = where[:body]
        window += [""] * (body - len(window))
        where += [None] * (body - len(window))
        self._window = [*where, None]
        return [*window, ""]

    # -- scrolling ---------------------------------------------------------

    def _max_scroll(self, width: int, height: int) -> int:
        """The furthest back the window goes without leaving the transcript.

        One formula for every caller: the window keeps the pinned rows and
        fills the rest, so a bound computed differently would either hide the
        first rows or let the view drift into blank space.
        """
        body = max(1, height - 1)
        tail_space = max(1, body - self._pinned_rows)
        return max(0, len(self.lines(width)) - self._pinned_rows - tail_space)

    def _set_follow(self) -> None:
        if self.scroll <= 0:
            self.follow = True
            self.unseen = 0
        else:
            self.follow = False

    def _resolve_size(self, width: int | None, height: int | None) -> tuple[int, int]:
        if width is None or height is None:
            if self._view_size is None:
                raise ValueError("pass width/height or call visible() first")
            view_w, view_h = self._view_size
            width = view_w if width is None else width
            height = view_h if height is None else height
        self._view_size = (width, height)
        return width, height

    def _bottom(self) -> None:
        """Return to the tail and clear the new-rows counter (``end``/submit)."""
        self.scroll = Scroll(self, 0)
        self._set_follow()

    def _scroll_by(self, delta: int, width: int | None = None, height: int | None = None) -> None:
        width, height = self._resolve_size(width, height)
        self.scroll = Scroll(
            self, max(0, min(self._max_scroll(width, height), self.scroll + delta))
        )
        self._set_follow()

    def _page(self, direction: int, width: int | None = None, height: int | None = None) -> None:
        width, height = self._resolve_size(width, height)
        self._scroll_by(direction * max(1, height - 2), width, height)
