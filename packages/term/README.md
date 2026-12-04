# ctx-term

The product-neutral terminal-UI toolkit behind `ctx-agent`'s TUI.

`ctx-term` owns the parts of a terminal interface that are not about any one
product: raw-mode input and key decoding, cell widths and wrapping, an
absolute-row canvas with a changed-row diff, an invalidation cache, fx's two
colour palettes, and the markdown / HTML / LaTeX / image renderers that turn
source text into styled rows.

```python
from ctx.term import ansi, canvas, keys, terminal, theme

term = terminal.Terminal()
with term:
    painter = canvas.Painter(term.columns, term.rows)
    painter.clear()
    painter.write(0, 0, f'{theme.current().hint_style}hello{ansi.RESET}')
    painter.flush()
```

`ctx-agent`'s `ctx.code.tui` package builds vx's transcript, composer, sidebar
and panels on top of these primitives. Applications that only need the
foundation can depend on `ctx-term` alone; it does not import the agent, the
CLI, or an application's config.

## Layers

| module | what it owns |
| --- | --- |
| `terminal` | raw mode, bracketed keys, window size, alternate screen |
| `keys` | stdin bytes → key events |
| `ansi` | widths, wrapping, clipping, SGR styles |
| `canvas` | absolute-row painting, changed-row diff |
| `cache` | paint generation and revisioning |
| `theme` | fx-dark / fx-light and a host palette hook |
| `markdown` | headings, lists, fences, quotes, tables, inline styles |
| `html` | an HTML + small CSS subset, rendered to rows |
| `latex` | TeX math converted and laid out as a grid |
| `graphics` | half-block, quadrant and braille image cells |
| `fuzzy` | subsequence matching for completions and pickers |
| `clipboard` | OSC 52 and platform-native copy |
| `formatting` | token and text formatting helpers |
