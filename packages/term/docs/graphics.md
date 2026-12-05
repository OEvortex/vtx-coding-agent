# Graphics: images as cells, GIFs, pixel protocols

Source: `graphics/` in `packages/term/src/ctx/term/` — `__init__.py`,
`png.py`, `blocks.py`, `quadrants.py`, `braille.py`, `gif.py`,
`palette.py`, `protocols.py`.

Optional dep: `ctx-term[graphics]` (Pillow ≥ 12.1.1). Importing works
without Pillow. Decoding, encoding, and resizing need it — they raise
`ImportError` naming the extra. Same-size `scale` doesn't (it
short-circuits), and neither do `crop`/`dominant`/`palette`/`sixel`,
which are plain buffer work.

Pixels are `RGBA = tuple[width, height, bytes]`, row-major, alpha last.
Cell backends return styled rows for `canvas.Painter`. Pixel protocols
return raw escape strings — different contract, see below.

```python
from ctx.term import graphics        # Caps, detect, render, load, DEFAULT_CELL, RGBA
from ctx.term.graphics import png, blocks, quadrants, braille, gif, palette, protocols
```

## Entry points (`graphics/__init__.py`)

### `Caps` (`__init__.py:68`)

| Field | Default | Meaning |
|---|---|---|
| `sixel`, `kitty`, `iterm` | `False` | Pixel protocols this terminal speaks. |
| `cell: tuple[int, int]` | `(8, 16)` (`DEFAULT_CELL`) | Cell size in pixels, from the probe or the VGA fallback. |
| `probed` | `False` | A live probe got a reply. |
| `source` | `"env"` | `"env"`, `"probe"`, or `"forced"`. |
| `prefer` | `""` | Forced backend name, from `VTX_GFX`. |

| Member | Returns |
|---|---|
| `backends` (property) | Detected pixel protocols in kitty/sixel/iterm order, then `"blocks"`, `"quadrants"`, `"braille"` (always present). |
| `cycle_backends` (property) | `("blocks", "quadrants", "braille")`. Pixel protocols are never hand-cycled. |
| `best() -> str` | `prefer` if it's in `backends`, else first of kitty → sixel → iterm available, else `"blocks"`. `VTX_GFX=bogus` → `"blocks"`. |
| `pixel_box(cols, rows) -> (int, int)` | Pixels in a cols×rows cell rect. `Caps(cell=(10, 20)).pixel_box(3, 2) == (30, 40)`. |

### `detect(term=None, *, timeout=0.3, env=None) -> Caps` (`__init__.py:145`)

Order: `VTX_GFX` forced value (`blocks|quadrants|braille|sixel|kitty|
iterm`, `source="forced"`) → environment hints → live probe if `term`
given.

Env hints: `TERM` containing `xterm-kitty`/`xterm-ghostty`/`ghostty` or
`KITTY_WINDOW_ID` set → kitty. `TERM` of `xterm-sixel`/`sixel` → sixel.
`TERM_PROGRAM=WezTerm` → kitty+iterm+sixel. `iTerm.app` → sixel+iterm.
Under `TMUX`, kitty/iterm get cleared (tmux eats those payloads without
`allow-passthrough`).

Probe (needs `term._fd`): writes `CSI 16 t` + DA1 + `CSI ? u`, reads
replies for up to `timeout`. DA1 attribute `4` → sixel, kitty flags bit
1 → kitty, `CSI 16 t` → cell pixels. Under tmux the probed sixel flag is
thrown away unless the env already vouched for it — tmux 3.4 answers `4`
for every client and you'd splatter a DCS into the buffer. VS Code only
advertises sixel with `terminal.integrated.enableImages` on;
`TERM=xterm-sixel` is the manual hint.

Careful: the probe reads the fd directly. Bytes arriving during it are
eaten, not handed back (unlike `Terminal.probe_ambiguous_width`, which
returns leftovers).

```python
graphics.detect(env={"TERM": "xterm-kitty"})
# Caps(sixel=False, kitty=True, iterm=False, cell=(8, 16), probed=False, source='env', prefer='')
graphics.detect(env={"VTX_GFX": "braille"}).best()   # 'braille'
```

### `render(pixels, max_cols, max_rows, *, backend="blocks", mode="true") -> list[str]`

Cell backends only. `"quadrants"` and `"braille"` dispatch; **anything
else falls back to half-blocks** — including `"sixel"`, `"kitty"`, or a
typo. Pixel protocols go through `protocols.paint`. `mode` is `"true"`
(24-bit) or `"256"` (xterm palette).

### `load(path: str) -> RGBA`

`png.load(path)` with its sidecar cache. Exists but isn't in `__all__`.

## `graphics.png` (`png.py`)

| Function | Notes |
|---|---|
| `decode(data: bytes) -> RGBA` | Anything Pillow opens (PNG incl. palette/16-bit, JPEG, WebP…) → 8-bit RGBA. Bad bytes → `PNGError` (a `ValueError`). |
| `encode(width, height, rgba) -> bytes` | RGBA → PNG bytes, always re-encoded. Wrong buffer length → `ValueError`. |
| `load(path, cache=True) -> RGBA` | Sidecar `<path>.rgba` keyed by size+mtime (`VXRGBA1` header). Write/read failures are silent. Decoding a big sheet costs a few hundred ms, hence the cache. |
| `save(path, width, height, rgba)` | `encode` to a file. |
| `crop(src, x, y, w, h) -> RGBA` | Rectangle out of a sheet. Out of range = transparent. Negative offsets shift. No Pillow. |
| `scale(src, w, h, *, gamma=1.0) -> RGBA` | Same size → `src` itself. Down: alpha-weighted BOX on premultiplied RGBA, so transparent RGB doesn't bleed into edges. Up: NEAREST. `gamma != 1` averages in linear light. Bad target size → `ValueError`. |
| `dominant(src, w, h, *, ink_share=0.16, ink_contrast=90.0) -> RGBA` | Vote-based downscale for flat art. See below. |

Constants: `INK_SHARE = 0.16`, `INK_CONTRAST = 90.0`, `INK_LUM = 200.0`.

Averaging pixel art at 8:1 turns outlines into grey fog. `dominant`
classifies each source pixel (ink/blush/blue/plain), buckets by colour
so antialiased variants vote together, and paints the winning bucket.
Dark ink buckets covering ≥ `ink_share` of the cell's opaque pixels and
≥ `ink_contrast` luminance under the majority take the cell — that's what
keeps 1px eyes and mouths alive. The blush/blue split keeps pink cheeks
and blue ears out of the ink bucket. Output alpha is binary by majority
coverage. Same size → returns `src`. No Pillow.

```python
px = (2, 2, bytes([255,0,0,255, 0,255,0,255, 0,0,255,255, 255,255,255,255]))
png.crop(px, 1, 1, 2, 2)        # bottom-right white, rest transparent
png.dominant(px, 2, 2) is px    # True
png.encode(2, 2, b"short")      # ValueError: rgba has 5 bytes for a 2x2 image
```

## Cell backends: `blocks`, `quadrants`, `braille`

Same shape in all three:

| Function | Notes |
|---|---|
| `box(width, height, max_cols, max_rows) -> (px_w, px_h)` | Pixel box for the cell area, aspect preserved, square source pixels. |
| `fit(width, height, max_cols, max_rows) -> (cols, rows)` | Cell box actually filled. `blocks.fit(100, 100, 10, 5) == (10, 5)`. |
| `rows(pixels, px_w, px_h, *, alpha_min=110, mode="true", bg=BACKGROUND)` | Explicit pixel size → styled rows. `bg` only on quadrants/braille. |
| `render(pixels, max_cols, max_rows, *, alpha_min=110, mode="true", bg=...)` | `fit` + `rows`. |

Shared rules: a subpixel is visible at alpha ≥ `alpha_min` (default
110). Fully transparent image → `[]`. Trailing empty rows are trimmed.
Empty cells are spaces with the background reset (SGR 49), so they show
the terminal background instead of a stale sprite colour bleeding in.

| Backend | Pixels/cell | How | Notes |
|---|---|---|---|
| `blocks` | 1×2 | `▀` fg=top, bg=bottom; `▄` if only bottom | Works everywhere — it's styled text. Default. |
| `quadrants` | 2×2 | U+2580–U+259F blocks, `█` uniform | One fg + one bg per cell, so the fit searches assignments by error. No per-subpixel alpha: transparent ones composite over `bg` first. Some fonts seam these glyphs. |
| `braille` | 2×4 | Braille dots, solid glyphs for uniform/side cells | Sharpest text-only option. Dots don't tile, so transparent subpixels composite over `bg` and the fit prefers bg covering ≥ half the cell. |

Modes: `"true"` sends `38;2`/`48;2`. `"256"` quantises through
`palette.nearest`. The functions default to `"true"`; check the terminal
yourself (`blocks.supports_truecolor(env=None)`: `COLORTERM` truecolor/
24bit, or `TERM` containing `direct`) if you care which one you get.

Constants: `blocks.ALPHA_MIN = 110`, `UPPER = "▀"`, `LOWER = "▄"`,
`MODE_256 = "256"`, `MODE_TRUE = "true"`. Quadrants/braille:
`BACKGROUND = (24, 24, 30)` (pass `bg=` for a light theme),
`SEAM_BIAS = 4000` (penalty that keeps hairline seams from showing a
grid), quadrants `GLYPHS`, braille `ALL = 0xFF`.

```python
blocks.render(px, 2, 1)
# ['\x1b[38;2;255;0;0m\x1b[48;2;0;0;255m▀\x1b[38;2;0;255;0m\x1b[48;2;255;255;255m▀\x1b[0m']
blocks.render((2, 2, bytes(16)), 4, 2)   # [] — fully transparent
```

## GIFs (`gif.py`)

`Gif(width, height, frames, loop)` — frozen dataclass. `frames` is
`tuple[Frame, ...]`, `Frame = (RGBA, delay_ms)`. `.delays` gives you just
the delays. `loop` comes from the NETSCAPE extension, default 0.

`decode(data: bytes) -> Gif` — Pillow composites disposal and transparency
onto full-canvas frames for you. A first frame smaller than the canvas
gets padded at its offset. Non-GIF or no frames → `GIFError`. Missing
delay defaults to 100 ms. `load(path)` reads a file (`str` or `Path`).

```python
g = gif.load("sprite.gif")     # g.width, g.loop, len(g.frames), g.delays
gif.decode(b"not a gif")       # GIFError
```

## Palette (`palette.py`)

The xterm-256 palette as data: `PALETTE`, all 256 RGB triples in index
order (16 theme colours + 6×6×6 cube + 24 greys).

- `nearest(r, g, b) -> int` — searched over **16–255 only**. Indices
  0–15 are the terminal theme's colours; a Solarized profile would
  repaint your sprite. Memoized. `nearest(255, 0, 0) == 196`.
- `fg(i)` / `bg(i)` — `38;5`/`48;5` escapes.
- `rgb(i)` — `PALETTE[i]`.
- `as_percent(i)` — 0–100 channels, for sixel. `as_percent(196) == (100, 0, 0)`.

## Pixel protocols (`protocols.py`)

Actual pixels. Each returns one escape string. No rows, so
`canvas.Painter` can't repaint over them — if anything underneath
changes you have to redraw or delete the image yourself ("the canvas
caveat" in `protocols.py:14`). That's why blocks is the default and
these are opt-in.

| Function | Notes |
|---|---|
| `sixel(pixels, *, transparent=True, _limit=256) -> str` | DCS sixel, quantised onto the xterm palette so it matches the blocks fallback. RLE runs, 6-row bands. Transparent image → `""`. No Pillow needed. |
| `kitty(pixels, cols, rows, *, image_id=1) -> str` | PNG base64 in ≤3072-char chunks (protocol caps an escape at 4096), displayed scaled into the cell box. Needs Pillow. |
| `kitty_delete(image_id=1) -> str` | Delete by id. |
| `iterm(pixels, cols, rows, *, inline=1) -> str` | OSC 1337 around a base64 PNG, `preserveAspectRatio=0`. Needs Pillow. |
| `paint(kind, pixels, cols, rows, *, image_id=1) -> str` | `"sixel"`/`"kitty"`/`"iterm"` dispatch. Anything else → `""`. |

Who speaks what: sixel — xterm, foot, WezTerm, iTerm2, Konsole, Windows
Terminal 1.22+, VS Code with images on. Kitty — kitty, Ghostty, WezTerm,
Konsole (partly). iTerm2 — iTerm2, WezTerm, VS Code. GNOME Terminal,
Warp, Apple Terminal: none, ever. Hence `detect()`.

```python
protocols.sixel(px)[:20]              # '\x1bP0;1;0q"1;1;2;2#196;2...'
protocols.sixel((2, 2, bytes(16)))    # ''
protocols.kitty_delete(3)             # '\x1b_Ga=d,d=i,i=3,q=2\x1b\\'
protocols.paint("bogus", px, 2, 1)    # ''
```
