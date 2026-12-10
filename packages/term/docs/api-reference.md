# API reference — index

Every public symbol in `ctx-term`, with links to the page that documents
it. Conventions used on those pages:

- Signatures are exact, defaults included.
- "Rows" means `list[str]`, one styled string per terminal row, not
  padded to a fixed width unless a function says so.
- `cols`/`width`/`height` are terminal cells, not characters.
- Names starting with `_` are private. That includes most of `latex`
  (`convert`, `environments`, `tex`, `symbols`, `boxes`, `ascii`) and
  `graphics.png._require_pillow`. Private names can change any time.
- One import is enough: `import ctx.term as term`, then `term.markdown`,
  `term.canvas`, and so on. Submodules load on first touch.
  `from ctx.term import markdown` works too.

## Modules

| Module | Page | Public symbols |
|---|---|---|
| `ctx.term.terminal` | [terminal.md](terminal.md) | `Terminal`, `TerminalError` |
| `ctx.term.keys` | [terminal.md](terminal.md#class-keydecoder) | `KeyDecoder` |
| `ctx.term.clipboard` | [terminal.md](terminal.md#ctxtermclipboard) | `copy_text`, `read_image` |
| `ctx.term.canvas` | [painting.md](painting.md) | `Painter` |
| `ctx.term.cache` | [painting.md](painting.md#ctxtermcache) | `generation`, `bump_generation`, `Revisioned` |
| `ctx.term.theme` | [painting.md](painting.md#ctxtermtheme) | `Theme`, `SyntaxPalette`, `SwarmPalette`, `VX_DARK`, `VX_LIGHT`, `current`, `apply_theme`, `apply_named`, `resolve_theme`, `list_themes`, `set_theme_source`, `make_theme`, `color_enabled`, `reduced_motion` |
| `ctx.term.ansi` | [text-and-layout.md](text-and-layout.md) | `RESET`…`TAB_CELLS`, `style`, `dim`, `tag`, `strip_ansi`, `char_width`, `width`, `set_ambiguous`, `ambiguous`, `ambiguous_pinned`, `clip`, `clip_ellipsis`, `pad`, `repeat`, `fit_widths`, `wrap`, `hard_wrap`, `wrap_cached`, `hard_wrap_cached`, `mark_matches`, `osc8`, `link_at`, `markup_to_ansi` |
| `ctx.term.layout` | [text-and-layout.md](text-and-layout.md#ctxtermlayout) | `Rect`, `Item`, `flex_row`, `flex_column`, `flex`, `grid`, `grid_tracks` |
| `ctx.term.fuzzy` | [text-and-layout.md](text-and-layout.md#ctxtermfuzzy) | `fuzzy_match`, `fuzzy_filter`, `NO_MATCH` |
| `ctx.term.formatting` | [text-and-layout.md](text-and-layout.md#ctxtermformatting) | `format_tokens`, `plain_line` |
| `ctx.term.composer` | [widgets.md](widgets.md) | `PROMPT`, `CONTINUATION`, `INDENT`, `wrap_input`, `caret_visual`, `caret_window`, `clamp_scroll`, `render_rows`, `prompt_row`, `Composer`, `Scroll` |
| `ctx.term.menu` | [widgets.md](widgets.md#ctxtermmenu) | `MENU_MAX_ROWS`, `MENU_LABEL_GAP`, `MENU_MIN_DESCRIPTION`, `MIN_LABEL`, `MenuItem`, `window`, `header`, `column_widths`, `rows`, `hint`, `Menu` |
| `ctx.term.viewport` | [widgets.md](widgets.md#ctxtermviewport) | `Block`, `Fold`, `Spacing`, `Pinned`, `MakeFold`, `Viewport`, `Scroll` |
| `ctx.term.chrome` | [widgets.md](widgets.md#ctxtermchrome) | `rule`, `status_line`, `centered_pill`, `chip_row`, `input_block`, `frame` |
| `ctx.term.markdown` | [markdown.md](markdown.md) | `render`, `code_panel`, `highlight_line`, `RULE_WIDTH` |
| `ctx.term.genui` | [genui.md](genui.md) | `GenUI`, `Segment`, `render`, `extract_segments`, `system_prompt`, `fence_prompt` |
| `ctx.term.html` | [html.md](html.md) | `render`, `HTMLView`, `CSS`, `HTML`, `raw`, `b`, `i`, `u`, `s`, `mark`, `small`, `code`, `span`, `link` |
| `ctx.term.latex` | [latex.md](latex.md) | `render`, `preprocess_latex`, `render_display`, `DISPLAY_BREAK` |
| `ctx.term.graphics` | [graphics.md](graphics.md) | `Caps`, `detect`, `render`, `load`, `DEFAULT_CELL`, `RGBA`, plus submodules `png`, `blocks`, `quadrants`, `braille`, `gif`, `palette`, `protocols` |
| `ctx.term` | [README.md](README.md) | `__version__ = "0.1.0"` |

## Exceptions

| Exception | Raised by |
|---|---|
| `TerminalError` (`RuntimeError`) | `Terminal.enter()` when there's no usable TTY/console (`terminal.py:366`) |
| `ValueError` | `apply_named()` on an unregistered theme; `box.scroll.follow()`/`bottom()` (composer) and `vp.scroll.up()` etc. (viewport) with no dimensions and no prior render; `layout.flex()` on a bad `direction`; `HTML(**sections)` on an unknown section; `png.encode()` on a wrong-length buffer; `png.scale()` on a zero/negative target |
| `PNGError` (`ValueError`) | `png.decode()` on bytes Pillow can't open |
| `GIFError` (`ValueError`) | `gif.decode()` on non-GIF or frameless data |
| `ImportError` | graphics codec/resize calls without Pillow. The message names the `graphics` extra. |

## Environment variables

All of them. The `VX_`/`VTX_` spellings are what the code reads.

| Variable | Read by | Effect |
|---|---|---|
| `VX_THEME` | `theme.resolve_theme` | Pin: `light`/`vx-light`/`*-light` → light built-in; any other non-empty value → dark. Unset → `COLORFGBG`, then dark. |
| `COLORFGBG` | `theme.resolve_theme` | Last `;`-field ≥ 7 → light. Unparseable → dark. |
| `NO_COLOR` | `theme.color_enabled`, latex styling | Presence (any value) → `apply_theme` strips every style slot to `""`. |
| `TERM=dumb` | `theme.color_enabled`, latex | Same: no colour escapes, ASCII math. |
| `VX_REDUCED_MOTION` | `theme.reduced_motion` | Non-empty and not `0`/`false`/`off`/`no` → reduced motion. |
| `VX_AMBIGUOUS_WIDTH` | `ansi.ambiguous` | `wide`/`double`/`2` → ambiguous glyphs are 2 cells; `narrow`/`single`/`1` → 1 cell. Beats the locale check, loses to `set_ambiguous`. |
| `LC_ALL`, `LC_CTYPE`, `LANG` | `ansi.ambiguous` | First set value with language `ja`/`zh`/`ko` → ambiguous-wide. |
| `LINES`, `COLUMNS` | `Terminal.size` fallback | Last resort before the 24×80 default. |
| `VX_LATEX_UNICODE` | `latex` | Off only for `0`/`false`/`no`/`ascii`; anything else → Unicode math. |
| `NO_UNICODE`, `ASCII_ONLY` | `latex` | Presence → ASCII math. Checked below `VX_LATEX_UNICODE`. |
| `VX_LATEX_STYLE` | `latex.convert` | Set (not `0`/`false`/`no`/`off`) → dim fraction/radical styling in the linear converter. Unset → TTY only, never with `NO_COLOR`/`TERM=dumb`. |
| `VTX_GFX` | `graphics.detect` | `blocks`/`quadrants`/`braille`/`sixel`/`kitty`/`iterm` forces that backend (`source="forced"`). `auto` or unset → probe, then env hints. |
| `TERM`, `TERM_PROGRAM`, `KITTY_WINDOW_ID`, `TMUX`, `COLORTERM` | `graphics.detect`, `blocks.has_truecolor` | Capability hints. See [graphics.md](graphics.md) (`Caps`/`detect`). |
| `WAYLAND_DISPLAY`, `XDG_SESSION_TYPE`, `TERMUX_VERSION` | `clipboard` | Pick `wl-copy`/`wl-paste` or `termux-clipboard-set`. |
