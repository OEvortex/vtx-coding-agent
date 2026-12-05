# Widgets: composer, menu, viewport, chrome

Source: `composer.py`, `menu.py`, `viewport.py`, `chrome.py` in
`packages/term/src/ctx/term/`. Plain state plus row math. The host dispatches
keys and paints; see [painting.md](painting.md).

```python
from ctx.term import composer, menu, viewport, chrome
```

## `composer`

Functions first, for hosts that own their own scroll offset. Then the
`Composer` class, which does editing + history + scrolling itself.

Constants: `PROMPT = "❯ "`, `CONTINUATION = "  "`, `INDENT = 2`.

| Function | Returns |
|---|---|
| `wrap_input(text, cols, *, indent=2)` | `(start, end)` char ranges per visual row. Breaks at `\n` and at `cols - indent` cells. Always ≥ 1 row. |
| `caret_visual(text, cursor, cols, *, indent=2)` | `(row, 0-based column)` of the caret. |
| `caret_window(text, cursor, cols, max_rows, *, indent=2)` | `(total rows, caret row, first row keeping caret visible)`. |
| `clamp_scroll(text, cols, max_rows, scroll, *, indent=2)` | Scroll offset clamped to `[0, total - max_rows]`. |
| `prompt_row(label, cols)` | Dim label row for above the prompt, ellipsis-clipped. |

### `render_rows(text, cursor, cols, max_rows, *, secret=False, scroll=None, prompt=PROMPT, continuation=CONTINUATION, indent=INDENT, scrollbar=False)`

Returns `(rows, caret_row, caret_col)`. Always exactly `max_rows` rows,
blank-padded. First row gets `prompt`, the rest `continuation`.

- `scroll=None` follows the caret. A pinned `scroll` is clamped into
  range, and if the caret lands outside the window the caret row comes
  back **negative**. That's the "hide the cursor" signal.
- `secret=True` shows `"•" * len(text)`. Same length, so the caret stays
  put — but newlines are masked too, so a multi-line secret renders as
  one run of bullets.
- `scrollbar=True` puts `▲`/`▼`/`↕` in the last cell when content is
  off-screen.

### `class Composer(text="", cursor=0, history=[], scroll=0)` (`composer.py:164`)

Fields: `text`, `cursor` (char index), `history` (submitted prompts),
`scroll` (first visible row — an int with methods on it, see scrolling
below). Property: `empty`.

```python
box = composer.Composer()
box.set("hello")          # cursor to end by default
box.insert("!")
box.word_left(); box.backspace()
sent = box.submit()       # records history if worth recording, clears, returns text
rows, caret_row, caret_col = box.rows(cols, 3)
```

Reading: `take() -> (before, after)` split at the caret.

Editing — each one clears the history walk and unpins scrolling:

| Method | Notes |
|---|---|
| `set(text, cursor=None)` | Cursor defaults to end, clamped into range. |
| `insert(chunk)` | Caret advances past the chunk. |
| `backspace() -> bool` | `False` at position 0. |
| `delete() -> bool` | `False` at end of text. |
| `clear()` | Empties everything, scroll and draft included. |

Movement — each returns whether the caret moved, and unpins scrolling:

`move(delta)`, `left()`, `right()`, `line_start()`, `line_end()` (line =
`\n`-delimited), `word_left()`/`word_right()` (word chars are
`isalnum() or "_"`).

`move_row(delta, cols)` — Up/Down inside a wrapped buffer. Moves by
visual row and tries to keep the cell column. This is not history: the
host decides when Up/Down means history (usually: caret already on the
first/last visual row).

History:

- `submit()` — appends to `history` only if the text is non-blank after
  `strip()` and not a repeat of the last entry. Always clears and returns
  the text.
- `history_prev()` — first call saves the current buffer as the draft,
  then walks back.
- `history_next()` — walks forward; past the newest entry it restores the
  draft.

Scrolling. `box.scroll` is both the offset (a plain int — compare it,
assign it, do arithmetic) and the controls:

```python
box.scroll.up()          # pin the window 1 row up (amount=1 default)
box.scroll.down(3)       # 3 rows down
box.scroll.by(-2)        # signed delta
box.scroll.page.up()     # one screenful (view height, else 10)
box.scroll.page.down()
box.scroll.top()         # first row
box.scroll.bottom()      # last window
box.scroll.follow()      # unpin, follow the caret
box.scroll.reveal()      # scroll to caret unless pinned
box.scroll.pinned        # True while pinned away from the caret
box.scroll = 2           # assigning also pins
```

Default is following the caret. Any edit or caret move unpins.
`reveal()` scrolls unless pinned (a pinned window just gets clamped);
`follow()` unpins and scrolls.

All scroll methods return the new offset and take optional
`cols`/`max_rows`, falling back to the view remembered from the last
`rows()` call. `follow()` and `bottom()` raise `ValueError` if they have
neither. `by()` without dimensions pins an unbounded offset and clamps on
the next render.

`rows(cols, max_rows, *, secret=False, prompt=PROMPT, continuation=CONTINUATION, indent=INDENT, scrollbar=False)` renders with the composer's scroll state, updates `scroll` to what's actually shown, and remembers the view. Same negative-caret-row rule as `render_rows`.

## `menu` — picker (`menu.py`)

Header with count and range, then label / description / metadata rows,
metadata pinned right. Constants: `MENU_MAX_ROWS = 6`, `MENU_LABEL_GAP =
3`, `MENU_MIN_DESCRIPTION = 24`, `MIN_LABEL = 14`.

`MenuItem(label, detail="", metadata="", value="")`. `value` is what your
callback gets; it defaults to `""`, so fall back to `label` yourself when
unset.

| Function | Notes |
|---|---|
| `window(count, selected, max_rows)` | `(start, end)` visible range, edge-style scrolling. |
| `header(*, noun, count, start, end, cols, type_hint=False)` | Dim `"<noun> <count>"` plus `" · type to filter"` if asked; the `start+1–end` range goes right when the window is partial. |
| `column_widths(available, max_label, max_meta, reserved)` | Column widths for custom rows: label gets what it needs, metadata at most a third of the rest, label keeps `MIN_LABEL` before metadata may push it. `rows()` doesn't use this — it measures the shown items itself. |
| `rows(*, cols, items, selected, noun="Commands", type_hint=False, max_rows=6)` | Header, blank row, items. Selection is brightness only, no caret. Metadata only shows if it fits with `MENU_MIN_DESCRIPTION` kept for the description. Empty items or `cols <= 0` → `[]`. |
| `hint(*, cols, variants)` | First variant in the given order that fits `cols`; if none do, the **last** one (conventionally the shortest, like `"esc"`). |

### `class Menu(items=[], selected=0, query="", noun="Commands", filterable=True, type_hint=False, max_rows=6)` (`menu.py:161`)

`selected` indexes the *filtered* list.

| Method | Notes |
|---|---|
| `filtered()` | All items if query empty or `filterable=False`; else fuzzy over `f"{label} {detail}"`. Metadata is not searched. |
| `current()` | Selected item, clamped; `None` when the filtered list is empty. |
| `move(delta) -> bool` / `up()` / `down()` | Clamped movement. `False` on empty (and `selected` resets to 0). |
| `set_query(q)` | Sets query, `selected = 0`. |
| `render(cols)` | Rows for the filtered list; noun becomes `"<noun> · <query>"` while querying. `[]` when nothing matches. Type hint only shows while the query is empty. |

## `viewport` — block transcript (`viewport.py`)

Owns a list of blocks, caches their rows, holds your place while text
streams in, prunes to a history limit, and does search. Host supplies
three things: `spacing`, `pinned`, `fold`.

### Blocks

A block is anything with this shape (`viewport.py:24`). No base class
needed; `cache.Revisioned` is the usual starting point.

```python
class Block(Protocol):
    kind: str
    def rows(self, width: int) -> list[str]: ...
    def parts(self) -> tuple[Any, ...]: ...
    def cacheable(self) -> bool: ...
    def signature(self) -> tuple | int: ...
```

The viewport calls `rows`, `cacheable`, `signature`, and reads `kind`.
It never calls `parts()` — that's for the host's block layer (the Ctx
TUI's blocks return their sub-blocks from it).

Cache entries key on `id(block)` plus identity, width, generation, and
signature. A streamed token re-renders one block, not the transcript.
`cacheable() == False` blocks are never stored. `touch()` rebuilds the
window from cache; `invalidate()` also bumps the paint generation, so
everything re-renders (theme switches, global toggles).

`Fold` is the pruned-rows marker protocol: a block with a mutable
`dropped: int`. The viewport updates it with the cumulative count.

Hooks (`viewport.py:44`):

| Hook | Signature | Default |
|---|---|---|
| `spacing` | `(prev_kind: str \| None, kind: str) -> int` blank rows before a block | 0 |
| `pinned` | `(block) -> bool` leading blocks pinned above the tail | none |
| `fold` | `(dropped_rows: int) -> Fold` marker factory, called with the cumulative total | `None` = prune silently, count still kept |

### `class Viewport(*, spacing=None, pinned=None, fold=None)` (`viewport.py:63`)

Public state: `blocks`, `scroll`, `history_rows` (0 = unlimited),
`dropped_rows`, `fold`, `follow`, `unseen`, `search`, `search_matches`,
`search_index`. `_pinned_rows` is 2, private.

Content:

- `add(block)` — append, mark dirty. Doesn't yank the view; `_rebuild`
  moves the anchor by the growth instead.
- `remove(block) -> bool` — by identity, evicts the cache entry too.
- `clear()` — everything, search included.
- `tail()` — last block or `None`.
- `lines(width)` / `total(width)` — all rows; rebuilds when dirty or the
  width changed.
- `limit_history(rows)` — 0 keeps everything. Pruning is lazy (next
  rebuild) and never drops pinned leading blocks, the fold marker, or the
  tail block. Without a `fold` factory, rows still drop and count.
- `touch()` / `invalidate()` — see cache notes above.

Window and scrolling. `scroll == 0` is the tail (`follow=True`). Scrolled
up, new rows below move the anchor and bump `unseen` instead of sliding
what you're reading. Pruned rows above shift indices but aren't counted
as growth. A width change doesn't hold the anchor at all.

- `visible(width, height) -> list[str]` — exactly `height` rows
  (`height` clamped to ≥ 1). Last row is always blank (the gap above the
  divider). On overflow the pinned head (2 rows) stays put above the tail.
- Scrolling is on the offset itself, same as the composer. `vp.scroll`
  is the rows-back-from-tail int; the methods move it:

  ```python
  vp.scroll.up()          # 1 row into history (amount=1 default)
  vp.scroll.down(3)       # 3 rows toward the tail
  vp.scroll.by(-2)        # signed delta, positive = back into history
  vp.scroll.page.up()     # height - 2 rows back
  vp.scroll.page.down()
  vp.scroll.bottom()      # back to the tail, `unseen` cleared
  ```

  Each takes optional `width`/`height`, falling back to the last
  `visible()` call. With neither, `ValueError`. All clamp through one
  formula.

Search:

- `set_search(query, width)` — case-insensitive over `ansi.strip_ansi`
  rows. `search_matches` is `(row, start, end)` spans into the plain row;
  recomputed on every rebuild. Blank query clears.
- `search_next(delta, width, height)` — cycles (`n`/`N`), scrolls the
  match into view, returns it or `None`.
- `highlight(rows)` — reverse-videos matches on screen. Only works on the
  exact list last returned by `visible()`; any other length and it hands
  the rows back unchanged.

## `chrome` — frame furniture (`chrome.py`)

Colours from `theme`, widths measured in cells via `ansi`. No product
words in here; you supply those.

| Function | What it does |
|---|---|
| `rule(cols)` | `─` across the full width in `divider_style`, via `ansi.repeat` so cell count is right even in ambiguous-wide terminals. |
| `status_line(*, cols, left, right="")` | Left text clipped (statusline style), right note dim and pinned right, padded to `cols`. If the note doesn't fit beside the left text, the note is dropped and the left side takes the whole row. |
| `centered_pill(label, *, cols, uri=None)` | `" label "` in `tooltip_style`, centred, space-padded to full width. `uri` wraps it in OSC 8. Label clipped to `cols - 2` first. |
| `chip_row(chips, *, cols, hint="", marker="⧉ ")` | Chips joined by two spaces, then the dim hint after three spaces. Two-space left inset, clipped to `cols`. |
| `input_block(text, cursor, *, cols, max_rows, prompt=None, above=(), secret=False, scroll=None)` | Rule, optional prompt label, your `above` rows, composer. Returns `(rows, caret)` with caret inside the block, or `None` when a pinned scroll hides it. |
| `frame(head, foot, *, rows)` | Exactly `rows` rows: head clipped to make room for the foot, blank-filled between. Foot taller than `rows` gets its tail cut. |

Typical assembly: `chrome.frame(transcript, chrome.input_block(...)[0], rows=height)` into `canvas.Painter`.
