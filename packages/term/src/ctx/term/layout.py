"""Terminal-cell layout: flex rows/columns and grid tracks as rectangles.

This module computes geometry only — it never paints. A host (or the HTML
renderer) sizes its widgets, asks for rectangles, and paints each widget into
the rectangle it was given, e.g. with :mod:`ctx.term.canvas`.

Sizes are terminal cells. An item is an :class:`Item` (plain ints are accepted
wherever an item is: their main-axis size for flex, their width for grid):

>>> flex_row([Item(2), Item(2, grow=1)], 10, gap=1)  # doctest: +SKIP
[Rect(x=0, y=0, width=2, height=1), Rect(x=3, y=0, width=7, height=1)]

Flex distribution follows CSS closely enough for a terminal: basis grows or
shrinks (growth weighted by ``grow``, shrinkage by ``shrink`` times base size,
never past ``min_width``/``max_width``), then ``justify`` spreads what growth
left over. Grid ``columns`` accepts a track template string — ``"10ch 1fr
2fr"``, ``"repeat(3, 1fr)"``, percentages, ``auto`` (the widest item placed in
that column) — or a plain column count.
"""

from __future__ import annotations

import math
import re
from collections.abc import Sequence
from dataclasses import dataclass

__all__ = ["Item", "Rect", "flex", "flex_column", "flex_row", "grid", "grid_tracks"]


@dataclass(frozen=True)
class Rect:
    """A rectangle in terminal cells."""

    x: int = 0
    y: int = 0
    width: int = 0
    height: int = 0

    @property
    def right(self) -> int:
        return self.x + self.width

    @property
    def bottom(self) -> int:
        return self.y + self.height

    def inset(self, *, x: int = 0, y: int = 0) -> Rect:
        """Shrink from both sides (``x`` cells each side, ``y`` rows top/bottom)."""
        return Rect(
            self.x + x, self.y + y, max(0, self.width - 2 * x), max(0, self.height - 2 * y)
        )


@dataclass(frozen=True)
class Item:
    """The size and flex/grid hints for one laid-out thing, in cells."""

    width: int = 0
    height: int = 0
    grow: float = 0.0
    shrink: float = 1.0
    basis: int | None = None
    min_width: int = 0
    max_width: int | None = None
    order: int = 0
    col_start: int | None = None  # 1-based grid line
    col_end: int | None = None
    col_span: int = 1
    row_start: int | None = None  # 1-based grid line
    row_end: int | None = None
    row_span: int = 1


# -- shared helpers -----------------------------------------------------------


def _canon(value: str) -> str:
    return value.strip().lower().replace("_", "-")


_JUSTIFY = {
    "flex-start": "flex-start",
    "start": "flex-start",
    "left": "flex-start",
    "flex-end": "flex-end",
    "end": "flex-end",
    "right": "flex-end",
    "center": "center",
    "space-between": "space-between",
    "space-around": "space-around",
    "space-evenly": "space-evenly",
}
_ALIGN = {
    "stretch": "stretch",
    "flex-start": "flex-start",
    "start": "flex-start",
    "top": "flex-start",
    "left": "flex-start",
    "flex-end": "flex-end",
    "end": "flex-end",
    "bottom": "flex-end",
    "right": "flex-end",
    "center": "center",
    "baseline": "flex-start",
}


def _justify_offsets(sizes: list[int], available: int, gap: int, justify: str) -> list[int]:
    """Main-axis start offsets for one flex line, given final sizes."""
    mode = _JUSTIFY.get(_canon(str(justify)), "flex-start")
    n = len(sizes)
    if n == 0:
        return []
    free = max(0, available - gap * (n - 1) - sum(sizes))
    starts: list[float] = []
    pos = 0.0
    for i, size in enumerate(sizes):
        if mode == "flex-end":
            extra = float(free)
        elif mode == "center":
            extra = free / 2
        elif mode == "space-between":
            extra = i * (free / (n - 1)) if n > 1 else 0.0
        elif mode == "space-around":
            extra = (free / n) * (i + 0.5)
        elif mode == "space-evenly":
            extra = (free / (n + 1)) * (i + 1)
        else:
            extra = 0.0
        starts.append(round(pos + extra))
        pos += size + gap
    return [max(0, int(s)) for s in starts]


def _distribute(
    bases: list[int],
    grows: list[float],
    shrinks: list[float],
    mins: list[int],
    maxs: list[int | None],
    available: int,
    gap: int,
) -> list[int]:
    """Grow/shrink ``bases`` to fill ``available`` (minus gaps), CSS-style."""
    n = len(bases)
    if n == 0:
        return []
    sizes = []
    for i in range(n):
        cap = maxs[i]
        sizes.append(max(mins[i], min(bases[i], cap) if cap is not None else bases[i]))
    gap_total = gap * (n - 1)

    def free() -> int:
        return available - gap_total - sum(sizes)

    # Growth, capped entries leaving the pool each round.
    while free() > 0:
        active = []
        for i in range(n):
            cap = maxs[i]
            if grows[i] > 0 and (cap is None or sizes[i] < cap):
                active.append(i)
        if not active:
            break
        room = free()
        total = sum(grows[i] for i in active)
        adds = {i: int(room * grows[i] / total) for i in active}
        leftover = room - sum(adds.values())
        for i in sorted(active, key=lambda i: (-(room * grows[i] / total) % 1, i)):
            if leftover <= 0:
                break
            adds[i] += 1
            leftover -= 1
        applied = 0
        for i in active:
            add = adds[i]
            cap = maxs[i]
            if cap is not None:
                add = min(add, cap - sizes[i])
            sizes[i] += max(0, add)
            applied += max(0, add)
        if applied <= 0:
            break

    # Shrinkage, weighted by shrink × base size, floored at each minimum.
    while free() < 0:
        active = [i for i in range(n) if shrinks[i] > 0 and sizes[i] > mins[i]]
        if not active:
            break
        deficit = -free()
        weights = {i: shrinks[i] * max(1, bases[i]) for i in active}
        total = sum(weights.values())
        if total <= 0:
            break
        cuts = {i: int(deficit * weights[i] / total) for i in active}
        leftover = deficit - sum(cuts.values())
        for i in sorted(active, key=lambda i: (-(deficit * weights[i] / total) % 1, i)):
            if leftover <= 0:
                break
            cuts[i] += 1
            leftover -= 1
        applied = 0
        for i in active:
            cut = min(cuts[i], sizes[i] - mins[i])
            sizes[i] -= max(0, cut)
            applied += max(0, cut)
        if applied <= 0:
            break
    return sizes


@dataclass
class _Entry:
    index: int
    base: int
    cross: int
    grow: float
    shrink: float
    min_main: int
    max_main: int | None
    order: int


def _entries(items: Sequence[Item | int], *, horizontal: bool) -> list[_Entry]:
    out: list[_Entry] = []
    for index, raw in enumerate(items):
        item = raw if isinstance(raw, Item) else Item(width=int(raw), height=1)
        if horizontal:
            base = item.basis if item.basis is not None else item.width
            cross, main_min, main_max = item.height, item.min_width, item.max_width
        else:
            base = item.basis if item.basis is not None else item.height
            cross, main_min = item.width, item.min_width
            main_max = None  # max_width bounds the inline axis only; heights are unbounded
        out.append(
            _Entry(
                index,
                max(0, int(base)),
                max(0, int(cross)),
                float(item.grow),
                float(item.shrink),
                max(0, int(main_min)),
                main_max,
                int(item.order),
            )
        )
    out.sort(key=lambda e: (e.order, e.index))
    return out


def _align_offset(align: str, line_cross: int, cross: int) -> int:
    mode = _ALIGN.get(_canon(str(align)), "stretch")
    if mode == "center":
        return max(0, (line_cross - cross) // 2)
    if mode == "flex-end":
        return max(0, line_cross - cross)
    return 0


# -- flex ---------------------------------------------------------------------


def flex_row(
    items: Sequence[Item | int],
    width: int,
    *,
    gap: int = 0,
    row_gap: int | None = None,
    justify: str = "flex-start",
    align: str = "stretch",
    wrap: bool = False,
) -> list[Rect]:
    """Lay items left-to-right in ``width`` cells; one :class:`Rect` per item.

    With ``wrap``, items that overflow move to a new line (``row_gap`` rows
    between lines, defaulting to ``gap``). ``align`` positions each item
    across its line; ``stretch`` (the default) makes it the line's height.
    Rects come back in the input order, however ``order`` sorted placement.
    """
    entries = _entries(items, horizontal=True)
    rects: list[Rect] = [Rect() for _ in entries]
    if not entries:
        return rects
    lines: list[list[_Entry]] = []
    current: list[_Entry] = []
    current_main = 0
    for entry in entries:
        extra = entry.base + (gap if current else 0)
        if wrap and current and current_main + extra > width:
            lines.append(current)
            current, current_main = [], 0
            extra = entry.base
        current.append(entry)
        current_main += extra
    if current:
        lines.append(current)

    y = 0
    align_mode = _ALIGN.get(_canon(str(align)), "stretch")
    for line in lines:
        sizes = _distribute(
            [e.base for e in line],
            [e.grow for e in line],
            [e.shrink for e in line],
            [e.min_main for e in line],
            [e.max_main for e in line],
            width,
            gap,
        )
        line_h = max((e.cross for e in line), default=0)
        xs = _justify_offsets(sizes, width, gap, justify)
        for entry, size, x in zip(line, sizes, xs, strict=True):
            cross = line_h if align_mode == "stretch" else entry.cross
            rects[entry.index] = Rect(x, y + _align_offset(align_mode, line_h, cross), size, cross)
        y += line_h + (gap if row_gap is None else row_gap)
    return rects


def flex_column(
    items: Sequence[Item | int],
    width: int,
    *,
    height: int | None = None,
    gap: int = 0,
    justify: str = "flex-start",
    align: str = "stretch",
) -> list[Rect]:
    """Lay items top-to-bottom; the column is ``width`` cells wide.

    ``height`` optionally fixes the column height, distributing grow/shrink
    and ``justify`` over it; without it the column is exactly as tall as its
    items. ``align`` positions items across the width (``stretch`` fills it).
    """
    entries = _entries(items, horizontal=False)
    rects: list[Rect] = [Rect() for _ in entries]
    if not entries:
        return rects
    total_gap = gap * (len(entries) - 1)
    main = height if height is not None else sum(e.base for e in entries) + total_gap
    sizes = _distribute(
        [e.base for e in entries],
        [e.grow for e in entries],
        [e.shrink for e in entries],
        [e.min_main for e in entries],
        [None] * len(entries),
        main,
        gap,
    )
    ys = _justify_offsets(sizes, main, gap, justify)
    align_mode = _ALIGN.get(_canon(str(align)), "stretch")
    for entry, size, y in zip(entries, sizes, ys, strict=True):
        cross = width if align_mode == "stretch" else (entry.cross or width)
        x = _align_offset(align_mode, width, cross)
        rects[entry.index] = Rect(x, y, cross, size)
    return rects


def flex(
    items: Sequence[Item | int],
    width: int,
    height: int | None = None,
    *,
    direction: str = "row",
    gap: int = 0,
    row_gap: int | None = None,
    column_gap: int | None = None,
    justify: str = "flex-start",
    align: str = "stretch",
    wrap: bool = False,
) -> list[Rect]:
    """Flex layout in either direction; ``direction`` may reverse either axis."""
    col_gap = gap if column_gap is None else column_gap
    row_gap_v = gap if row_gap is None else row_gap
    d = _canon(str(direction))
    seq = list(items)
    if d in ("row", "row-reverse"):
        ordered = list(reversed(seq)) if d == "row-reverse" else seq
        rects = flex_row(
            ordered, width, gap=col_gap, row_gap=row_gap_v, justify=justify, align=align, wrap=wrap
        )
        return list(reversed(rects)) if d == "row-reverse" else rects
    if d in ("column", "column-reverse"):
        ordered = list(reversed(seq)) if d == "column-reverse" else seq
        rects = flex_column(
            ordered, width, height=height, gap=row_gap_v, justify=justify, align=align
        )
        return list(reversed(rects)) if d == "column-reverse" else rects
    raise ValueError(f"unknown flex direction: {direction!r}")


# -- grid ---------------------------------------------------------------------

_TRACK_RE = re.compile(r"^(-?[\d.]+)(px|em|rem|%|ch|fr)?$")


def _split_top(text: str) -> list[str]:
    """Split on whitespace that is not inside parentheses."""
    out: list[str] = []
    depth = 0
    buf: list[str] = []
    for ch in text:
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth = max(0, depth - 1)
        if ch.isspace() and depth == 0:
            if buf:
                out.append("".join(buf))
                buf = []
        else:
            buf.append(ch)
    if buf:
        out.append("".join(buf))
    return out


def _top_comma(text: str) -> int:
    depth = 0
    for i, ch in enumerate(text):
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        elif ch == "," and depth == 0:
            return i
    return -1


def _track_fixed(token: str, width: int) -> int | None:
    """Cells for a fixed track token, or ``None`` for ``fr``/``auto``."""
    token = token.strip().lower()
    match = _TRACK_RE.match(token)
    if not match or match.group(2) == "fr":
        return None
    try:
        amount = float(match.group(1))
    except ValueError:
        return None
    unit = match.group(2) or "px"
    if unit in ("em", "rem"):
        cells = amount * 2  # horizontal em, as in the HTML renderer
    elif unit == "%":
        cells = amount * width / 100
    else:
        cells = amount
    return max(0, round(cells))


def _expand_tracks(tokens: list[str], width: int, gap: int) -> list[str]:
    out: list[str] = []
    for token in tokens:
        low = token.strip().lower()
        if low.startswith("repeat(") and low.endswith(")"):
            inner = token[token.index("(") + 1 : -1]
            cut = _top_comma(inner)
            if cut == -1:
                continue
            count_raw, rest = inner[:cut].strip().lower(), inner[cut + 1 :]
            inner_tokens = _expand_tracks(_split_top(rest), width, gap)
            if count_raw in ("auto-fill", "auto-fit"):
                fixed = next(
                    (v for t in inner_tokens if (v := _track_fixed(t, width)) is not None), 0
                )
                count = max(1, (width + gap) // max(1, fixed + gap)) if inner_tokens else 1
            else:
                try:
                    count = max(0, int(float(count_raw)))
                except ValueError:
                    count = 0
            out.extend(inner_tokens * count)
        elif low.startswith("minmax(") and low.endswith(")"):
            inner = token[token.index("(") + 1 : -1]
            cut = _top_comma(inner)
            # A terminal track cannot be smaller than its max needs nor larger
            # than its min allows; the max bound is the usable one here.
            out.append(inner[cut + 1 :].strip() if cut != -1 else token)
        else:
            out.append(token)
    return out


def grid_tracks(
    template: str, width: int, *, gap: int = 0, auto_widths: Sequence[int] | None = None
) -> list[int]:
    """Resolve a ``grid-template-columns`` string to cell widths for ``width``.

    Fixed/percent tracks take their cells first; ``fr`` tracks (and ``auto``
    tracks without a measured ``auto_widths`` entry) share the rest.
    """
    tokens = _expand_tracks(_split_top(str(template)), width, gap)
    n = len(tokens)
    if n == 0:
        return []
    widths = [0] * n
    flex_idx: list[int] = []
    flex_weights: list[float] = []
    used = gap * (n - 1)
    for i, token in enumerate(tokens):
        low = token.strip().lower()
        if low == "auto" and auto_widths is not None and i < len(auto_widths):
            widths[i] = max(0, int(auto_widths[i]))
            used += widths[i]
            continue
        fixed = _track_fixed(low, width)
        if fixed is not None:
            widths[i] = fixed
            used += fixed
        elif low == "auto":
            flex_idx.append(i)
            flex_weights.append(1.0)
        elif low.endswith("fr"):
            try:
                weight = float(low[:-2] or "1")
            except ValueError:
                weight = 1.0
            flex_idx.append(i)
            flex_weights.append(max(0.0, weight))
        else:
            flex_idx.append(i)
            flex_weights.append(1.0)
    remaining = max(0, width - used)
    total_w = sum(flex_weights)
    if flex_idx and total_w > 0:
        shares = [int(remaining * w / total_w) for w in flex_weights]
        leftover = remaining - sum(shares)
        order = sorted(
            range(len(flex_idx)), key=lambda k: (-(remaining * flex_weights[k] / total_w) % 1, k)
        )
        for k in order:
            if leftover <= 0:
                break
            shares[k] += 1
            leftover -= 1
        for idx, share in zip(flex_idx, shares, strict=True):
            widths[idx] = share
    return widths


def _grid_items(items: Sequence[Item | int]) -> list[Item]:
    return [raw if isinstance(raw, Item) else Item(width=int(raw), height=1) for raw in items]


def _effective_span(start: int | None, end: int | None, span: int) -> int:
    if start is not None and end is not None:
        return max(1, end - start)
    if start is None and end is not None:
        return max(1, end - 1)
    return max(1, int(span))


def _placements(items: list[Item], ncols: int) -> list[tuple[int, int, int, int]]:
    """``(row, col, row_span, col_span)`` per item, 0-based, auto-flow row."""
    occupied: set[tuple[int, int]] = set()
    placements: list[tuple[int, int, int, int]] = []
    cursor_row, cursor_col = 0, 0

    def fits(row: int, col: int, rs: int, cs: int) -> bool:
        return all((row + dr, col + dc) not in occupied for dr in range(rs) for dc in range(cs))

    def scan(from_row: int, from_col: int, rs: int, cs: int) -> tuple[int, int]:
        row, col = from_row, from_col
        while True:
            if col + cs > ncols:
                row, col = row + 1, 0
                continue
            if fits(row, col, rs, cs):
                return row, col
            col += 1

    for item in items:
        cs = min(_effective_span(item.col_start, item.col_end, item.col_span), max(1, ncols))
        rs = _effective_span(item.row_start, item.row_end, item.row_span)
        if item.col_start is not None:
            col = max(0, min(int(item.col_start) - 1, max(0, ncols - cs)))
            if item.row_start is not None:
                row = max(0, int(item.row_start) - 1)
            else:
                row, col = scan(0, col, rs, cs)
        elif item.row_start is not None:
            row = max(0, int(item.row_start) - 1)
            row, col = scan(row, 0, rs, cs)
        else:
            row, col = scan(cursor_row, cursor_col, rs, cs)
        for dr in range(rs):
            for dc in range(cs):
                occupied.add((row + dr, col + dc))
        placements.append((row, col, rs, cs))
        if item.col_start is None and item.row_start is None:
            cursor_row, cursor_col = row, col + cs
    return placements


def grid(
    items: Sequence[Item | int],
    width: int,
    *,
    columns: str | int | Sequence[int] = 1,
    gap: int = 0,
    row_gap: int | None = None,
    column_gap: int | None = None,
    align_items: str = "stretch",
    justify_items: str | None = None,
) -> list[Rect]:
    """Lay items into a grid ``width`` cells wide, one :class:`Rect` per item.

    ``columns`` is a template string (see :func:`grid_tracks`), a column
    count (equal ``1fr`` tracks), or explicit track widths. Items auto-place
    in row order; ``order`` is honoured, as are ``col_start``/``col_span``
    (and the row equivalents, 1-based lines). A row is as tall as its tallest
    item. ``justify_items`` defaults to ``align_items``.
    """
    col_gap = gap if column_gap is None else column_gap
    row_gap_v = gap if row_gap is None else row_gap
    if isinstance(columns, int):
        template = " ".join(["1fr"] * max(1, columns))
    elif isinstance(columns, str):
        template = columns or "1fr"
    else:
        template = " ".join(f"{int(c)}ch" for c in columns) or "1fr"
    ordered = _grid_items(items)
    # Placement follows (order, index) but rects return in input order.
    indexed = sorted(enumerate(ordered), key=lambda pair: (pair[1].order, pair[0]))
    # Column count first (placement needs it; widths resolve after placement
    # so `auto` tracks can measure the items that land in them).
    token_count = len(_expand_tracks(_split_top(template), width, col_gap)) or 1
    placements_sorted = _placements([item for _, item in indexed], token_count)

    auto_widths = [0] * token_count
    kinds = _expand_tracks(_split_top(template), width, col_gap)
    for (_, item), (_, col, _, cs) in zip(indexed, placements_sorted, strict=True):
        if cs == 1 and col < len(kinds) and kinds[col].strip().lower() == "auto":
            auto_widths[col] = max(auto_widths[col], item.width)
        elif col < len(kinds):
            share = math.ceil(item.width / cs) if item.width else 0
            for c in range(col, min(col + cs, token_count)):
                if kinds[c].strip().lower() == "auto":
                    auto_widths[c] = max(auto_widths[c], share)
    tracks = grid_tracks(template, width, gap=col_gap, auto_widths=auto_widths)
    if len(tracks) < token_count:
        tracks += [0] * (token_count - len(tracks))

    placements: list[tuple[int, int, int, int]] = [(0, 0, 1, 1)] * len(ordered)
    for (orig_index, _), placement in zip(indexed, placements_sorted, strict=True):
        placements[orig_index] = placement

    nrows = max((r + rs for r, _, rs, _ in placements), default=0)
    row_heights = [0] * nrows
    for item, (r, _, rs, _) in zip(ordered, placements, strict=False):
        share = math.ceil(item.height / rs) if item.height else 0
        for rr in range(r, min(r + rs, nrows)):
            row_heights[rr] = max(row_heights[rr], share)

    col_x: list[int] = []
    pos = 0
    for track in tracks:
        col_x.append(pos)
        pos += track + col_gap
    row_y: list[int] = []
    pos = 0
    for h in row_heights:
        row_y.append(pos)
        pos += h + row_gap_v

    justify_mode = _ALIGN.get(_canon(str(justify_items or align_items)), "stretch")
    align_mode = _ALIGN.get(_canon(str(align_items)), "stretch")
    rects: list[Rect] = []
    for item, (r, c, rs, cs) in zip(ordered, placements, strict=False):
        cell_w = sum(tracks[c : c + cs]) + col_gap * max(0, cs - 1)
        cell_h = sum(row_heights[r : r + rs]) + row_gap_v * max(0, rs - 1)
        w = cell_w if justify_mode == "stretch" or item.width == 0 else min(item.width, cell_w)
        h = cell_h if align_mode == "stretch" or item.height == 0 else min(item.height, cell_h)
        rects.append(
            Rect(
                col_x[c] + _align_offset(justify_mode, cell_w, w),
                row_y[r] + _align_offset(align_mode, cell_h, h),
                w,
                h,
            )
        )
    return rects
