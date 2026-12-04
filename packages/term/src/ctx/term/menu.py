"""A neutral picker menu: items, a scrolling window, and three-column rows.

A picker draws a header with a count and the visible range, then one row per
item: a label on the left, a description in the middle, and a metadata column
pinned to the right edge. The window scrolls to keep the selection on screen,
in the same edge style the composer pages.

:class:`Menu` holds the list, the selection and the fuzzy query, so a host can
render it with :func:`rows` and move it with a handful of key handlers.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field

from ctx.term import ansi, fuzzy
from ctx.term import theme as _theme

#: How many inline rows a picker shows by default.
MENU_MAX_ROWS = 6
#: Cells between the label column and the description.
MENU_LABEL_GAP = 3
#: Cells the description keeps before the metadata column may take the rest.
MENU_MIN_DESCRIPTION = 24
#: Cells the label keeps before the metadata column may push it.
MIN_LABEL = 14


@dataclass
class MenuItem:
    """One picker row: label, description, and the metadata column label."""

    label: str
    detail: str = ""
    metadata: str = ""
    #: What a picker callback sees; defaults to the label when unset.
    value: str = ""


def window(count: int, selected: int, max_rows: int) -> tuple[int, int]:
    """``(start, end)`` of the visible window, scrolled in the edge style."""
    rows = max(1, min(max_rows, count))
    start = max(0, min(selected - rows + 1, count - rows))
    return start, start + rows


def header(
    *, noun: str, count: int, start: int, end: int, cols: int, type_hint: bool = False
) -> str:
    """A ``Results N`` header with the window range pushed right."""
    t = _theme.current()
    content_width = max(1, cols - 1)
    left = f"{noun} {count}"
    if type_hint:
        left += " · type to filter"
    right = f"{start + 1}\u2013{end}" if end - start < count else ""
    right_width = ansi.width(right)
    if right_width and content_width > right_width + 2:
        left_budget = content_width - right_width - 2
        row = ansi.pad(
            f"{t.dim_style}{ansi.clip_ellipsis(left, left_budget)}{ansi.RESET}",
            content_width - right_width,
        )
        return row + f"{t.dim_style}{right}{ansi.RESET}"
    return f"{t.dim_style}{ansi.clip_ellipsis(left, content_width)}{ansi.RESET}"


def picker_columns(
    available: int, max_label: int, max_meta: int, reserved: int
) -> tuple[int, int]:
    """Label and metadata column widths for ``available`` cells.

    The name goes first: it may take every cell it needs, the facts keep at most
    a third, and when both cannot fit whole the name keeps ``MIN_LABEL`` cells
    before the facts get the rest. ``reserved`` is a caller's own slot.
    """
    columns = available - reserved - 2 * MENU_LABEL_GAP
    metadata_col = min(max_meta, max(0, columns // 3))
    label_col = min(max_label, max(MIN_LABEL, columns - metadata_col))
    metadata_col = min(max_meta, max(0, columns - label_col))
    return max(1, label_col), metadata_col


def rows(
    *,
    cols: int,
    items: Sequence[MenuItem],
    selected: int,
    noun: str = "Commands",
    type_hint: bool = False,
    max_rows: int = MENU_MAX_ROWS,
) -> list[str]:
    """A three-column picker: label, description, metadata at the right edge.

    The selection is brightness only (no caret), the label column is as wide as
    its widest row plus the gap, and the metadata column is left-aligned at
    ``width - 1 - metadata_width`` so every row lines up.
    """
    t = _theme.current()
    if not items or cols <= 0:
        return []
    selected = max(0, min(selected, len(items) - 1))
    start, end = window(len(items), selected, max_rows)
    shown = items[start:end]

    content_width = max(1, cols - 1)
    indent = 2
    label_col = max((ansi.width(item.label) for item in shown), default=0)
    metadata_col = max((ansi.width(item.metadata) for item in shown), default=0)
    description_start = min(content_width, indent + label_col + MENU_LABEL_GAP)
    metadata_start = content_width - metadata_col

    out = [
        header(noun=noun, count=len(items), start=start, end=end, cols=cols, type_hint=type_hint),
        "",
    ]
    for index, item in enumerate(shown):
        is_selected = start + index == selected
        style = t.selected_completion_style if is_selected else t.dim_style
        row = f"{style}{' ' * indent}"
        row += ansi.clip_ellipsis(item.label, max(1, content_width - indent))
        label_width = ansi.width(item.label)
        gap = max(description_start, indent + max(label_col, label_width) + MENU_LABEL_GAP)

        metadata_fits = (
            metadata_col > 0
            and item.metadata != ""
            and metadata_col <= content_width
            and metadata_start >= gap + MENU_LABEL_GAP
        )
        show_metadata = metadata_fits and (
            metadata_start >= gap + MENU_MIN_DESCRIPTION + MENU_LABEL_GAP
            if item.detail
            else metadata_start >= gap + MENU_LABEL_GAP
        )
        description_width = (
            metadata_start - gap - MENU_LABEL_GAP if show_metadata else content_width - gap
        )
        row = ansi.pad(row, min(content_width, description_start))
        if item.detail and description_width > 0:
            row += f"{t.dim_style}{ansi.clip_ellipsis(item.detail, description_width)}{ansi.RESET}"
        if show_metadata:
            row = ansi.pad(row, metadata_start)
            row += f"{t.dim_style}{item.metadata}{ansi.RESET}"
        out.append(row)
    return [ansi.clip(row, cols) if row else "" for row in out]


def hint(*, cols: int, variants: Sequence[str]) -> str:
    """The widest hint variant that fits ``cols``, else the shortest."""
    t = _theme.current()
    chosen = variants[-1] if variants else ""
    for candidate in variants:
        if ansi.width(candidate) <= cols:
            chosen = candidate
            break
    return f"{t.dim_style}{ansi.clip(chosen, cols)}{ansi.RESET}"


@dataclass
class Menu:
    """A filterable, scrolling selection over :class:`MenuItem` rows.

    The host owns key dispatch and painting. ``query`` narrows the list through
    the toolkit's fuzzy matcher; ``selected`` indexes the *filtered* list.
    """

    items: list[MenuItem] = field(default_factory=list)
    selected: int = 0
    query: str = ""
    noun: str = "Commands"
    filterable: bool = True
    type_hint: bool = False
    max_rows: int = MENU_MAX_ROWS

    def filtered(self) -> list[MenuItem]:
        if not self.query or not self.filterable:
            return list(self.items)
        return fuzzy.fuzzy_filter(
            self.items, self.query, lambda item: f"{item.label} {item.detail}"
        )

    def current(self) -> MenuItem | None:
        visible = self.filtered()
        if not visible:
            return None
        return visible[max(0, min(self.selected, len(visible) - 1))]

    def move(self, delta: int) -> bool:
        visible = self.filtered()
        if not visible:
            self.selected = 0
            return False
        target = max(0, min(self.selected + delta, len(visible) - 1))
        moved = target != self.selected
        self.selected = target
        return moved

    def up(self) -> bool:
        return self.move(-1)

    def down(self) -> bool:
        return self.move(1)

    def set_query(self, query: str) -> None:
        self.query = query
        self.selected = 0

    def render(self, cols: int) -> list[str]:
        visible = self.filtered()
        if not visible:
            return []
        noun = f"{self.noun} · {self.query}" if self.query else self.noun
        return rows(
            cols=cols,
            items=visible,
            selected=self.selected,
            noun=noun,
            type_hint=self.type_hint and not self.query,
            max_rows=self.max_rows,
        )
