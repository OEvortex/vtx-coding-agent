# Painting: canvas, cache, theme

Source: `canvas.py`, `cache.py`, `theme.py` in
`packages/term/src/ctx/term/`. You build a full frame as row strings,
`canvas` works out the smallest escape sequence that makes the screen
match, `cache` says when rows are stale, `theme` holds the colours.

```python
from ctx.term import canvas, cache, theme
```

## `canvas.Painter` (`canvas.py:56`)

One instance per screen. `paint()` returns `""` when nothing changed —
quiet frames shouldn't cost a write.

```python
p = canvas.Painter()
p.paint(["hi"], 5)                    # '\x1b[?2026h\x1b[1;1Hhi   \x1b[?2026l'
p.paint(["hi"], 5)                    # ''  (unchanged)
p.paint(["hi!"], 5, cursor=(0, 3))   # changed-only row + caret placement
```

### `paint(rows: list[str], cols: int, cursor: tuple[int, int] | None = None) -> str` (`canvas.py:75`)

| Parameter | Description |
|---|---|
| `rows` | Full frame, one styled string per row. |
| `cols` | Width in cells. Every row is clipped/padded to exactly this. |
| `cursor` | 0-based `(row, col)`, clamped into the frame. `None` hides the cursor. |

Rules:

- Rows are written at absolute positions (`ESC[<n>;1H`) and padded to full
  width. No newlines, ever — painting can't scroll the screen, which is
  what keeps the composer on the bottom row. `Terminal` turns autowrap off
  for the same reason (see [terminal.md](terminal.md)).
- A non-empty frame is wrapped in DEC 2026 synchronized output. Terminals
  that don't know it ignore it.
- Full repaint on: first paint, after `reset()`, height change, width
  change. Otherwise only changed rows go out.
- The caret is re-placed whenever any row was repainted (each row write
  leaves the cursor in that row's last cell) or when it moved.
- Cursor show/hide is emitted on transitions only. The painter starts out
  assuming hidden, matching what `Terminal.enter()` leaves behind.
- Row clipping/padding is memoized per row string (16 384-entry LRU). The
  key is the row itself, so a theme change — different escapes in the row —
  misses the cache instead of serving stale colours.

### `reset() -> None`

Forget the last frame. Next `paint()` is a full repaint.

## `cache` (`cache.py`)

Rendered rows depend on the block's fields and on globals (active theme,
expansion state). Two counters cover that: a per-block revision and a
global generation.

| Function | Description |
|---|---|
| `generation() -> int` | Current paint generation, starts at 0. Rows built under an older one are stale. |
| `bump_generation() -> None` | Say "global render state changed". `theme.apply_theme()` and `Viewport.invalidate()` call it. Call it yourself if you mutate something blocks read while drawing. |

`Revisioned` (`cache.py:31`) is the per-object version:

- Assigning an attribute bumps `_rev` unless the new value **is** the
  object already stored. Identity, not equality — same object, no bump;
  equal copy, bump.
- In-place mutation of a container is invisible to `_rev`. If a render
  depends on list contents, fold them into your own `signature()`.
- `signature() -> tuple` returns `(_rev,)`. Override it to include
  whatever else matters.

The `Viewport` cache keys on `(identity, width, generation, signature)`.
Details in [widgets.md](widgets.md#block-protocol-and-the-row-cache).

## `theme`

Two built-ins, both frozen dataclasses of SGR strings: `VX_DARK`
(`name="vx-dark"`, the default) and `VX_LIGHT` (`name="vx-light"`).

```python
theme.current().name            # 'vx-dark'
theme.apply_named("light").name # 'vx-light'
theme.available_themes()        # [('vx-dark', 'vx dark'), ('vx-light', 'vx light')]
```

### `Theme` fields (`theme.py:69`)

`name: str`, `light: bool`, then one SGR slot per role: `divider_style`,
`hint_style`, `statusline_style`, `tag_style`, `subtitle_style`,
`system_notice_label_style`, `system_notice_text_style`, `dim_style`,
`warning_style`, `green_style`, `red_style`, `diff_added_style`,
`diff_removed_style`, `diff_ctx_style`, `diff_added_marker_style`,
`diff_removed_marker_style`, `approval_button_active_style`,
`approval_button_inactive_style`, `tooltip_style`,
`selected_completion_style`, `permission_auto_style`,
`user_card_marker_style`, `user_card_accent_style`, `inline_code_open`,
`inline_code_close`, `task_completed_open`, `tool_stdout_style`,
`tool_stderr_style`, `link_style`. Plus `syntax: SyntaxPalette` and
`swarm: SwarmPalette`.

Each slot is a complete escape, e.g. `"\x1b[38;5;255m"`. Append
`ansi.RESET` yourself. Note `green_style`/`red_style` are grey in both
built-ins (`252` dark, `238` light). The chromatic slots in vx-dark are
the diff colours, `link_style` (`75`), and the swarm palette.

`SyntaxPalette` (`theme.py:19`): `keyword_style`, `string_style`,
`number_style`, `comment_style`, `function_style`, `variable_style`,
`operator_style`. The markdown highlighter uses the first four.

`SwarmPalette` (`theme.py:30`): `accent`, `working`, `blocked`, `waiting`,
`killed`, `ok`, `fail`, `clock`, one colour per tool family (`bash`,
`read`, `edit`, `search`, `web`, `task`, `board`, `tool`), and `people`
(one colour per board member, chosen by name so it doesn't move between
frames). It exists because a dashboard needs several accents at once, and
state colours that stay coloured even where `green`/`red` are grey.

### Functions

`current() -> Theme` — the active theme. `VX_DARK` until `apply_theme()`
runs. Renderers read `theme.current().<slot>` directly; that's the whole
mechanism.

`apply_theme(theme: Theme | None = None) -> Theme` (`theme.py:501`) — set
the active theme (`None` re-resolves from the environment), return it.
Two side effects: if colours are disabled, every slot is emptied
(`syntax` field by field, `swarm.people` becomes `()`), and the paint
generation is bumped so cached rows rebuild. Use this, not a bare
assignment, when the palette changes.

`apply_named(name: str) -> Theme` (`theme.py:398`) — switch by id.
Lowercased first. `dark`/`vx-dark`/`default`/`""` → dark,
`light`/`vx-light` → light. Anything else is a host theme id, and an
unknown one raises `ValueError("Unknown theme: <name>")`.

`selected_theme() -> Theme` (`theme.py:452`) — resolve without applying:
`VX_THEME` pin first (`light`/`vx-light`/anything ending `-light` → light,
any other non-empty value → dark), then `COLORFGBG` (last `;`-field ≥ 7 →
light, unparseable → dark), then dark. Note this is not the same rule as
`apply_named`: `VX_THEME=foo-light` selects light, but
`apply_named("foo-light")` raises unless a host theme has that name.

`available_themes() -> list[tuple[str, str]]` — the two built-ins as
`(id, label)`, plus whatever the host listing returns. A listing that
raises contributes nothing.

`colors_enabled() -> bool` — `False` if `NO_COLOR` is present in the
environment (any value) or `TERM` is `dumb`. Layout doesn't change; only
the escapes go away, at `apply_theme` time.

`motion_reduced() -> bool` — `True` if `VX_REDUCED_MOTION` is set to
something other than `0`/`false`/`off`/`no`.

`register_theme_source(lookup, listing=None) -> None` (`theme.py:282`) —
register host palettes. `lookup(id) -> dict | None` maps an id to a
colours dict; `listing() -> [(id, label)]` feeds pickers. Exceptions from
either are swallowed at call time.

`theme_from_colors(theme_id: str, colors: dict) -> Theme | None`
(`theme.py:297`) — build a `Theme` from a host colours dict (`#rrggbb`
values → truecolor SGR). Empty dict → `None`. Roles: `fg` (default
`#e5e7eb`), `dim` (`#6b7280`), `muted` (=dim), `accent` (=fg), `title`
(=accent), `error` (=fg), `success` (=`diff_added`), `notice` (=muted),
`border` (=dim), `diff_added` (`#00c853`), `diff_removed` (`#ff1744`), `selected`,
`info`, `warning`, `markdown_code`, and a `syntax` sub-dict. `light` is
whether `bg` luminance is over 0.5. The swarm palette borrows these roles.
