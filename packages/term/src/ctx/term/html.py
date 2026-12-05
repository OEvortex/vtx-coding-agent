"""HTML plus a small Textual-like CSS subset, rendered to terminal rows.

The API stays the same as the markdown renderer::

    render(html, cols, css="") -> list[str]

Parsing uses only stdlib ``html.parser``; styling uses vx's ANSI/theme helpers.
No browser, no external dependency, no script execution.

HTML: h1-h6, p/div/section/article/header/footer/main, ul/ol/li (nested),
blockquote, pre, table/tr/th/td, hr, br, img, plus the inline tags span, a
(OSC 8 link), b/strong, i/em/cite, u, s/del/strike, code/kbd/samp, mark,
small, sub/sup, abbr, q. HTML entities are decoded.

CSS: ``<style>`` blocks or the ``css=`` argument, with tag / ``.class`` /
``#id`` / compound / descendant / child (``>``) selectors, comma lists,
specificity, ``!important``, ``var(--name, fallback)`` custom properties, and
these properties: color, background-color, font-weight, font-style,
text-decoration (incl. overline), font-size, text-align, text-transform,
display (none prunes the subtree), visibility, margin/padding (logical and
physical longhands plus shorthands, px/em/%), border (uniform ``─`` rules and
``│`` cell edges), and ``hidden``. Lengths are rough cells: ``em``/``rem`` are
about one row vertically or two columns horizontally, ``px``/``ch`` are cells,
and ``%`` is relative to ``cols``.

Layout: ``display:flex``/``inline-flex`` lays element (and text) children out
as flex items — ``flex-direction`` (incl. reversals), ``flex-wrap``,
``justify-content``, ``align-items``/``align-self``, ``gap``/``row-gap``/
``column-gap``, ``order``, ``flex-grow``/``flex-shrink``/``flex-basis``/``flex``
and ``width``/``min-width``/``max-width`` sizing — by re-rendering each item at
its allocated cell width, so wrapping is real. ``display:grid``/``inline-grid``
places items on ``grid-template-columns`` tracks (lengths, %, ``fr``, ``auto``,
``repeat()``, ``minmax()``), honouring ``grid-column``/``grid-row`` placement
and spans; rows size to their tallest item (a fixed ``grid-template-rows``
length raises its row). Pseudo-classes: ``:first-child``/``:last-child``/
``:only-child``, the ``:nth-*(-child|of-type)`` family, ``:first-of-type`` /
``:last-of-type`` / ``:only-of-type``, ``:root``, ``:empty``, ``:link`` /
``:visited`` / ``:any-link``, ``:enabled``/``:disabled``/``:checked``/
``:required``/``:optional``, ``:not()``, ``:is()``, ``:where()`` and
``:has()`` (child ``>`` or descendant). Dynamic pseudos (``:hover`` …
never match a static render) and at-rules are parsed and ignored.
``::before``/``::after`` insert their ``content`` string around the element's
own inline/block text.

Table cells wrap and support ``colspan``; ``rowspan`` is ignored. Unknown
declarations are ignored. This styles terminal text; flex/grid here lay out
text rows in cells, not browser boxes — there is no positioning, floats, or
multi-column.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field, replace
from html import escape as _escape
from html.parser import HTMLParser

from ctx.term import ansi, layout, theme

_VOID_TAGS = {"br", "hr", "img", "input", "meta", "link"}
_SKIP_TAGS = {"head", "style", "script", "template", "noscript"}
_INLINE_TAGS = {
    "span",
    "a",
    "b",
    "strong",
    "i",
    "em",
    "cite",
    "u",
    "s",
    "del",
    "strike",
    "code",
    "kbd",
    "samp",
    "mark",
    "small",
    "sub",
    "sup",
    "abbr",
    "q",
}
_HEADINGS = {"h1", "h2", "h3", "h4", "h5", "h6"}
_NAMED_COLORS = {
    "red": "#ff6b6b",
    "green": "#51cf66",
    "blue": "#5c9cff",
    "yellow": "#fcc419",
    "orange": "#ff922b",
    "purple": "#b197fc",
    "cyan": "#66d9e8",
    "magenta": "#e879f9",
    "grey": "#909aa4",
    "gray": "#909aa4",
    "white": "#f5f5f5",
    "black": "#1a1a1a",
}

_COMMENT_RE = re.compile(r"/\*.*?\*/", re.DOTALL)
_RULE_RE = re.compile(r"([^{}]+)\{([^{}]*)\}")
_VAR_RE = re.compile(r"var\(\s*(--[\w-]+)\s*(?:,\s*([^)]*))?\)")
_LEN_RE = re.compile(r"^(-?[\d.]+)(px|em|rem|%|ch)?$")
_BOX_PROPS = {
    "margin",
    "margin-top",
    "margin-right",
    "margin-bottom",
    "margin-left",
    "margin-block",
    "margin-block-start",
    "margin-block-end",
    "margin-inline",
    "margin-inline-start",
    "margin-inline-end",
    "padding",
    "padding-top",
    "padding-right",
    "padding-bottom",
    "padding-left",
    "padding-block",
    "padding-block-start",
    "padding-block-end",
    "padding-inline",
    "padding-inline-start",
    "padding-inline-end",
}
_BOX_SHORT = {
    "": ("top", "right", "bottom", "left"),
    "-top": ("top",),
    "-right": ("right",),
    "-bottom": ("bottom",),
    "-left": ("left",),
    "-block": ("top", "bottom"),
    "-block-start": ("top",),
    "-block-end": ("bottom",),
    "-inline": ("left", "right"),
    "-inline-start": ("left",),
    "-inline-end": ("right",),
}
_BOX_SIDE_FIELD = {"top": "t", "right": "r", "bottom": "b", "left": "l"}


def _paint(value: str, *, bg: bool = False) -> str:
    """Turn a color spec (named, #rrggbb or an existing SGR) into an escape."""
    if not value:
        return ""
    if value.startswith("\x1b"):
        return value
    value = _NAMED_COLORS.get(value.strip().lower(), value)
    if not value.startswith("#") or len(value) != 7:
        return ""
    try:
        r, g, b = (int(value[i : i + 2], 16) for i in (1, 3, 5))
    except ValueError:
        return ""
    return f"\x1b[{48 if bg else 38};2;{r};{g};{b}m"


def _align_cell(text: str, width: int, align: str) -> str:
    pad = max(0, width - ansi.width(text))
    if align == "right":
        return " " * pad + text
    if align == "center":
        left = pad // 2
        return " " * left + text + " " * (pad - left)
    return text + " " * pad


def _cell_align(node: _Node, default: str = "left") -> str:
    """The legacy ``align`` attribute or an inline ``text-align`` declaration."""
    align = node.attrs.get("align", "").lower()
    for decl in node.attrs.get("style", "").split(";"):
        if ":" in decl:
            prop, value = (part.strip().lower() for part in decl.split(":", 1))
            if prop == "text-align":
                align = value
    return align if align in ("left", "right", "center") else default


@dataclass(frozen=True)
class _Style:
    fg: str = ""
    bg: str = ""
    bold: bool = False
    italic: bool = False
    underline: bool = False
    strike: bool = False
    overline: bool = False
    dim: bool = False
    align: str = "left"
    transform: str = ""
    # Box model approximation, in terminal cells.
    mt: int = 0
    mr: int = 0
    mb: int = 0
    ml: int = 0
    pt: int = 0
    pr: int = 0
    pb: int = 0
    pl: int = 0
    border: int = 0  # uniform border width in cells; 0 = no border
    bt: int = 0
    br: int = 0
    bb: int = 0
    bl: int = 0
    border_color: str = ""
    # display/visibility: "" (inherit), "none"/"hidden" prune, "block"/"inline".
    display: str = ""
    visibility: str = ""
    # Flex/grid layout (terminal-cell approximation; see HTMLView._layout_rows).
    flex_direction: str = ""
    flex_wrap: str = ""
    justify_content: str = ""
    align_items: str = ""
    align_self: str = ""
    order: int = 0
    flex_grow: float = 0.0
    flex_shrink: float = 1.0
    flex_basis: int | None = None
    width: int | None = None
    min_width: int | None = None
    max_width: int | None = None
    col_gap: int = 0
    row_gap: int = 0
    grid_cols: str = ""
    grid_rows: str = ""
    grid_col_start: int | None = None
    grid_col_end: int | None = None
    grid_col_span: int = 1
    grid_row_start: int | None = None
    grid_row_end: int | None = None
    grid_row_span: int = 1
    # ::before/::after content (only set from pseudo-element rules).
    before: str = ""
    after: str = ""

    @property
    def hidden(self) -> bool:
        return self.display == "none" or self.visibility in ("hidden", "collapse")

    def with_(self, **changes: object) -> _Style:
        return replace(self, **changes)

    def open(self) -> str:
        codes = []
        if self.bold:
            codes.append("1")
        if self.dim:
            codes.append("2")
        if self.italic:
            codes.append("3")
        if self.underline:
            codes.append("4")
        if self.strike:
            codes.append("9")
        if self.overline:
            codes.append("53")
        attrs = f"\x1b[{';'.join(codes)}m" if codes else ""
        return _paint(self.fg) + _paint(self.bg, bg=True) + attrs

    def wrap(self, text: str) -> str:
        prefix = self.open()
        return f"{prefix}{text}{ansi.RESET}" if prefix else text


@dataclass(frozen=True)
class _Overrides:
    """A CSS delta: ``None`` means 'leave the inherited value alone'."""

    fg: str | None = None
    bg: str | None = None
    bold: bool | None = None
    italic: bool | None = None
    underline: bool | None = None
    strike: bool | None = None
    overline: bool | None = None
    dim: bool | None = None
    align: str | None = None
    transform: str | None = None
    mt: int | None = None
    mr: int | None = None
    mb: int | None = None
    ml: int | None = None
    pt: int | None = None
    pr: int | None = None
    pb: int | None = None
    pl: int | None = None
    border: int | None = None
    bt: int | None = None
    br: int | None = None
    bb: int | None = None
    bl: int | None = None
    border_color: str | None = None
    display: str | None = None
    visibility: str | None = None
    flex_direction: str | None = None
    flex_wrap: str | None = None
    justify_content: str | None = None
    align_items: str | None = None
    align_self: str | None = None
    order: int | None = None
    flex_grow: float | None = None
    flex_shrink: float | None = None
    flex_basis: int | None = None
    width: int | None = None
    min_width: int | None = None
    max_width: int | None = None
    col_gap: int | None = None
    row_gap: int | None = None
    grid_cols: str | None = None
    grid_rows: str | None = None
    grid_col_start: int | None = None
    grid_col_end: int | None = None
    grid_col_span: int | None = None
    grid_row_start: int | None = None
    grid_row_end: int | None = None
    grid_row_span: int | None = None
    before: str | None = None
    after: str | None = None

    def merge(self, other: _Overrides) -> _Overrides:
        changes = {key: value for key, value in vars(other).items() if value is not None}
        return replace(self, **changes)

    def any(self) -> bool:
        return any(value is not None for value in vars(self).values())


def _apply(style: _Style, overrides: _Overrides | None) -> _Style:
    if overrides is None:
        return style
    changes = {key: value for key, value in vars(overrides).items() if value is not None}
    return replace(style, **changes)


def _resolve(value: str, variables: dict[str, str], depth: int = 0) -> str:
    def substitute(match: re.Match[str]) -> str:
        name = match.group(1)
        return variables.get(name, match.group(2) or "")

    resolved = _VAR_RE.sub(substitute, value)
    if depth < 5 and "var(" in resolved:
        return _resolve(resolved, variables, depth + 1)
    return resolved


def _length_px(value: str, cols: int, *, vertical: bool = False) -> int | None:
    """Parse a CSS length into terminal cells; ``None`` means 'not a length'."""
    match = _LEN_RE.match(value.strip().lower())
    if not match:
        return None
    try:
        amount = float(match.group(1))
    except ValueError:
        return None
    unit = match.group(2) or "px"
    if unit == "em" or unit == "rem":
        cells = amount * (1 if vertical else 2)
    elif unit == "%":
        cells = amount * cols / 100
    elif unit == "ch":
        cells = amount
    else:
        cells = amount
    return max(0, round(cells))


def _box_sides(prop: str) -> tuple[str, ...] | None:
    """Map a margin/padding property to its physical sides, or ``None``."""
    base = "margin" if prop.startswith("margin") else "padding"
    if not prop.startswith(base):
        return None
    suffix = prop[len(base) :]
    if suffix not in _BOX_SHORT:
        return None
    return _BOX_SHORT[suffix]


def _expand_box(prop: str, value: str, variables: dict[str, str]) -> list[tuple[str, str]]:
    """Expand a margin/padding shorthand into (side, value) pairs."""
    sides = _box_sides(prop)
    if sides is None:
        return []
    resolved = _resolve(value, variables)
    parts = resolved.split()
    count = len(sides)
    if count == 4:
        if len(parts) == 1:
            parts = parts * 4
        elif len(parts) == 2:
            parts = [parts[0], parts[1], parts[0], parts[1]]
        elif len(parts) == 3:
            parts = [parts[0], parts[1], parts[2], parts[1]]
    elif count == 2 and len(parts) == 1:
        parts = parts * 2
    if len(parts) != count:
        return []
    return list(zip(sides, parts, strict=True))


def _set_box_property(
    overrides: _Overrides, prop: str, value: str, variables: dict[str, str], cols: int
) -> _Overrides:
    """Apply one margin/padding longhand or shorthand to ``overrides``."""
    is_margin = prop.startswith("margin")
    base = "margin" if is_margin else "padding"
    suffix = prop[len(base) :]
    if suffix in ("", "-block", "-inline") or suffix.startswith(("-block-", "-inline-")):
        for side, part in _expand_box(prop, value, variables):
            overrides = _set_box_property(overrides, f"{base}-{side}", part, variables, cols)
        return overrides
    side = suffix[1:] if suffix.startswith("-") else ""
    field = _BOX_SIDE_FIELD.get(side)
    if field is None:
        return overrides
    cells = _length_px(value, cols, vertical=side in ("top", "bottom"))
    if cells is None:
        return overrides
    attr = ("m" if is_margin else "p") + field
    return replace(overrides, **{attr: cells})


def _content_string(value: str) -> str:
    """A CSS ``content`` value as literal text: quoted string, ``none``/``""``."""
    text = value.strip()
    if text.lower() in ("none", "normal", ""):
        return ""
    if len(text) >= 2 and text[0] == text[-1] and text[0] in ("'", '"'):
        body = text[1:-1]
        return body.replace("\\'", "'").replace('\\"', '"').replace("\\\\", "\\")
    return ""  # attr()/counter() and friends have no static terminal form


def _grid_line_part(part: str) -> tuple[str, int] | None:
    part = part.strip().lower()
    if part.startswith("span"):
        rest = part[4:].strip()
        try:
            return "span", max(1, int(float(rest)))
        except ValueError:
            return None
    try:
        line = int(float(part))
    except ValueError:
        return None
    return ("line", line) if line > 0 else None


def _grid_line_value(value: str) -> tuple[int | None, int | None, int]:
    """``grid-column`` shorthand → (start line, end line, span), 1-based."""
    raw_pieces = value.split("/")
    parsed = [_grid_line_part(p) for p in raw_pieces[:2]]
    if len(parsed) == 1:
        kind, number = parsed[0] if parsed[0] else ("span", 1)
        return (number, None, 1) if kind == "line" else (None, None, number)
    first, second = parsed
    start: int | None = None
    end: int | None = None
    span = 1
    if first and first[0] == "line":
        start = first[1]
    elif first and first[0] == "span":
        span = first[1]
    if second and second[0] == "line":
        end = second[1]
        if start is not None:
            span = max(1, end - start)
    elif second and second[0] == "span":
        span = second[1]
    return start, end, span


def _float_or_none(value: str) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


_JUSTIFY_CANON = {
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
_ALIGN_CANON = {
    "stretch": "stretch",
    "flex-start": "flex-start",
    "start": "flex-start",
    "baseline": "flex-start",
    "flex-end": "flex-end",
    "end": "flex-end",
    "center": "center",
}


def _set_property(
    overrides: _Overrides, prop: str, value: str, variables: dict[str, str], cols: int = 80
) -> _Overrides:
    if prop in ("color", "foreground"):
        return replace(overrides, fg=value)
    if prop in ("background-color", "background"):
        return replace(overrides, bg=value)
    if prop == "font-weight":
        if value in ("normal", "lighter", "100", "200", "300", "400", "500"):
            return replace(overrides, bold=False)
        return replace(overrides, bold=value in ("bold", "bolder", "600", "700", "800", "900"))
    if prop == "font-style":
        return replace(overrides, italic=value == "italic")
    if prop == "text-decoration":
        if value == "none":
            return replace(overrides, underline=False, strike=False, overline=False)
        return replace(
            overrides,
            underline=True if "underline" in value else overrides.underline,
            strike=True if "line-through" in value else overrides.strike,
            overline=True if "overline" in value else overrides.overline,
        )
    if prop == "font-size":
        return replace(overrides, dim=value in ("small", "smaller", "75%", "80%"))
    if prop == "text-align" and value in ("left", "right", "center", "justify"):
        return replace(overrides, align=value)
    if prop == "text-transform" and value in ("uppercase", "lowercase", "capitalize", "none"):
        return replace(overrides, transform=value)
    if prop == "display":
        display_map = {
            "none": "none",
            "block": "block",
            "inline": "inline",
            "inline-block": "block",
            "flex": "flex",
            "inline-flex": "flex",
            "grid": "grid",
            "inline-grid": "grid",
        }
        return replace(overrides, display=display_map.get(value, ""))
    if prop == "content":
        return replace(overrides, before=_content_string(value))
    if prop == "flex-direction" and value in ("row", "row-reverse", "column", "column-reverse"):
        return replace(overrides, flex_direction=value)
    if prop == "flex-wrap" and value in ("nowrap", "wrap", "wrap-reverse"):
        return replace(overrides, flex_wrap="nowrap" if value == "nowrap" else "wrap")
    if prop == "justify-content" and value in _JUSTIFY_CANON:
        return replace(overrides, justify_content=_JUSTIFY_CANON[value])
    if prop == "align-items" and value in _ALIGN_CANON:
        return replace(overrides, align_items=_ALIGN_CANON[value])
    if prop == "align-self" and value in _ALIGN_CANON:
        return replace(overrides, align_self=_ALIGN_CANON[value])
    if prop == "order":
        number = _float_or_none(value)
        return replace(overrides, order=int(number)) if number is not None else overrides
    if prop == "flex-grow":
        number = _float_or_none(value)
        return replace(overrides, flex_grow=number) if number is not None else overrides
    if prop == "flex-shrink":
        number = _float_or_none(value)
        return replace(overrides, flex_shrink=number) if number is not None else overrides
    if prop == "flex-basis":
        basis = None if value in ("auto", "content") else _length_px(value, cols)
        return replace(overrides, flex_basis=basis)
    if prop == "flex":
        if value == "none":
            return replace(overrides, flex_grow=0.0, flex_shrink=0.0, flex_basis=None)
        if value == "auto":
            return replace(overrides, flex_grow=1.0, flex_shrink=1.0, flex_basis=None)
        if value == "initial":
            return replace(overrides, flex_grow=0.0, flex_shrink=1.0, flex_basis=None)
        grow: float | None = None
        shrink: float | None = None
        basis_v: int | None = None
        for token in value.split():
            number = _float_or_none(token)
            length = _length_px(token, cols)
            if number is not None and length is None:
                if grow is None:
                    grow = number
                elif shrink is None:
                    shrink = number
            elif length is not None:
                basis_v = length
            elif token in ("auto", "content"):
                basis_v = None
        return replace(
            overrides,
            flex_grow=0.0 if grow is None else grow,
            flex_shrink=1.0 if shrink is None else shrink,
            flex_basis=basis_v,
        )
    if prop in ("width", "min-width", "max-width"):
        size = None if value in ("auto", "none", "content") else _length_px(value, cols)
        field = {"width": "width", "min-width": "min_width", "max-width": "max_width"}[prop]
        return replace(overrides, **{field: size})
    if prop == "gap":
        parts = [_length_px(part, cols) for part in value.split()]
        parts = [part for part in parts if part is not None]
        if not parts:
            return overrides
        if len(parts) == 1:
            return replace(overrides, row_gap=parts[0], col_gap=parts[0])
        return replace(overrides, row_gap=parts[0], col_gap=parts[1])
    if prop == "row-gap":
        cells = _length_px(value, cols)
        return replace(overrides, row_gap=cells) if cells is not None else overrides
    if prop == "column-gap":
        cells = _length_px(value, cols)
        return replace(overrides, col_gap=cells) if cells is not None else overrides
    if prop == "grid-template-columns":
        return replace(overrides, grid_cols=value)
    if prop == "grid-template-rows":
        return replace(overrides, grid_rows=value)
    if prop in ("grid-column", "grid-row"):
        start, end, span = _grid_line_value(value)
        prefix = "grid_col" if prop == "grid-column" else "grid_row"
        return replace(
            overrides, **{f"{prefix}_start": start, f"{prefix}_end": end, f"{prefix}_span": span}
        )
    if prop in ("grid-column-start", "grid-column-end", "grid-row-start", "grid-row-end"):
        axis = "col" if "column" in prop else "row"
        is_start = prop.endswith("start")
        part = _grid_line_part(value)
        if part is None:
            return overrides
        kind, number = part
        field = f"grid_{axis}_{'start' if is_start else 'end' if kind == 'line' else 'span'}"
        return replace(overrides, **{field: number})
    if prop == "visibility":
        return replace(
            overrides, visibility=value if value in ("hidden", "collapse", "visible") else ""
        )
    if prop == "hidden":
        return replace(overrides, display="none")
    if prop in (
        "border-color",
        "border-top-color",
        "border-right-color",
        "border-bottom-color",
        "border-left-color",
    ):
        return replace(overrides, border_color=value)
    if prop.startswith("border"):
        if prop == "border":
            parts = value.split()
            width = next(
                (cells for p in parts if (cells := _length_px(p, cols)) is not None), None
            )
            color = next((p for p in parts if not _length_px(p, cols)), "")
            return replace(
                overrides,
                border=width if width is not None else 1,
                border_color=color or overrides.border_color,
            )
        for suffix, attr in (("-top", "bt"), ("-right", "br"), ("-bottom", "bb"), ("-left", "bl")):
            if prop == f"border{suffix}":
                width = _length_px(value, cols)
                return replace(overrides, **{attr: width if width is not None else 1})
        return overrides
    if prop in _BOX_PROPS:
        return _set_box_property(overrides, prop, value, variables, cols)
    return overrides


def _parse_declarations(text: str) -> dict[str, tuple[str, bool]]:
    result: dict[str, tuple[str, bool]] = {}
    for decl in text.split(";"):
        if ":" not in decl:
            continue
        raw_prop, raw_value = decl.split(":", 1)
        prop = raw_prop.strip().lower()
        raw_value = raw_value.strip()
        # Content strings are literal text: keep their case, unlike keywords.
        value = raw_value if prop == "content" else raw_value.lower()
        important = value.lower().endswith("!important")
        if important:
            value = value[: -len("!important")].strip()
        result[prop] = (value, important)
    return result


def _overrides_from(
    declarations: dict[str, tuple[str, bool]], variables: dict[str, str], cols: int = 80
) -> tuple[_Overrides, _Overrides]:
    normal = _Overrides()
    important = _Overrides()
    for prop, (value, is_important) in declarations.items():
        if prop.startswith("--"):
            continue
        target = important if is_important else normal
        updated = _set_property(target, prop, _resolve(value, variables), variables, cols)
        if is_important:
            important = updated
        else:
            normal = updated
    return normal, important


def _element_siblings(node: _Node) -> list[_Node]:
    """Element siblings of ``node`` (itself included), in document order."""
    if node.parent is None:
        return [node]
    siblings = [child for child in node.parent.children if child.tag is not None]
    return siblings if node in siblings else [node]


def _sibling_index(node: _Node, *, same_type: bool = False) -> tuple[int, int]:
    """1-based ``(index, count)`` among element (or same-tag) siblings."""
    siblings = _element_siblings(node)
    name = getattr(node, "tag", None)
    group = [s for s in siblings if not same_type or s.tag == name]
    try:
        return group.index(node) + 1, len(group)
    except ValueError:
        return 1, len(group)


def _nth_matches(index: int, expr: str) -> bool:
    """CSS ``An+B`` micro-syntax (``odd``/``even``/integer/``2n+1``/``-n+3``)."""
    text = re.sub(r"\s+", "", expr.strip().lower())
    if text == "odd":
        a, b = 2, 1
    elif text == "even":
        a, b = 2, 0
    elif re.fullmatch(r"[+-]?\d+", text):
        return index == int(text)
    else:
        match = re.fullmatch(r"([+-]?\d*)n(?:([+-]\d+))?", text)
        if match is None:
            return False
        coeff = match.group(1)
        a = 1 if coeff in ("", "+") else -1 if coeff == "-" else int(coeff)
        b = int(match.group(2)) if match.group(2) else 0
    if a == 0:
        return index == b
    diff = index - b
    return diff % a == 0 and diff // a >= 0


def _split_selector_commas(text: str) -> list[str]:
    """Split a selector list on top-level commas (paren depth 0)."""
    out: list[str] = []
    depth = 0
    buf: list[str] = []
    for ch in text:
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth = max(0, depth - 1)
        if ch == "," and depth == 0:
            out.append("".join(buf))
            buf = []
        else:
            buf.append(ch)
    out.append("".join(buf))
    return [part.strip() for part in out if part.strip()]


def _match_pseudo(name: str, arg: str, node: _Node) -> bool:
    """One pseudo-class against one element. Dynamic ones never match statically."""
    if name == "root":
        return node.parent is None or node.parent.tag == "root"
    if name == "empty":
        return not any(child.tag is not None or child.text.strip() for child in node.children)
    if name in ("first-child", "last-child", "only-child", "nth-child", "nth-last-child"):
        index, count = _sibling_index(node)
        if name == "first-child":
            return index == 1
        if name == "last-child":
            return index == count
        if name == "only-child":
            return count == 1
        if name == "nth-child":
            return _nth_matches(index, arg)
        return _nth_matches(count - index + 1, arg)
    if name in (
        "first-of-type",
        "last-of-type",
        "only-of-type",
        "nth-of-type",
        "nth-last-of-type",
    ):
        index, count = _sibling_index(node, same_type=True)
        if name == "first-of-type":
            return index == 1
        if name == "last-of-type":
            return index == count
        if name == "only-of-type":
            return count == 1
        if name == "nth-of-type":
            return _nth_matches(index, arg)
        return _nth_matches(count - index + 1, arg)
    if name in ("link", "visited", "any-link"):
        # A static fragment cannot tell visited from unvisited; both are links.
        return node.tag == "a" and "href" in node.attrs
    if name == "disabled":
        return "disabled" in node.attrs
    if name in ("enabled", "optional"):
        form_tags = ("input", "button", "select", "textarea", "option", "a")
        if node.tag not in form_tags:
            return False
        if name == "enabled":
            return "disabled" not in node.attrs
        return "required" not in node.attrs
    if name == "required":
        return "required" in node.attrs
    if name == "checked":
        return "checked" in node.attrs or "selected" in node.attrs
    if name in ("read-only", "readonly"):
        return "readonly" in node.attrs
    if name == "read-write":
        return node.tag in ("input", "textarea") and "readonly" not in node.attrs
    if name in ("not", "is", "where"):
        selectors = [
            parsed
            for piece in _split_selector_commas(arg)
            if (parsed := _parse_selector(piece)) is not None
        ]
        hit = any(selector.matches(node) for selector in selectors)
        return not hit if name == "not" else hit
    if name == "has":
        body = arg.strip()
        immediate = body.startswith(">")
        if immediate:
            body = body[1:].strip()
        inner = _parse_selector(body)
        if inner is None:
            return False
        if immediate:
            candidates = [child for child in node.children if child.tag is not None]
        else:
            candidates = []

            def collect(current: _Node) -> None:
                for child in current.children:
                    if child.tag is not None:
                        candidates.append(child)
                        collect(child)

            collect(node)
        return any(inner.matches(candidate) for candidate in candidates)
    # :hover/:focus/:active/:target/:lang(...) and anything unrecognised:
    # parsed (so its rule is harmless) but never true of a static render.
    return False


@dataclass(frozen=True)
class _Pseudo:
    name: str
    arg: str = ""


@dataclass(frozen=True)
class _Part:
    tag: str = ""
    ident: str = ""
    classes: frozenset[str] = frozenset()
    pseudos: tuple[_Pseudo, ...] = ()

    @property
    def specificity(self) -> int:
        score = (100 if self.ident else 0) + 10 * len(self.classes) + (1 if self.tag else 0)
        for pseudo in self.pseudos:
            if pseudo.name == "where":
                continue
            if pseudo.name in ("not", "is", "has"):
                inner = [
                    parsed.specificity
                    for piece in _split_selector_commas(pseudo.arg)
                    if (parsed := _parse_selector(piece.lstrip("> "))) is not None
                ]
                score += max(inner, default=10)
            else:
                score += 10
        return score

    def matches(self, node: _Node) -> bool:
        if node.tag is None:
            return False
        if self.tag and self.tag != node.tag:
            return False
        if self.ident and node.attrs.get("id", "") != self.ident:
            return False
        classes = set(node.attrs.get("class", "").split())
        if self.classes and not self.classes <= classes:
            return False
        return all(_match_pseudo(pseudo.name, pseudo.arg, node) for pseudo in self.pseudos)


@dataclass(frozen=True)
class _Selector:
    parts: tuple[_Part, ...]
    specificity: int
    combinators: tuple[str, ...] = ()  # between parts: " " descendant, ">" child
    pseudo_element: str = ""

    def matches(self, node: _Node) -> bool:
        if not self.parts:
            return False

        def rec(index: int, current: _Node | None) -> bool:
            if current is None or not self.parts[index].matches(current):
                return False
            if index == 0:
                return True
            combinator = self.combinators[index - 1] if index - 1 < len(self.combinators) else " "
            if combinator == ">":
                return rec(index - 1, current.parent)
            ancestor = current.parent
            while ancestor is not None:
                if rec(index - 1, ancestor):
                    return True
                ancestor = ancestor.parent
            return False

        return rec(len(self.parts) - 1, node)


_COMPOUND_TOKEN_RE = re.compile(
    r"::[a-zA-Z-]+|:[a-zA-Z-]+(?:\((?:[^()]|\([^()]*\))*\))?|[.#][\w-]+|\*|[a-zA-Z][\w-]*"
)


def _parse_compound(text: str) -> _Part:
    tag, ident, classes, pseudos = "", "", set(), []
    for match in _COMPOUND_TOKEN_RE.finditer(text):
        piece = match.group(0)
        if piece == "*":
            continue
        if piece.startswith("::"):
            continue  # pseudo-elements are lifted onto the whole selector
        if piece.startswith(":"):
            body = piece[1:]
            if "(" in body:
                name, _, rest = body.partition("(")
                pseudos.append(
                    _Pseudo(name.strip().lower(), rest[:-1] if rest.endswith(")") else rest)
                )
            else:
                pseudos.append(_Pseudo(body.strip().lower()))
        elif piece.startswith("#"):
            ident = piece[1:]
        elif piece.startswith("."):
            classes.add(piece[1:])
        else:
            tag = piece.lower()
    return _Part(tag, ident, frozenset(classes), tuple(pseudos))


def _split_combinators(text: str) -> tuple[list[str], list[str]]:
    """Split a selector into compound texts and the combinators between them."""
    parts: list[str] = []
    combinators: list[str] = []
    buf: list[str] = []
    depth = 0
    pending: str | None = None

    def flush() -> None:
        nonlocal pending
        token = "".join(buf).strip()
        buf.clear()
        if not token:
            return
        if parts:
            combinators.append(pending or " ")
        parts.append(token)
        pending = None

    for ch in text:
        if ch == "(":
            depth += 1
            buf.append(ch)
            continue
        if ch == ")":
            depth = max(0, depth - 1)
            buf.append(ch)
            continue
        if depth == 0 and ch == ">":
            flush()
            pending = ">"
            continue
        if depth == 0 and ch.isspace():
            flush()
            if pending is None and parts:
                pending = " "
            continue
        buf.append(ch)
    flush()
    return parts, combinators


_PSEUDO_ELEMENT_RE = re.compile(r"::([a-zA-Z-]+)\s*$")


def _parse_selector(text: str) -> _Selector | None:
    text = text.strip()
    if not text or text.startswith("@"):
        return None
    pseudo_element = ""
    match = _PSEUDO_ELEMENT_RE.search(text)
    if match is not None:
        pseudo_element = match.group(1).lower()
        text = text[: match.start()].strip()
        if not text:
            text = "*"
    part_texts, combinators = _split_combinators(text)
    if not part_texts:
        return None
    parts = tuple(_parse_compound(token) for token in part_texts)
    specificity = sum(part.specificity for part in parts) + (1 if pseudo_element else 0)
    return _Selector(parts, specificity, tuple(combinators), pseudo_element)


class _Stylesheet:
    """Minimal CSS: selectors, specificity, ``!important`` and variables."""

    def __init__(self, css: str = "", cols: int = 80) -> None:
        self._cols = cols
        self.variables: dict[str, str] = {}
        self.rules: list[tuple[_Selector, int, _Overrides, _Overrides, str]] = []
        self._parse(css)

    def _parse(self, css: str) -> None:
        parsed: list[tuple[str, dict[str, tuple[str, bool]]]] = []
        for match in _RULE_RE.finditer(_COMMENT_RE.sub("", css)):
            parsed.append((match.group(1), _parse_declarations(match.group(2))))
        for _, declarations in parsed:
            for prop, (value, _) in declarations.items():
                if prop.startswith("--"):
                    self.variables[prop] = value
        for order, (selector_text, declarations) in enumerate(parsed):
            normal, important = _overrides_from(declarations, self.variables, cols=self._cols)
            for raw in _split_selector_commas(selector_text):
                selector = _parse_selector(raw)
                if selector is None:
                    continue
                pseudo = selector.pseudo_element
                if pseudo:
                    # ::before/::after rules keep their `content` (parked in
                    # the `before` field until pseudo_overrides_for routes
                    # it by target); other pseudo-elements are inert here.
                    self.rules.append((selector, order, normal, important, pseudo))
                else:
                    # `content` on a plain element does nothing in CSS.
                    self.rules.append(
                        (
                            selector,
                            order,
                            replace(normal, before=None, after=None),
                            replace(important, before=None, after=None),
                            pseudo,
                        )
                    )

    def _merged_for(self, node: _Node, pseudo_values: set[str]) -> tuple[_Overrides, _Overrides]:
        normal: list[tuple[int, int, _Overrides]] = []
        important: list[tuple[int, int, _Overrides]] = []
        for selector, order, ordinary, urgent, pseudo in self.rules:
            if pseudo not in pseudo_values or not selector.matches(node):
                continue
            if ordinary.any():
                normal.append((selector.specificity, order, ordinary))
            if urgent.any():
                important.append((selector.specificity, order, urgent))
        merged = _Overrides()
        for _, _, overrides in sorted(normal, key=lambda rule: (rule[0], rule[1])):
            merged = merged.merge(overrides)
        urgent_merged = _Overrides()
        for _, _, overrides in sorted(important, key=lambda rule: (rule[0], rule[1])):
            urgent_merged = urgent_merged.merge(overrides)
        return merged, urgent_merged

    def overrides_for(self, node: _Node) -> tuple[_Overrides, _Overrides]:
        return self._merged_for(node, {""})

    def pseudo_overrides_for(self, node: _Node) -> _Overrides:
        """``::before``/``::after`` content for ``node`` as before/after fields."""
        contents: dict[str, str] = {}
        for target in ("before", "after"):
            normal, important = self._merged_for(node, {target})
            contents[target] = normal.merge(important).before or ""
        return _Overrides(before=contents["before"], after=contents["after"])

    def declarations(self, text: str) -> tuple[_Overrides, _Overrides]:
        declarations = _parse_declarations(text)
        local = dict(self.variables)
        for prop, (value, _) in declarations.items():
            if prop.startswith("--"):
                local[prop] = _resolve(value, local)
        normal, important = _overrides_from(declarations, local, cols=self._cols)
        # An inline style cannot target a pseudo-element.
        return (
            replace(normal, before=None, after=None),
            replace(important, before=None, after=None),
        )


@dataclass
class _Node:
    tag: str | None = None
    attrs: dict[str, str] = field(default_factory=dict)
    children: list[_Node] = field(default_factory=list)
    text: str = ""
    parent: _Node | None = field(default=None, repr=False)

    def content(self) -> str:
        return self.text if self.tag is None else "".join(c.content() for c in self.children)


@dataclass
class _LayoutItem:
    """One flex/grid item: an element (or bare text) child of the container."""

    node: _Node
    parent_style: _Style  # the container's style, as render parent
    style: _Style  # this item's own computed style
    index: int


class _Tree(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.root = _Node("root")
        self._stack = [self.root]
        self._skip = 0
        self.styles: list[str] = []
        self._style_parts: list[str] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "style" and not self._skip:
            self._skip = 1
            self._style_parts = []
            return
        if self._skip or tag in _SKIP_TAGS:
            self._skip += int(tag in _SKIP_TAGS)
            return
        attrs_dict = {k: v or "" for k, v in attrs}
        if "hidden" in attrs_dict:
            prior = attrs_dict.get("style", "")
            attrs_dict["style"] = f"{prior};display:none" if prior else "display:none"
        node = _Node(tag, attrs_dict, parent=self._stack[-1])
        self._stack[-1].children.append(node)
        if tag not in _VOID_TAGS:
            self._stack.append(node)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if not self._skip:
            attrs_dict = {k: v or "" for k, v in attrs}
            if "hidden" in attrs_dict:
                prior = attrs_dict.get("style", "")
                attrs_dict["style"] = f"{prior};display:none" if prior else "display:none"
            self._stack[-1].children.append(_Node(tag, attrs_dict, parent=self._stack[-1]))

    def handle_endtag(self, tag: str) -> None:
        if tag == "style" and self._style_parts is not None:
            self.styles.append("".join(self._style_parts))
            self._style_parts = None
            self._skip = 0
            return
        if tag in _SKIP_TAGS:
            self._skip = max(0, self._skip - 1)
            return
        for index in range(len(self._stack) - 1, 0, -1):
            if self._stack[index].tag == tag:
                del self._stack[index:]
                return

    def handle_data(self, data: str) -> None:
        if self._style_parts is not None:
            self._style_parts.append(data)
            return
        if not self._skip:
            self._stack[-1].children.append(_Node(text=data, parent=self._stack[-1]))


class HTMLView:
    """Render an HTML fragment into styled terminal rows.

    ``css`` is an optional stylesheet applied after any ``<style>`` tags in
    the fragment; useful when the CSS lives in Python rather than HTML.
    """

    def __init__(self, cols: int, css: str = "") -> None:
        self.cols = max(20, cols)
        self._extra_css = css
        self._sheet = _Stylesheet(cols=self.cols)
        self._computed: dict[int, _Overrides] = {}
        self._pseudo: dict[int, tuple[str, str]] = {}

    def render(self, html: str) -> list[str]:
        tree = _Tree()
        tree.feed(html)
        tree.close()
        self._sheet = _Stylesheet("\n".join([*tree.styles, self._extra_css]), cols=self.cols)
        self._computed = {}
        self._pseudo = {}
        self._resolve_styles(tree.root.children)
        rows: list[str] = []
        self._blocks(tree.root.children, rows, self._base(), 0)
        return self._tidy(rows)

    def _resolve_styles(self, nodes: list[_Node]) -> None:
        for node in nodes:
            css_normal, css_urgent = self._sheet.overrides_for(node)
            inline_normal, inline_urgent = self._sheet.declarations(node.attrs.get("style", ""))
            merged = css_normal.merge(inline_normal).merge(css_urgent).merge(inline_urgent)
            self._computed[id(node)] = merged
            pseudo = self._sheet.pseudo_overrides_for(node)
            self._pseudo[id(node)] = (pseudo.before or "", pseudo.after or "")
            style = _apply(self._base(), merged)
            if style.hidden:
                continue  # display:none / visibility:hidden prune the subtree
            self._resolve_styles(node.children)

    # -- inline -------------------------------------------------------------

    def _base(self) -> _Style:
        return _Style(fg=theme.current().hint_style)

    @staticmethod
    def _transform(text: str, style: _Style) -> str:
        if style.transform == "uppercase":
            return text.upper()
        if style.transform == "lowercase":
            return text.lower()
        if style.transform == "capitalize":
            return text.title()
        return text

    def _add_pseudo(self, node: _Node, text: str, style: _Style) -> str:
        """Wrap ``text`` with the node's ``::before``/``::after`` content."""
        before, after = self._pseudo.get(id(node), ("", ""))
        if not before and not after:
            return text
        head = style.wrap(self._transform(before, style)) if before else ""
        tail = style.wrap(self._transform(after, style)) if after else ""
        return head + text + tail

    def _inline(self, node: _Node, style: _Style) -> str:
        if node.tag is None:
            text = self._transform(re.sub(r"\s+", " ", node.text), style)
            return style.wrap(text) if text and style.open() else text

        t = node.tag
        child = style
        if t in ("b", "strong"):
            child = style.with_(bold=True)
        elif t in ("i", "em", "cite"):
            child = style.with_(italic=True)
        elif t == "u":
            child = style.with_(underline=True)
        elif t in ("s", "del", "strike"):
            child = style.with_(strike=True)
        elif t == "small":
            child = style.with_(dim=True)
        elif t == "mark":
            child = style.with_(fg="#1a1a1a", bg=_NAMED_COLORS["yellow"])
        elif t in ("code", "kbd", "samp"):
            child = style.with_(fg="#ff9e9e", bg="#262a33")
        elif t == "a":
            child = style.with_(fg=theme.current().link_style, underline=True)
        child = _apply(child, self._computed.get(id(node)))
        if child.hidden:
            return ""

        if t == "img":
            alt = node.attrs.get("alt", "image")
            return f"{theme.current().dim_style}[image: {alt}]{ansi.RESET}"

        body = "".join(self._inline(c, child) for c in node.children)
        body = self._add_pseudo(node, body, child)
        if child.pl or child.pr:
            body = child.wrap(" " * child.pl) + body + child.wrap(" " * child.pr)
        if t == "a" and node.attrs.get("href"):
            return ansi.osc8(node.attrs["href"], body)
        return body

    def _inline_children(self, node: _Node, style: _Style) -> str:
        return "".join(self._inline(c, style) for c in node.children)

    # -- blocks -------------------------------------------------------------

    @staticmethod
    def _aligned(rows: list[str], width: int, align: str) -> list[str]:
        if align == "left":
            return rows
        out = []
        for row in rows:
            pad = max(0, width - ansi.width(row))
            left = pad if align == "right" else pad // 2
            out.append(" " * left + row)
        return out

    @staticmethod
    def _fill_bg(row: str, target: int, style: _Style) -> str:
        """Pad ``row`` to ``target`` cells with the style's background color."""
        missing = target - ansi.width(row)
        if missing <= 0 or not style.bg:
            return row
        return row + style.wrap(" " * missing)

    @staticmethod
    def _bgrow(count: int, width: int, style: _Style) -> list[str]:
        """Blank rows painted with ``style``'s background (padding rows)."""
        if count <= 0:
            return []
        cell = style.wrap(" " * max(1, width))
        return [cell] * count

    @staticmethod
    def _hline(width: int, style: _Style) -> str:
        """A horizontal rule, ``─`` repeated, in the border color if set."""
        color = _paint(style.border_color, bg=bool(style.bg)) if style.border_color else ""
        bg = _paint(style.bg, bg=True)
        return f"{color}{bg}{ansi.repeat('─', max(0, width))}{ansi.RESET}"

    def _blocks(
        self,
        nodes: list[_Node],
        rows: list[str],
        style: _Style,
        indent: int,
        width: int | None = None,
    ) -> None:
        # `width` is the total available cells from the left edge; flex/grid
        # items pass their allocated width so their contents wrap to it.
        # An allocated width is honoured exactly (no 8-cell floor) — the
        # floor only guards the top-level view against degenerate indents.
        total_width = self.cols if width is None else width
        floor = 1 if width is not None else 8
        width = max(floor, total_width - indent)
        prev_mb = 0  # collapsed bottom margin of the previous emitted block
        pending_mt = 0  # top margin of the next block, collapsed with prev_mb

        def flush() -> None:
            nonlocal prev_mb, pending_mt
            gap = max(pending_mt, prev_mb, 1 if rows and rows[-1] else 0)
            for _ in range(min(gap, 3)):
                rows.append("")
            pending_mt = 0

        for node in nodes:
            if node.tag is None:
                own = _apply(style, None)
                text = self._transform(re.sub(r"\s+", " ", node.text).strip(), own)
                if text:
                    flush()
                    rows.extend(
                        self._aligned(
                            [
                                self._fill_bg(r, width, own)
                                for r in ansi.wrap(own.wrap(text), width)
                            ],
                            width,
                            own.align,
                        )
                    )
                continue

            t = node.tag
            base = style.with_(bold=True) if t in _HEADINGS else style
            own = _apply(base, self._computed.get(id(node)))
            if own.hidden:
                continue
            if own.display == "inline":
                # display:inline on a block-level tag: render children inline.
                text = self._add_pseudo(node, self._inline_children(node, own).strip(), own)
                if text:
                    flush()
                    rows.extend(ansi.wrap(text, width))
                continue

            content: list[str] = []
            inner_width = max(floor, width - own.pl - own.pr - 2 * (1 if own.border else 0))
            inner_indent = indent + own.pl + (1 if own.border else 0)

            def emit(inner: list[str], own: _Style = own) -> None:
                nonlocal prev_mb, pending_mt
                if not inner:
                    return
                flush()
                if own.border:
                    bar = _paint(own.border_color) or ansi.dim()
                    edge = f"{bar}│{ansi.RESET}"
                    inner = [" " * indent + edge + " " + r + " " + edge for r in inner]
                else:
                    inner = [" " * indent + r for r in inner]
                rows.extend(inner)
                prev_mb = own.mb

            if own.display in ("flex", "grid"):
                content.extend(self._layout_rows(node, own, inner_width))
            elif t in _HEADINGS:
                level = int(t[1])
                head = self._add_pseudo(node, self._inline_children(node, own), own)
                if level == 1:
                    head = f"{ansi.UNDERLINE}{head}{ansi.UNDERLINE_OFF}"
                wrapped = self._aligned(ansi.wrap(head, inner_width), inner_width, own.align)
                content.extend(self._fill_bg(r, inner_width, own) for r in wrapped)
                if level <= 2:
                    content.append(self._hline(inner_width, own.with_(border_color="")))
            elif t in ("p", "div", "section", "article", "header", "footer", "main", "span"):
                text = self._add_pseudo(node, self._inline_children(node, own).strip(), own)
                if text:
                    wrapped = self._aligned(ansi.wrap(text, inner_width), inner_width, own.align)
                    content.extend(self._fill_bg(r, inner_width, own) for r in wrapped)
            elif t in ("ul", "ol"):
                self._list(node, content, own, inner_indent, t == "ol", width=total_width)
            elif t == "li":
                self._item(node, content, own, inner_indent, "•", width=total_width)
            elif t == "blockquote":
                inner_rows: list[str] = []
                self._blocks(node.children, inner_rows, own.with_(dim=True), 0, width=total_width)
                rail = f"{ansi.dim()}│ {ansi.RESET}"
                for line in inner_rows:
                    content.append(rail + line if line else rail.rstrip())
            elif t == "pre":
                self._pre(node, content, own, indent, width)
            elif t == "table":
                self._table(node, content, own, inner_width)
            elif t == "hr":
                content.append(self._hline(inner_width, own))
            elif t == "br":
                content.append("")
            elif t == "img":
                content.append(
                    f"{ansi.dim()}[image: {node.attrs.get('alt', 'image')}]{ansi.RESET}"
                )
            elif t in _INLINE_TAGS:
                text = self._inline(node, own).strip()
                if text:
                    content.extend(ansi.wrap(text, inner_width))
            else:
                self._blocks(node.children, content, own, inner_indent, width=total_width)

            # Vertical padding rows (styled bg), then content, then bottom pad.
            padded = (
                self._bgrow(own.pt, inner_width, own)
                + content
                + self._bgrow(own.pb, inner_width, own)
            )
            if own.pl or own.pr:
                pad_left = " " * own.pl
                pad_right = " " * own.pr
                if own.bg:
                    pad_left = own.wrap(pad_left)
                    pad_right = own.wrap(pad_right)
                padded = [pad_left + r + pad_right for r in padded]
            pending_mt = own.mt
            emit(padded)

        flush()

    # -- flex/grid layout ----------------------------------------------------
    #
    # Items are measured, allocated cells with ctx.term.layout, then
    # re-rendered at their allocated width (so text wraps for real) and
    # composed back into rows. Row heights are rebuilt from the re-rendered
    # items, since a narrower item can be taller than its measurement was.

    @staticmethod
    def _align_offset(mode: str, total: int, size: int) -> int:
        if mode == "center":
            return max(0, (total - size) // 2)
        if mode == "flex-end":
            return max(0, total - size)
        return 0

    @staticmethod
    def _compose_segments(
        segments: dict[int, list[tuple[int, str, int]]], total_rows: int
    ) -> list[str]:
        out: list[str] = []
        for y in range(total_rows):
            row = ""
            for x, line, w in sorted(segments.get(y, [])):
                if ansi.width(row) < x:
                    row += " " * (x - ansi.width(row))
                row += ansi.pad(ansi.clip(line, w), w)
            out.append(row.rstrip(" "))
        return out

    @staticmethod
    def _clean_layout_parent(container: _Style) -> _Style:
        """The container style an item inherits: text styles yes, layout no.

        ``display`` and the flex/grid/box fields are not inherited in CSS;
        passing the container's own straight down would make every item a
        flex/grid container of its children (indefinitely).
        """
        return replace(
            container,
            display="",
            flex_direction="",
            flex_wrap="",
            justify_content="",
            align_items="",
            align_self="",
            order=0,
            flex_grow=0.0,
            flex_shrink=1.0,
            flex_basis=None,
            width=None,
            min_width=None,
            max_width=None,
            col_gap=0,
            row_gap=0,
            grid_cols="",
            grid_rows="",
            grid_col_start=None,
            grid_col_end=None,
            grid_col_span=1,
            grid_row_start=None,
            grid_row_end=None,
            grid_row_span=1,
            before="",
            after="",
            mt=0,
            mr=0,
            mb=0,
            ml=0,
            pt=0,
            pr=0,
            pb=0,
            pl=0,
            border=0,
            bt=0,
            br=0,
            bb=0,
            bl=0,
            border_color="",
        )

    def _layout_records(self, node: _Node, container: _Style) -> list[_LayoutItem]:
        clean = self._clean_layout_parent(container)
        records: list[_LayoutItem] = []
        for child in node.children:
            if child.tag is None:
                if child.text.strip():
                    records.append(_LayoutItem(child, clean, clean, len(records)))
                continue
            own = _apply(clean, self._computed.get(id(child)))
            if own.hidden:
                continue
            records.append(_LayoutItem(child, clean, own, len(records)))
        return records

    @staticmethod
    def _trim_item_rows(rows: list[str]) -> list[str]:
        rows = list(rows)
        while rows and not ansi.strip_ansi(rows[0]).strip():
            rows.pop(0)
        while rows and not ansi.strip_ansi(rows[-1]).strip():
            rows.pop()
        return rows

    def _render_layout_item(self, record: _LayoutItem, width: int) -> list[str]:
        width = max(1, width)
        node = record.node
        if node.tag is None:
            text = self._transform(re.sub(r"\s+", " ", node.text).strip(), record.parent_style)
            if not text:
                return []
            return [record.parent_style.wrap(row) for row in ansi.wrap(text, width)]
        rows: list[str] = []
        self._blocks([node], rows, record.parent_style, 0, width=width)
        return self._trim_item_rows(rows)

    def _inline_only_width(self, record: _LayoutItem) -> int | None:
        node = record.node
        if node.tag is None:
            text = self._transform(re.sub(r"\s+", " ", node.text).strip(), record.parent_style)
            return ansi.width(text) if text else None

        def inline_only(current: _Node) -> bool:
            return all(
                child.tag is None or child.tag in _INLINE_TAGS or inline_only(child)
                for child in current.children
            )

        if not inline_only(node):
            return None
        text = self._add_pseudo(node, self._inline_children(node, record.style), record.style)
        return ansi.width(text.strip()) if text.strip() else None

    def _natural_width(self, record: _LayoutItem, container_width: int) -> int:
        inline = self._inline_only_width(record)
        if inline is not None:
            return max(1, inline)
        rows = self._render_layout_item(record, container_width)
        return max((ansi.width(row) for row in rows), default=1)

    def _layout_rows(self, node: _Node, container: _Style, width: int) -> list[str]:
        records = self._layout_records(node, container)
        if not records:
            return []
        if container.display == "grid":
            return self._grid_rows(records, container, width)
        return self._flex_rows(records, container, width)

    def _flex_rows(self, records: list[_LayoutItem], container: _Style, width: int) -> list[str]:
        direction = container.flex_direction or "row"
        ordered = sorted(records, key=lambda r: (r.style.order, r.index))
        align_mode = container.align_items or "stretch"
        if direction.startswith("column"):
            seq = list(reversed(ordered)) if direction == "column-reverse" else ordered
            items: list[layout.Item] = []
            for record in seq:
                per_align = record.style.align_self or align_mode
                cross = (
                    width
                    if per_align == "stretch"
                    else (record.style.width or self._natural_width(record, width))
                )
                cross = max(1, min(width, cross))
                height = max(1, len(self._render_layout_item(record, cross)))
                items.append(
                    layout.Item(
                        width=cross,
                        height=height,
                        grow=record.style.flex_grow,
                        shrink=record.style.flex_shrink,
                    )
                )
            rects = layout.flex_column(
                items,
                width,
                gap=container.row_gap,
                justify=container.justify_content or "flex-start",
                align=align_mode,
            )
            segments: dict[int, list[tuple[int, str, int]]] = {}
            total = 0
            for record, rect in zip(seq, rects, strict=True):
                per_align = record.style.align_self or align_mode
                x = self._align_offset(per_align, width, rect.width)
                rendered = self._render_layout_item(record, rect.width)
                for r, line in enumerate(rendered):
                    segments.setdefault(rect.y + r, []).append((x, line, rect.width))
                total = max(total, rect.y + max(1, len(rendered)))
            return self._compose_segments(segments, total)

        seq = list(reversed(ordered)) if direction == "row-reverse" else ordered
        items = []
        for record in seq:
            style = record.style
            base = style.flex_basis
            if base is None:
                base = (
                    style.width if style.width is not None else self._natural_width(record, width)
                )
            base = max(1, base)
            height = max(1, len(self._render_layout_item(record, min(base, width))))
            items.append(
                layout.Item(
                    width=base,
                    height=height,
                    grow=style.flex_grow,
                    shrink=style.flex_shrink,
                    min_width=style.min_width or 0,
                    max_width=style.max_width,
                )
            )
        rects = layout.flex_row(
            items,
            width,
            gap=container.col_gap,
            row_gap=container.row_gap,
            justify=container.justify_content or "flex-start",
            align=align_mode,
            wrap=container.flex_wrap == "wrap",
        )
        rendered = [
            self._render_layout_item(record, max(1, rect.width))
            for record, rect in zip(seq, rects, strict=True)
        ]
        groups: list[list[int]] = []
        for index, rect in enumerate(rects):
            if not groups or rect.y != rects[groups[-1][0]].y:
                groups.append([])
            groups[-1].append(index)
        segments: dict[int, list[tuple[int, str, int]]] = {}
        y_cursor = 0
        for group_index, group in enumerate(groups):
            line_h = max((len(rendered[i]) for i in group), default=1)
            line_h = max(1, line_h)
            for i in group:
                record, rect, rows = seq[i], rects[i], rendered[i]
                per_align = record.style.align_self or align_mode
                offset = (
                    0
                    if per_align == "stretch"
                    else self._align_offset(per_align, line_h, len(rows))
                )
                for r, line in enumerate(rows):
                    segments.setdefault(y_cursor + offset + r, []).append(
                        (rect.x, line, rect.width)
                    )
            y_cursor += line_h
            if group_index < len(groups) - 1:
                y_cursor += container.row_gap
        return self._compose_segments(segments, y_cursor)

    def _fixed_grid_rows(self, template: str, width: int) -> list[int | None]:
        if not template.strip():
            return []
        tokens = layout._expand_tracks(layout._split_top(template), width, 0)
        rows: list[int | None] = []
        for token in tokens:
            low = token.strip().lower()
            if low in ("auto",) or low.endswith("fr") or "%" in low:
                rows.append(None)
            else:
                rows.append(_length_px(low, width, vertical=True))
        return rows

    def _grid_rows(self, records: list[_LayoutItem], container: _Style, width: int) -> list[str]:
        ordered = sorted(records, key=lambda r: (r.style.order, r.index))
        items: list[layout.Item] = []
        for record in ordered:
            style = record.style
            natural = self._natural_width(record, width)
            height = max(1, len(self._render_layout_item(record, min(natural, width))))
            items.append(
                layout.Item(
                    width=natural,
                    height=height,
                    col_start=style.grid_col_start,
                    col_end=style.grid_col_end,
                    col_span=style.grid_col_span,
                    row_start=style.grid_row_start,
                    row_end=style.grid_row_end,
                    row_span=style.grid_row_span,
                )
            )
        rects = layout.grid(
            items,
            width,
            columns=container.grid_cols or "1fr",
            column_gap=container.col_gap,
            row_gap=container.row_gap,
            align_items=container.align_items or "stretch",
        )
        rendered = [
            self._render_layout_item(record, max(1, rect.width))
            for record, rect in zip(ordered, rects, strict=True)
        ]
        align_mode = container.align_items or "stretch"
        segments: dict[int, list[tuple[int, str, int]]] = {}
        spans_rows = any(
            item.row_span > 1
            or (
                item.row_end is not None
                and item.row_start is not None
                and item.row_end - item.row_start > 1
            )
            for item in items
        )
        if spans_rows:
            # A spanning item's height crosses rows, so its layout rectangle
            # is the placement contract; compose absolutely by it.
            total = 0
            for record, rect, rows in zip(ordered, rects, rendered, strict=True):
                per_align = record.style.align_self or align_mode
                offset = (
                    0
                    if per_align == "stretch"
                    else self._align_offset(per_align, rect.height, len(rows))
                )
                for r, line in enumerate(rows):
                    segments.setdefault(rect.y + offset + r, []).append((rect.x, line, rect.width))
                total = max(total, rect.y + offset + max(1, len(rows)))
            return self._compose_segments(segments, total)

        groups: dict[int, list[int]] = {}
        for index, rect in enumerate(rects):
            groups.setdefault(rect.y, []).append(index)
        fixed_rows = self._fixed_grid_rows(container.grid_rows, width)
        y_cursor = 0
        ordered_groups = [groups[y] for y in sorted(groups)]
        for group_index, group in enumerate(ordered_groups):
            actual = max((len(rendered[i]) for i in group), default=1)
            fixed = fixed_rows[group_index] if group_index < len(fixed_rows) else None
            row_h = max(1, actual, fixed or 0)
            for i in group:
                record, rect, rows = ordered[i], rects[i], rendered[i]
                per_align = record.style.align_self or align_mode
                offset = (
                    0
                    if per_align == "stretch"
                    else self._align_offset(per_align, row_h, len(rows))
                )
                for r, line in enumerate(rows):
                    segments.setdefault(y_cursor + offset + r, []).append(
                        (rect.x, line, rect.width)
                    )
            y_cursor += row_h
            if group_index < len(ordered_groups) - 1:
                y_cursor += container.row_gap
        return self._compose_segments(segments, y_cursor)

    def _list(
        self,
        node: _Node,
        rows: list[str],
        style: _Style,
        indent: int,
        ordered: bool,
        width: int | None = None,
    ) -> None:
        items = [c for c in node.children if c.tag == "li"]
        for index, item in enumerate(items, 1):
            self._item(item, rows, style, indent, f"{index}." if ordered else "•", width=width)

    def _item(
        self,
        node: _Node,
        rows: list[str],
        style: _Style,
        indent: int,
        marker: str,
        width: int | None = None,
    ) -> None:
        style = _apply(style, self._computed.get(id(node)))
        lead = " " * indent
        bullet = f"{theme.current().dim_style}{marker}{ansi.RESET} "
        nested = [c for c in node.children if c.tag in ("ul", "ol")]
        inline_text = self._add_pseudo(
            node,
            self._inline_children(
                _Node(children=[c for c in node.children if c not in nested]), style
            ).strip(),
            style,
        )
        prefix_w = indent + ansi.width(marker) + 1
        available = self.cols if width is None else width
        if inline_text:
            lines = ansi.wrap(inline_text, max(8, available - prefix_w))
            rows.append(lead + bullet + lines[0])
            rows.extend(" " * prefix_w + line for line in lines[1:])
        for sub in nested:
            self._list(sub, rows, style, indent + 2, sub.tag == "ol", width=width)

    def _pre(self, node: _Node, rows: list[str], style: _Style, indent: int, width: int) -> None:
        classes = node.attrs.get("class", "").split()
        lang = classes[-1].removeprefix("language-")[:16] if classes else ""
        label = f"─ {lang} " if lang else "─ code "
        fill = ansi.repeat("─", max(0, min(width, 60) - ansi.width(label)))
        rows.append(f"{ansi.dim()}{label}{fill}{ansi.RESET}")
        code_style = style.with_(fg="#d6deeb")
        for line in node.content().splitlines() or [""]:
            for chunk in ansi.hard_wrap(line.expandtabs(4), max(8, width - indent)):
                rows.append(code_style.wrap(chunk))
        rows.append(f"{ansi.dim()}{ansi.repeat('─', min(width, 60))}{ansi.RESET}")

    def _table(self, node: _Node, rows: list[str], style: _Style, width: int) -> None:
        """Draw tables like ``markdown.render``: no outer rails, a bold header."""
        table_rows: list[list[tuple[str, bool, str]]] = []
        table_align = _cell_align(node)
        for tr in (c for c in node.children if c.tag == "tr"):
            row_align = _cell_align(tr, table_align)
            cells: list[tuple[str, bool, str]] = []
            for cell in (c for c in tr.children if c.tag in ("td", "th")):
                overrides = self._computed.get(id(cell))
                align = (
                    overrides.align
                    if overrides and overrides.align
                    else _cell_align(cell, row_align)
                )
                text = re.sub(r"\s+", " ", self._inline_children(cell, style)).strip(" ")
                cells.append((text, cell.tag == "th", align))
            if cells:
                table_rows.append(cells)
        if not table_rows:
            return

        columns = max(len(row) for row in table_rows)
        for row in table_rows:
            row.extend([("", False, "left")] * (columns - len(row)))

        width = max(1, width)
        widths = [1] * columns
        for row in table_rows:
            for index, (text, _, _) in enumerate(row):
                widths[index] = max(widths[index], ansi.width(text))
        # Same layout contract as the markdown table: shrink columns to
        # fit (3-cell floor) and wrap cell text; tighten, then stack.
        sep_wide = f" {ansi.dim()}│{ansi.RESET} "
        sep_tight = f"{ansi.dim()}│{ansi.RESET}"
        avail_wide = width - ansi.width(sep_wide) * (columns - 1)
        fit = ansi.fit_widths(widths, avail_wide, minimum=3)
        wrap = fit is None
        tight = False
        if wrap:
            if avail_wide >= columns:
                fit = ansi.fit_widths(widths, avail_wide, minimum=1)
            else:
                tight = True
                avail = width - (columns - 1)
                fit = ansi.fit_widths(widths, avail, minimum=1) if avail >= columns else None
        sep = sep_tight if tight else sep_wide

        header = next((i for i, row in enumerate(table_rows) if any(h for _, h, _ in row)), 0)
        if fit is None:
            rule = f"{ansi.dim()}{ansi.repeat('─', width)}{ansi.RESET}"
            for index, row in enumerate(table_rows):
                for text, _, align in row:
                    for line in ansi.wrap_cached(text, width) or [""]:
                        cell = _align_cell(line, width, align)
                        if index == header:
                            cell = f"{ansi.BOLD}{cell}{ansi.DIM_OFF}"
                        rows.append(cell)
                if index == header or index < len(table_rows) - 1:
                    rows.append(rule)
            return
        widths = fit
        joiner = "┼" if tight else "─┼─"
        for index, row in enumerate(table_rows):
            lines_per_cell: list[list[str]] = []
            for col, (text, _, _) in enumerate(row):
                # Like the markdown table: shrink columns to fit, then
                # wrap cell text instead of clipping it with an ellipsis.
                lines_per_cell.append(list(ansi.wrap_cached(text, widths[col]) or [""]))
            height = max((len(lines) for lines in lines_per_cell), default=1)
            for line_no in range(height):
                parts = []
                for col, (_, _, align) in enumerate(row):
                    lines = lines_per_cell[col]
                    text = lines[line_no] if line_no < len(lines) else ""
                    cell = _align_cell(text, widths[col], align)
                    if index == header:
                        cell = f"{ansi.BOLD}{cell}{ansi.DIM_OFF}"
                    parts.append(cell)
                rows.append(sep.join(parts))
            if index == header:
                rule = f"{ansi.dim()}{joiner}{ansi.RESET}".join(
                    ansi.repeat("─", w) for w in widths
                )
                rows.append(rule)

    def _tidy(self, rows: list[str]) -> list[str]:
        out: list[str] = []
        for row in rows:
            if not row and (not out or not out[-1]):
                continue
            out.append(row)
        while out and not out[-1]:
            out.pop()
        return out


def render(html: str, cols: int, css: str = "") -> list[str]:
    """Render an HTML fragment to styled rows, like ``markdown.render``."""
    return HTMLView(cols, css=css).render(html)


# -- high-level, markup-free builders ----------------------------------------


class _Raw(str):
    """Markup that must not be escaped again when nested."""


def raw(fragment: object) -> str:
    """Insert trusted markup verbatim, e.g. ``p(markup=f"{b('x')} ...")``."""
    return _Raw(str(fragment))


def _esc(value: object) -> str:
    if isinstance(value, _Raw):
        return str(value)
    return _escape(str(value), quote=False)


def _tag(name: str, content: object, **attrs: object) -> str:
    parts = []
    for key, value in attrs.items():
        if value is None or value is False:
            continue
        attr = "class" if key in ("cls", "class_") else key.rstrip("_").replace("_", "-")
        parts.append(f' {attr}="{_escape(str(value), quote=True)}"')
    open_tag = f"<{name}{''.join(parts)}>"
    if name in ("img", "hr", "br", "input", "meta", "link"):
        return open_tag
    return f"{open_tag}{_esc(content)}</{name}>"


def _inline(name: str, text: object, attrs: str = "") -> str:
    return _Raw(f"<{name}{attrs}>{_esc(text)}</{name}>")


def _b(text: object) -> str:
    return _inline("b", text)


def _i(text: object) -> str:
    return _inline("i", text)


def _u(text: object) -> str:
    return _inline("u", text)


def _s(text: object) -> str:
    return _inline("s", text)


def _mark(text: object) -> str:
    return _inline("mark", text)


def _small(text: object) -> str:
    return _inline("small", text)


def _code(text: object) -> str:
    return _inline("code", text)


def _span(text: object, style: str = "", cls: str | None = None) -> str:
    attrs = f' class="{_escape(cls, quote=True)}"' if cls else ""
    if style:
        attrs += f' style="{_escape(style, quote=True)}"'
    return _inline("span", text, attrs)


def _link(label: object, url: str, cls: str | None = None) -> str:
    attrs = f' class="{_escape(cls, quote=True)}"' if cls else ""
    return _Raw(f'<a href="{_escape(url, quote=True)}"{attrs}>{_esc(label)}</a>')


b, i, u, s = _b, _i, _u, _s
mark, small, code, span, link = _mark, _small, _code, _span, _link


class CSS:
    """Attachable stylesheet: ``CSS().add(".warn", color="red")``.

    Python keyword names map to CSS properties by turning ``_`` into ``-``.
    Only the properties the renderer understands have any effect.
    """

    def __init__(self, **variables: object) -> None:
        self.variables: dict[str, str] = {}
        self.rules: dict[str, dict[str, str]] = {}
        for name, value in variables.items():
            self.var(name, value)

    def var(self, name: str, value: object) -> CSS:
        key = name if name.startswith("--") else f"--{name}"
        self.variables[key] = str(value)
        return self

    def add(self, selector: str, **properties: object) -> CSS:
        rule = self.rules.setdefault(selector, {})
        for name, value in properties.items():
            rule[name.rstrip("_").replace("_", "-")] = str(value)
        return self

    def to_css(self) -> str:
        root = ""
        if self.variables:
            body = " ".join(f"{name}: {value};" for name, value in self.variables.items())
            root = f":root {{ {body} }}"
        rules = [
            f"{selector} {{ {' '.join(f'{k}: {v};' for k, v in props.items())} }}"
            for selector, props in self.rules.items()
        ]
        return "\n".join([root, *rules])

    def attach(self, html: HTML) -> HTML:
        return html.css(self)


class HTML:
    """Build a document from pieces; no raw HTML required.

    ``HTML(width=80).h1("Title").p("Hello", bold="world").ul(["one", "two"])``

    Sections can also be passed to the constructor (applied in the order
    given): ``HTML(width=80, h1="Title", p=["a", "b"], ul=["x"])``.
    Every builder returns ``self`` so calls can be chained.
    """

    def __init__(self, width: int = 80, css: CSS | str | None = None, **sections: object) -> None:
        self.width = width
        self._css: CSS | str | None = css
        self._parts: list[str] = []
        builders = {
            "h1": lambda value: self.h1(value),
            "h2": lambda value: self.h2(value),
            "h3": lambda value: self.h3(value),
            "p": lambda value: self.paragraphs(value),
            "ul": lambda value: self.ul(value),
            "ol": lambda value: self.ol(value),
            "table": lambda value: self.table(**value),
            "code": lambda value: self.code(value),
            "quote": lambda value: self.quote(value),
        }
        for name, value in sections.items():
            if name not in builders:
                raise ValueError(f"unknown section: {name}")
            builders[name](value)

    # -- document -----------------------------------------------------------

    def css(self, css: CSS | str) -> HTML:
        self._css = css
        return self

    def add(self, fragment: str) -> HTML:
        self._parts.append(fragment)
        return self

    def raw(self, fragment: str) -> HTML:
        return self.add(fragment)

    def to_html(self) -> str:
        return "\n".join(self._parts)

    def render(self) -> list[str]:
        stylesheet = self._css.to_css() if isinstance(self._css, CSS) else (self._css or "")
        return render(self.to_html(), self.width, css=stylesheet)

    def text(self) -> str:
        return "\n".join(self.render())

    # -- blocks -------------------------------------------------------------

    def heading(self, text: object, level: int = 1, cls: str | None = None) -> HTML:
        self._parts.append(_tag(f"h{level}", text, cls=cls))
        return self

    def h1(self, text: object, cls: str | None = None) -> HTML:
        return self.heading(text, 1, cls)

    def h2(self, text: object, cls: str | None = None) -> HTML:
        return self.heading(text, 2, cls)

    def h3(self, text: object, cls: str | None = None) -> HTML:
        return self.heading(text, 3, cls)

    def h4(self, text: object, cls: str | None = None) -> HTML:
        return self.heading(text, 4, cls)

    def h5(self, text: object, cls: str | None = None) -> HTML:
        return self.heading(text, 5, cls)

    def h6(self, text: object, cls: str | None = None) -> HTML:
        return self.heading(text, 6, cls)

    def p(
        self,
        text: object = "",
        *,
        bold: object = None,
        italic: object = None,
        code: object = None,
        link: tuple[object, str] | None = None,
        cls: str | None = None,
        style: str | None = None,
        markup: object = None,
    ) -> HTML:
        body = _esc(text)
        if bold is not None:
            body += " " + _b(bold)
        if italic is not None:
            body += " " + _i(italic)
        if code is not None:
            body += " " + _code(code)
        if link is not None:
            body += " " + _link(link[0], link[1])
        if markup:
            body += " " + str(markup)
        self._parts.append(_tag("p", raw(body), cls=cls, style=style))
        return self

    def paragraphs(self, items: object) -> HTML:
        for item in items if isinstance(items, (list, tuple)) else [items]:
            if isinstance(item, dict):
                self.p(**item)
            else:
                self.p(item)
        return self

    def _list(self, tag: str, items: object, cls: str | None = None) -> HTML:
        def item_markup(item: object) -> str:
            if isinstance(item, dict):
                text = _esc(item.get("text", ""))
                children = item.get("children") or item.get("items") or []
                nested = self._list(tag, children).to_html() if children else ""
                return _tag("li", raw(text + nested), cls=item.get("cls"))
            if isinstance(item, (list, tuple)):
                return _tag("li", raw(_esc(str(item[0])) + self._list(tag, item[1:]).to_html()))
            return _tag("li", item)

        attrs = f' class="{_escape(cls, quote=True)}"' if cls else ""
        items = items if isinstance(items, (list, tuple)) else [items]
        body = "".join(item_markup(item) for item in items)
        self._parts.append(f"<{tag}{attrs}>{body}</{tag}>")
        return self

    def ul(self, items: object, cls: str | None = None) -> HTML:
        return self._list("ul", items, cls)

    def ol(self, items: object, cls: str | None = None) -> HTML:
        return self._list("ol", items, cls)

    def table(
        self,
        headers: list[object],
        rows: list[list[object]],
        cls: str | None = None,
        align: dict[object, str] | None = None,
    ) -> HTML:
        alignment = align or {}
        head = "".join(
            _tag("th", name, align=alignment.get(index, alignment.get(str(name), "left")))
            for index, name in enumerate(headers)
        )
        body = "".join(
            "<tr>"
            + "".join(
                _tag(
                    "td",
                    value,
                    align=alignment.get(
                        index,
                        alignment.get(str(headers[index]) if index < len(headers) else "", "left"),
                    ),
                )
                for index, value in enumerate(row)
            )
            + "</tr>"
            for row in rows
        )
        self._parts.append(_tag("table", raw(f"<tr>{head}</tr>{body}"), cls=cls))
        return self

    def code(self, text: object, lang: str | None = None) -> HTML:
        cls = f"language-{lang}" if lang else None
        self._parts.append(_tag("pre", text, cls=cls))
        return self

    def quote(self, text: object, cls: str | None = None) -> HTML:
        self._parts.append(_tag("blockquote", text, cls=cls))
        return self

    def hr(self) -> HTML:
        self._parts.append("<hr>")
        return self

    def br(self) -> HTML:
        self._parts.append("<br>")
        return self

    def img(self, alt: str, width: int | None = None) -> HTML:
        self._parts.append(_tag("img", "", alt=alt, width=width))
        return self

    def link(self, label: object, url: str, cls: str | None = None) -> HTML:
        self._parts.append(_tag("p", raw(link(label, url, cls))))
        return self
