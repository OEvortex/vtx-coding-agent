# Text, layout, fuzzy, formatting

Source: `ansi.py`, `layout.py`, `fuzzy.py`, `formatting.py` in
`packages/term/src/ctx/term/`. Pure functions on strings and cell counts.
No terminal, no painting.

```python
from ctx.term import ansi, layout, fuzzy, formatting
```

## `ansi` — widths, clipping, wrapping

### Constants

`RESET` (`\x1b[0m`), `BOLD`, `DIM_OFF` (`\x1b[22m`, turns bold/dim off
without touching colour), `ITALIC`/`ITALIC_OFF`, `UNDERLINE`/
`UNDERLINE_OFF`, `REVERSE`/`REVERSE_OFF`, `TAB_CELLS = 8`.

`style(name)` returns a theme slot by name (`ansi.style("dim_style")`).
`dim()` and `tag()` are `style("dim_style")` and `style("tag_style")`.

### `char_width(ch) -> int` and `width(text) -> int`

`char_width` is the authority, memoized. `width` is what you call on
styled text; `visible_width` is an alias for it.

| Code points | Cells |
|---|---|
| ASCII, most other characters | 1 |
| Combining marks, U+200B/C/D, U+2060, U+20E3 (keycap), U+FEFF, variation selectors, skin tones | 0 |
| East-Asian `W`/`F` | 2 |
| East-Asian `A` (ambiguous: `·`, `─`, `│`, `●`, `→`) | 2 or 1, depending on policy below |

`width()` strips CSI/OSC escapes first, then handles three things
`char_width` alone doesn't: a tab jumps to the next multiple of 8
(`width("a\tb") == 9`), VS16 (U+FE0F) promotes the previous character to
2 cells, and ZWJ (U+200D) glues the next glyph into the current one's
cells. Plain ASCII without tabs takes a `len()` fast path.

```python
ansi.width("hello")                      # 5
ansi.width("你好")                        # 4
ansi.width("\x1b[1mhi\x1b[0m")           # 2
ansi.strip_ansi("\x1b[1mhi\x1b[0m")      # 'hi'
```

### Ambiguous-width policy

Most terminals draw ambiguous glyphs (`─`, `│`) in one cell. Some draw
them in two, which doubles every rule you print. `ansi.py:91` decides:

1. `set_ambiguous_wide(True/False)` — an explicit pin. Hosts set this
   from `Terminal.probe_ambiguous_width()`. Pass `None` to unpin.
2. `VX_AMBIGUOUS_WIDTH`: `wide`/`double`/`2`, or `narrow`/`single`/`1`.
3. Locale: first set of `LC_ALL`/`LC_CTYPE`/`LANG` with language
   `ja`/`zh`/`ko` → wide.
4. Narrow.

`ambiguous_is_pinned()` tells you whether 1 or 2 already decided it, so
you know whether a probe is worth running. `ambiguous_wide()` forces a
fresh decision (it re-reads env/locale each call; only `char_width`
results are cached, and pinning clears that cache).

### Clipping, padding, fitting

| Function | What it does |
|---|---|
| `clip(text, limit)` | At most `limit` cells, cut on a unit boundary — never splits a wide glyph, a tab stop, or a ZWJ sequence. If the cut lands inside a style or OSC 8 link, the closer is appended so the rest of the string can't restyle whatever follows. `limit <= 0` → `""`. |
| `clip_ellipsis(text, limit)` | Fits → unchanged. `limit == 1` → `"…"`. Otherwise `clip(text, limit-1) + "…"`. |
| `pad(text, target)` | Spaces to `target` cells. Never clips. |
| `repeat(ch, cells)` | Fill `cells` cells with `ch`: `cells // char_width(ch)` copies plus spaces for the remainder. Use this for rules, not `"─" * cols`. |
| `fit_widths(widths, available, *, minimum=3)` | Shrink columns into `available` cells, widest first. Floors are `min(minimum, width)`; empty columns count as 1. Returns widths, `[]` for none, or `None` when the floors don't fit. |

```python
ansi.clip("\x1b[1mhello world\x1b[0m", 5)   # '\x1b[1mhello\x1b[0m'
ansi.clip_ellipsis("hello world", 8)        # 'hello w…'
ansi.repeat("─", 10)                        # 10 glyphs narrow, 5 glyphs + 5 spaces wide-ambiguous
ansi.fit_widths([20, 5, 5], 20)             # [10, 5, 5]
ansi.fit_widths([20, 5], 5)                 # None (floors 3+3 > 5)
```

### Wrapping

- `wrap(text, limit)` — word wrap by paragraphs. Empty paragraph → one
  `""` row. SGR state at a break is re-emitted on the next row. A word
  longer than the row hard-splits on unit boundaries. `limit <= 0` →
  `[text]`.
- `hard_wrap(text, limit)` — character-wise, for code and paths. Not
  ANSI-aware: escapes count as width-1 characters. Plain text only.
- `wrap_cached` / `hard_wrap_cached` — memoized versions, tuples back,
  treat as read-only. The cache keys on the styled text, so a theme
  change gives different keys, not stale rows.

### Links and highlighting

- `osc8(url, text)` — OSC 8 hyperlink around `text`. URL is sanitized
  (printable, no ESC/backslash); nothing left → `text` returned plain.
- `link_at(text, col)` — destination covering display column `col`, or
  `None`. Note it walks per-character `char_width`, without the ZWJ/VS16
  joining `width()` does.
- `highlight_matches(text, spans)` — reverse-video `(start, end)`
  character spans (indices into the escape-stripped text) with SGR 27
  off-switches, so colours around the match survive.

### `markup_to_ansi(text)` (`ansi.py:623`)

`[dim]x[/dim]` → ANSI. Attributes: `bold dim italic underline blink
reverse strike`. Named colours all collapse to the theme's `dim_style`
code — the palettes are monochrome on purpose. `[term-code]` is the
inline-code slot. Unknown tags and unmatched closers pass through
literally. Unclosed openers style to the end of the string.

One trap: `[#ff0000]` doesn't parse. The tag regex needs a leading
letter or underscore, so hex tags (and `[color=#…]`, which has `=` in it)
come out literal, even though there's a hex branch in `_sgr_for_tag`
that the regex can never reach.

## `layout` — flex and grid in cells

Geometry only. You get `Rect`s, you paint into them yourself. `layout.py:28`
exports `Item`, `Rect`, `flex`, `flex_column`, `flex_row`, `grid`,
`grid_tracks`.

```python
layout.flex_row([2, layout.Item(2, grow=1)], 10, gap=1)
# [Rect(x=0, y=0, width=2, height=1), Rect(x=3, y=0, width=7, height=1)]
layout.grid_tracks("10ch 1fr 2fr", 40)   # [10, 10, 20]
```

### `Rect(x=0, y=0, width=0, height=0)` (frozen)

`right`/`bottom` properties. `inset(*, x=0, y=0)` shrinks from both
sides, clamped at 0.

### `Item` (frozen, `layout.py:55`)

| Field | Default | Notes |
|---|---|---|
| `width`, `height` | `0` | Natural size. |
| `grow` | `0.0` | Free space shared in this proportion. |
| `shrink` | `1.0` | Shrink weight is `shrink × base size`. |
| `basis` | `None` | Flex base; `None` means width (row) or height (column). |
| `min_width` | `0` | Floor on the **main axis, both directions**. In a column it floors the height — `flex_column([Item(height=1, min_width=3), Item(height=5)], 10, height=4)` gives the first item height 3. |
| `max_width` | `None` | Horizontal only. Column heights are unbounded. |
| `order` | `0` | Placement order. Rects still come back in input order. |
| `col_start`, `col_end`, `row_start`, `row_end` | `None` | 1-based grid lines. Span is `end − start` when both set. |
| `col_span`, `row_span` | `1` | Grid spans when no end line. |

Plain ints work anywhere an `Item` does, and convert to
`Item(width=int, height=1)`. In a row that's the item's width. In a
column it's the cross-axis width (invisible under the default `stretch`)
with height 1 — `flex_column([2, 3], 10, gap=1)` gives two height-1
full-width rects. Use `Item(height=…)` for columns.

### Flex

```python
flex_row(items, width, *, gap=0, row_gap=None, justify="flex-start",
         align="stretch", wrap=False) -> list[Rect]
flex_column(items, width, *, height=None, gap=0, justify="flex-start",
            align="stretch") -> list[Rect]
flex(items, width, height=None, *, direction="row", gap=0, row_gap=None,
     column_gap=None, justify="flex-start", align="stretch", wrap=False) -> list[Rect]
```

- `flex_row`: left to right in `width`. `wrap=True` sends overflowing
  items (measured at basis size, before grow/shrink) to a new line,
  `row_gap` rows apart (`row_gap=None` → use `gap`). Line height is the
  tallest item on it; `stretch` (the default `align`) makes every item
  that tall.
- `flex_column`: top to bottom, `width` wide. `height=None` → exactly as
  tall as the items plus gaps. `align` is horizontal here.
- `flex`: `direction` is `row`, `row-reverse`, `column`, or
  `column-reverse`. Anything else raises `ValueError`. Reversals return
  rects in input order.
- Distribution is CSS-like: grow by `grow`, shrink by `shrink × base`,
  bounded by min/max, capped items leave the pool each round. Then
  `justify` spreads what's left.

Vocabulary:

| Parameter | Values |
|---|---|
| `justify` | `flex-start`/`start`/`left`, `flex-end`/`end`/`right`, `center`, `space-between`, `space-around`, `space-evenly`. Unknown → `flex-start`. |
| `align` | `stretch`, `flex-start`/`start`/`top`/`left`, `flex-end`/`end`/`bottom`/`right`, `center`, `baseline` (= `flex-start`). Unknown → `stretch`. |

### `grid_tracks(template, width, *, gap=0, auto_widths=None) -> list[int]`

Fixed and percent tracks take cells first. `fr` tracks, and `auto`
tracks with no measurement in `auto_widths`, share the rest.

| Token | Meaning |
|---|---|
| `10ch`, `10px`, `10` | 10 cells |
| `2em`, `2rem` | 4 cells (horizontal em = 2 cells in this module) |
| `50%` | half of `width` |
| `1fr`, `2fr` | weighted share of the remainder |
| `auto` | `auto_widths[i]` if given, else a weight-1 flex track |
| `repeat(3, 1fr)` | expanded 3 times |
| `repeat(auto-fill, 8ch)` | `max(1, (width + gap) // (fixed + gap))` copies, `fixed` = first fixed inner token, 0 if none |
| `minmax(5ch, 12ch)` | the **max** bound only: `12` |

### `grid(items, width, *, columns=1, gap=0, row_gap=None, column_gap=None, align_items="stretch", justify_items=None) -> list[Rect]`

`columns` is a template string, a count (equal `1fr` tracks), or explicit
widths (read as `ch`). Items auto-place in row order, `order` honoured,
explicit `col_start`/`row_start` and spans honoured. An `auto` track
measures the single-column items in it; spanning items contribute
`ceil(width / span)`. Rows are as tall as their tallest item.
`justify_items` defaults to `align_items`. Non-stretch items keep their
own size (0 = fill) aligned in the cell.

## `fuzzy` (`fuzzy.py`)

Subsequence matching ported from pi-mono, scores flipped so higher wins.

`fuzzy_match(query, text) -> (score, positions)`. Case-insensitive.
Empty query → `(1.0, [])`. Not a subsequence → `(0.0, ())` (`NO_MATCH`).
A contiguous substring is tried first — greedy walking anchors
`"claude-opus-5"` on the `c` in *anthropic* and never reaches the real
run. Scoring: consecutive steps pay +5 and escalating, a match starting
at a word boundary (`-_./:` or space before it, or position 0) pays +10,
gaps cost 2/cell, late positions 0.1/cell. Covering exactly one token
pays +100, where token edges are only whitespace, `/`, `:` — a `-`/`.`/
`_` continues an identifier, so `"claude-opus-5"` inside
`"claude-opus-5-fast"` gets no bonus.

```python
fuzzy.fuzzy_match("opus", "anthropic/claude-opus-5")   # (32.6, (17, 18, 19, 20))
```

`fuzzy_filter(items, query, get_text)` splits the query on whitespace
and `/`, every token must match, scores sum, sort is descending with
ties keeping input order. Empty query → `list(items)` unchanged.

`menu.Menu` filters on `f"{label} {detail}"` — metadata isn't searched.

## `formatting` (`formatting.py`)

`format_tokens(n)` — 1024-based, one decimal, trailing `.0` dropped:
`940` → `"940"`, `1024` → `"1k"`, `1536` → `"1.5k"`, `33800` → `"33k"`,
`2**20` → `"1M"`, `1200000` → `"1.1M"`.

`strip_markdown_for_collapsed_text(text)` — one line of markdown flattened
to its words: code-span contents kept, other `*`/`_` markers stripped.
No `*`, `_`, or backtick in the line → returned as-is.
