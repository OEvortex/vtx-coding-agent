# HTML renderer

Source: `html.py` in `packages/term/src/ctx/term/`. Stdlib `html.parser`
only. No scripts run, nothing is fetched, and there's no browser box
model — lengths are cells, flex/grid lay out text rows by re-rendering each
item at its allocated width.

```python
from ctx.term import ansi, html

html.render('<p>Hello <b>world</b></p>', 40)   # styled rows
html.HTMLView(40, css="p { color: #ff922b }").render(fragment)
```

`cols` is clamped to at least 20 (`HTMLView.__init__`, `html.py:1187`), so
`render(..., 5)` renders at 20.

| Symbol | Signature |
|---|---|
| `render` | `render(html: str, cols: int, css: str = "") -> list[str]` |
| `HTMLView` | `HTMLView(cols: int, css: str = "")`, `.render(html: str) -> list[str]` |
| `CSS` | builder class, below |
| `HTML` | builder class, below |
| `raw` | `raw(fragment: object) -> str` — trusted markup, not escaped again |
| inline helpers | `b`, `i`, `u`, `s`, `mark`, `small`, `code`, `span`, `link` |

`render()` is one call per fragment. `HTMLView` keeps `cols`/`css`;
`render()` on it re-parses `<style>` tags plus the constructor stylesheet
every call and resets computed styles.

## HTML supported

Blocks: `h1`–`h6`, `p`, `div`, `section`, `article`, `header`, `footer`,
`main`, `ul`/`ol`/`li` (nested), `blockquote` (dim, `│ ` rail), `pre`,
`table`, `hr`, `br`, `img`. Inline: `span`, `a` (OSC 8 if `href`), `b`/
`strong`, `i`/`em`/`cite`, `u`, `s`/`del`/`strike`, `code`/`kbd`/`samp`,
`mark`, `small`, `sub`, `sup`, `abbr`, `q`.

- Unknown tags render their children as blocks.
- `head`, `script`, `template`, `noscript` are skipped. `style` content
  becomes CSS, never text. Void: `br`, `hr`, `img`, `input`, `meta`, `link`.
- Entities decode. `hidden` attribute forces `display:none` (appended to
  any inline style). Whitespace collapses outside `pre`.
- H1 is underlined; H1/H2 get a rule under them. Nothing else does.
- `pre` is a code panel: label from the **last** class token
  (`language-python` → `python`, max 16 chars; no class → `code`), rules
  capped at 60 cells, tabs expanded, code in `#d6deeb`.
- `img` is text: `[image: <alt>]` in dim style, inline or block. Real
  pixels are [graphics.md](graphics.md).
- Tables work like markdown's: bold header, rule, columns shrink
  widest-first (floor 3) and cell text wraps. Alignment from the `align`
  attribute or CSS `text-align`. **`colspan`/`rowspan` are ignored** —
  every cell is one column. (The module docstring says colspan works. It
  doesn't; `_table` at `html.py:1860` never reads the attributes.)

Built-in inline looks, before any author CSS: `b`/`strong` bold,
`i`/`em`/`cite` italic, `u` underline, `s`/`del`/`strike` strike, `small`
dim, `mark` black on yellow, `code`/`kbd`/`samp` `#ff9e9e` on `#262a33`,
`a` in `link_style` + underline. Base foreground is the theme's
`hint_style`.

Cascade, later wins: stylesheet, inline `style`, stylesheet `!important`,
inline `!important`.

## CSS subset

Selectors: tag, `.class`, `#id`, `*`, compounds (`p.a`), descendant,
child (`>`), comma lists. Specificity is faked with numbers (id 100,
class/pseudo 10, tag 1; `:where` adds 0, `:not`/`:is`/`:has` add their
best argument). Attribute selectors and `+`/`~` don't parse — the tokens
just vanish and the compound matches more than it should, so don't use
them.

Pseudo-classes: `:first-child`, `:last-child`, `:only-child`,
`:nth-child`, `:nth-last-child`, `:first-of-type`, `:last-of-type`,
`:only-of-type`, `:nth-of-type`, `:nth-last-of-type` (full `An+B`),
`:root`, `:empty`, `:link`/`:visited`/`:any-link` (all three mean
`a[href]` — a static render can't tell visited from not),
`:enabled`, `:disabled`, `:checked`, `:required`, `:optional`,
`:read-only`/`:readonly`, `:read-write`, `:not()`, `:is()`, `:where()`,
`:has()` (child or descendant form). `:hover` and friends never match.
At-rules are parsed and ignored. `::before`/`::after` insert their
`content` string — quoted strings only; `attr()`/`counter()`/`none`
give you nothing. `content` on a plain element does nothing, like CSS.

Properties: `color`, `foreground`, `background-color`, `background`,
`font-weight` (bold/bolder/600–900 on, the rest off), `font-style`
(italic = on), `text-decoration` (underline/line-through/overline; `none`
clears all three), `font-size` (only `small`/`smaller`/`75%`/`80%` do
anything: dim), `text-align`, `text-transform` (uppercase/lowercase/
capitalize — capitalize is `str.title()`), `display` (`none` prunes the
subtree; `block`; `inline` makes a block tag render its children inline;
`inline-block` → block; `flex`/`grid` and their inline forms),
`visibility` (`hidden`/`collapse` prune), `margin`/`padding` (shorthand,
sides, and `-block`/`-inline` longhands), `border` shorthand,
`border-color` and friends, `hidden`, and the flex/grid set below.
Anything else is ignored, quietly.

Colours: 12 names (`red green blue yellow orange purple cyan magenta
grey gray white black`), `#rrggbb`, or an SGR escape passed through as-is.
Anything else is no colour. `var(--x, fallback)` resolves recursively up
to depth 5, including `--x` declared in an inline style.

Lengths: `px`/`ch`/unitless = cells. `em`/`rem` = 2 cells wide, 1 row
tall. `%` = percent of `cols`, even vertically. Negatives clamp to 0.

Margins between blocks collapse to
`max(prev bottom, next top, 1 if the last row isn't blank)`, capped at 3
blank rows. A uniform `border` gets `│` rails on both sides and eats one
cell of padding inside each. `border-top` and friends are parsed into
fields and then... nothing. They have no visual effect right now
(`border-top` alone renders as plain text).

Flex/grid: `display:flex`/`inline-flex` with `flex-direction` (reversals
included; `wrap-reverse` is accepted and treated as `wrap`),
`justify-content`, `align-items`/`align-self`, `gap`/`row-gap`/
`column-gap`, `order`, `flex-grow`/`flex-shrink`/`flex-basis`, the `flex`
shorthand, `width`/`min-width`/`max-width`. `display:grid`/`inline-grid`
with `grid-template-columns` (same track syntax as
`layout.grid_tracks`), `grid-template-rows` (only a fixed length does
anything — it raises that row; `fr`/`%`/`auto` rows size to content), and
`grid-column`/`grid-row` placement. Items are element and text children.
Each is measured (flex-basis, else width, else natural inline width),
given cells by `ctx.term.layout`, and re-rendered at that width — so
wrapping inside items is real. Text styles inherit into items; container
layout/box props don't. No absolute positioning, no floats, no columns.

One parser wrinkle: `text-align: justify` is accepted, but block
alignment treats anything that isn't left/right as centre, and table
cells only honour left/right/centre. So justify ≈ centre in blocks,
left in tables.

## Builder: `CSS`, `HTML`, `raw`

```python
doc = (
    html.HTML(width=40)
    .h1("Title")
    .p("Hello", bold="world")                       # appended after a space
    .ul(["one", {"text": "parent", "children": ["nested"]}])
    .table(["Name", "N"], [["a", "1"]], align={1: "right"})
)
doc.render()       # == html.render(doc.to_html(), 40, css=...)
doc.text()         # rows joined by "\n"
[ansi.strip_ansi(r) for r in html.HTML(width=40).h1("T").p("Hello", bold="world").render()]
# ['T', '────────────────────────────────────────', '', 'Hello world']
```

`raw(fragment)` marks a string as already-markup (`_Raw`). The inline
helpers return `_Raw` too, with their text escaped:
`b(x)`, `i(x)`, `u(x)`, `s(x)`, `mark(x)`, `small(x)`, `code(x)`,
`span(x, style="", cls=None)`, `link(label, url, cls=None)`.

`CSS(**variables)` — each keyword is a custom property (`accent="#f00"` →
`--accent`). `.var(name, value)` adds one (`--` prefix added if missing).
`.add(selector, **props)` merges a rule; property names go
`font_weight` → `font-weight`, trailing `_` stripped. `.to_css()` prints
a `:root` block plus rules. `.attach(doc)` calls `doc.css(self)`.

`HTML(width=80, css=None, **sections)` — sections apply in the order
given. Known names: `h1 h2 h3 p ul ol table code quote`. Anything else is
a `ValueError`. Every builder returns `self`.

| Method | Notes |
|---|---|
| `css(CSS \| str)` | Replace stylesheet. |
| `add(frag)` / `raw(frag)` | Append verbatim HTML. |
| `to_html()`, `render()`, `text()` | Serialize; render at `width`; rows joined. |
| `heading(text, level=1, cls=None)`, `h1`…`h6(text, cls=None)` | `level` is interpolated as-is. |
| `p(text="", *, bold=None, italic=None, code=None, link=None, cls=None, style=None, markup=None)` | Each non-`None` part (`link` is a `(label, url)` tuple) appends after a space. `markup` goes in as-is. |
| `paragraphs(items)` | Strings or `p(**dict)` dicts; a single value wraps into one. |
| `ul(items, cls=None)` / `ol(...)` | Items: strings, dicts (`text`, `children`/`items`, `cls`), or nested lists (first elem = text, rest = sublist). Non-list wraps as one item. |
| `table(headers, rows, cls=None, align=None)` | `align` keyed by index or header name, default left, emitted as the legacy `align` attribute. |
| `code(text, lang=None)` | `<pre>`, `lang` → `class="language-…"`. |
| `quote(text, cls=None)` | `<blockquote>`. |
| `hr()`, `br()` | Void tags. |
| `img(alt, width=None)` | `<img>` — shows as `[image: alt]` text. |
| `link(label, url, cls=None)` | A paragraph holding one link. |

Escaping: text content `quote=False`, attribute values `quote=True`.
Attributes that are `None`/`False` are left out. `cls`/`class_` → `class`;
other names lose a trailing `_` and get `_` → `-` (`data_id` →
`data-id`).
