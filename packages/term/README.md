# ctx-term

The product-neutral terminal-UI toolkit behind `ctx-agent`'s TUI.

`ctx-term` owns the parts of a terminal interface that are not about any one
product: raw-mode input (POSIX termios and the Windows VT console) and key
decoding, cell widths and wrapping, an absolute-row canvas with a changed-row
diff, an invalidation cache, vx's two colour palettes, and the markdown /
HTML / LaTeX / image renderers that turn source text into styled rows. On top
of those it ships neutral widgets — a text composer with built-in scrolling
for large buffers, a filterable picker, a block viewport, the chrome (rules,
status lines, chips, pills and boot frames) a terminal UI is assembled from,
and a flex/grid layout engine that allocates cell rectangles for a host to
paint into.

```python
from ctx.term import ansi, canvas, composer, keys, menu, terminal, theme

term = terminal.Terminal()
with term:
    painter = canvas.Painter(term.columns, term.rows)
    painter.clear()
    painter.write(0, 0, f'{theme.current().hint_style}hello{ansi.RESET}')
    painter.flush()

# A composer and a picker are plain state, painted by the same canvas.
box = composer.Composer()
rows, caret_row, caret_col = composer.composer_rows(box.text, box.cursor, 80, 3)
items = [menu.MenuItem("model-a"), menu.MenuItem("model-b")]
conversation = menu.Menu(items=items)
conversation.render(80)
```

`ctx-agent`'s `ctx.code.tui` package builds vx's transcript, composer, sidebar
and panels on top of these primitives. Applications that only need the
foundation can depend on `ctx-term` alone; it does not import the agent, the
CLI, or an application's config.

## Layers

| module | what it owns |
| --- | --- |
| `terminal` | raw mode (POSIX termios or Windows VT console), bracketed keys, window size, alternate screen |
| `keys` | stdin bytes → key events |
| `ansi` | widths, wrapping, clipping, SGR styles |
| `canvas` | absolute-row painting, changed-row diff |
| `cache` | paint generation and revisioning |
| `theme` | vx-dark / vx-light and a host palette hook |
| `layout` | flex row/column and grid track allocation as cell rectangles |
| `markdown` | headings, lists, fences, quotes, tables, inline styles |
| `html` | an HTML + small CSS subset (incl. flex/grid layout and pseudo-classes), rendered to rows |
| `latex` | TeX math converted and laid out as a grid (matrices, cases, aligned, display radicals) |
| `graphics` | half-block, quadrant and braille image cells (optional; install `ctx-term[graphics]` for Pillow) |
| `composer` | text wrapping, caret placement, built-in scrolling, paged window, editable `Composer` |
| `menu` | picker item/window/rows, fuzzy-filterable `Menu` |
| `viewport` | block row cache, scroll anchor, search and the visible window |
| `chrome` | rules, status line, chips, centred pill, composer block, boot frame |
| `fuzzy` | subsequence matching for completions and pickers |
| `clipboard` | OSC 52 and platform-native copy |
| `formatting` | token and text formatting helpers |
