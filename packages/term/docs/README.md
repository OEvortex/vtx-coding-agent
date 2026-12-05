# ctx-term documentation

`ctx-term` is the terminal toolkit under the Ctx TUI. Raw terminal access,
key decoding, cell widths, a diffing canvas, flex/grid layout, a few
plain-state widgets, and markdown/HTML/LaTeX/image renderers. It does not
import the agent, a CLI, or any app config. The host owns the event loop
and painting.

| | |
|---|---|
| Package | `ctx-term` 0.1.0 (`packages/term/pyproject.toml`) |
| Import name | `ctx.term` (namespace package, `packages/term/src/ctx/`) |
| Python | ≥ 3.12 |
| Core dependencies | none, stdlib only |
| Optional extra | `ctx-term[graphics]` → `pillow>=12.1.1`, only for `ctx.term.graphics` codecs/resizing |
| License | Apache-2.0 |

## Pages

- [api-reference.md](api-reference.md) — index of every public symbol, exception, and env var.
- [terminal.md](terminal.md) — `Terminal`, `KeyDecoder`, clipboard.
- [painting.md](painting.md) — `Painter`, cache, theme.
- [text-and-layout.md](text-and-layout.md) — `ansi`, `layout`, `fuzzy`, `formatting`.
- [widgets.md](widgets.md) — `Composer`, `Menu`, `Viewport`, `chrome`.
- [markdown.md](markdown.md) — markdown renderer.
- [html.md](html.md) — HTML/CSS renderer and its builder.
- [latex.md](latex.md) — LaTeX math.
- [graphics.md](graphics.md) — images, GIFs, pixel protocols.

Import submodules explicitly (`from ctx.term import ansi`). `ctx.term`
names them in `__all__` but doesn't import them, so `ctx.term.canvas`
after a bare `import ctx.term` raises `AttributeError`.

## Install

```bash
pip install ctx-term
pip install "ctx-term[graphics]"

# from this repo, at the root:
pip install packages/term
uv run python -m pytest packages/term/tests/test_canvas.py   # one file at a time
```

## Minimal frame

Decode keys, update state, build rows, paint what changed.
`Painter.paint` returns `""` for an unchanged frame, so idle loops write
nothing.

```python
from ctx.term import ansi, canvas, composer, terminal, theme

term = terminal.Terminal()
painter = canvas.Painter()
box = composer.Composer()
box.set("hello")

with term:  # raw mode + alternate screen, restored on exit
    _rows, cols = term.size()
    composer_rows, caret_row, caret_col = box.rows(cols, 3)
    frame = [
        f"{theme.current().hint_style}hello{ansi.RESET}",
        *composer_rows,
    ]
    # Painter cursor is 0-based (row, col)
    term.write(painter.paint(frame, cols, cursor=(1 + caret_row, caret_col)))
```

```python
from ctx.term import keys

decoder = keys.KeyDecoder()
decoder.feed(b"hi\x1b[A")        # ['h', 'i', 'up']
decoder.feed(b"\x03\x1bb")       # ['ctrl+c', 'alt+b']
decoder.feed(b"\x1b[<64;10;5M")  # ['mouse:wheelup:10:5']
```

Layout, widgets, and renderers need no terminal:

```python
from ctx.term import html, layout, markdown, menu
from ctx.term.latex import preprocess_latex

layout.flex_row([2, layout.Item(2, grow=1)], 10, gap=1)
# [Rect(x=0, y=0, width=2, height=1), Rect(x=3, y=0, width=7, height=1)]

picker = menu.Menu(items=[menu.MenuItem("model-a"), menu.MenuItem("model-b")])
picker.render(80)  # ['Commands 2', '', '  model-a   ', '  model-b   '] (styled)

markdown.render("# Title\n\n- one\n- two", 40)      # styled rows, no gutter
html.render("<p>Hello <b>world</b></p>", 80)        # styled rows
preprocess_latex(r"$\alpha + \frac{1}{2}$")         # 'α + 1/2'
```

## Layers

Each layer only uses the ones below it, plus `theme` and `cache`.

| Layer | Modules | Owns |
|---|---|---|
| Terminal | `terminal`, `keys`, `clipboard` | raw mode, window size, stdin bytes → events, clipboard |
| Painting | `canvas`, `cache`, `theme` | changed-row diff, paint generation, palettes |
| Text & layout | `ansi`, `layout`, `fuzzy`, `formatting` | cell widths, wrapping/clipping, rect allocation, matching |
| Widgets | `composer`, `menu`, `viewport`, `chrome` | editing, picking, scrolling, frame furniture |
| Renderers | `markdown`, `html`, `latex`, `graphics` | source text/images → styled rows |

Source is under `packages/term/src/ctx/term/`; `latex/` and `graphics/`
are subpackages. `ctx.term.__version__` is `"0.1.0"`.

## Things that will bite you

- Rows are cells, not characters. Measure with `ansi.width`, never
  `len()`. Wide glyphs, combining marks, tabs, and ZWJ emoji all count
  differently than `len` says.
- `Painter` emits `""` until a row, the size, or cursor visibility
  actually changes. Each non-empty frame is one atomic repaint (DEC 2026
  synchronized output where the terminal supports it).
- Widgets hold state and compute rows. They don't read keys or paint.
- No TTY, no TUI. `Terminal.enter()` raises `TerminalError` (`terminal.py:366`).
  Its message tells you to use `-p/--prompt`; that text is written for the
  Ctx CLI. Catch the exception and offer your own fallback.
- The `vx`/`VTX_` names are the real names: theme ids `vx-dark`/`vx-light`,
  env vars `VX_THEME`, `VX_AMBIGUOUS_WIDTH`, `VX_LATEX_UNICODE`, `VTX_GFX`.
  The code still reads those exact strings.

## Platforms

| Platform | Backend |
|---|---|
| Linux, macOS, BSD | `termios`/`tty`/`select`/`TIOCGWINSZ` |
| Windows 10+ | Win32 console via `ctypes` (`kernel32`), VT input/output |

Needs a real TTY and a Unicode font. Mouse, bracketed paste, synchronized
output, and the probes all degrade on terminals that don't answer them —
none of them are fatal.
