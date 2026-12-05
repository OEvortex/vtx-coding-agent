"""ChatGPT-style multi-line layout for *display* math.

Inline math stays compact and linear (``a/b``, ``x²``). A **display** block
(``$$...$$`` or ``\\[...\\]``) is instead laid out as a real grid when it holds a
structure that reads badly on one line:

* matrices / arrays — one terminal row per matrix row, columns padded to a
  shared width and wrapped in the environment's own bracket shape;
* ``cases`` — an expression/condition table behind a left brace;
* ``aligned``/``align``/``split``/``eqnarray`` — rows aligned on their ``&``;
* radicals — ``\\sqrt{...}`` / ``\\sqrt[n]{...}`` drawn with a vinculum over
  the radicand (inline ``$\\sqrt{x}$`` stays the compact ``√(x)`` form).

:func:`render_display` returns the grid lines, or ``None`` when the block is
better rendered inline (a lone fraction, a sum, prose, ...).

Rows of one grid are joined by :data:`DISPLAY_BREAK`; ``markdown.render`` turns
that sentinel into a hard line break so the grid keeps its shape instead of
being reflowed into a paragraph.
"""

from __future__ import annotations

import re

from ctx.term import ansi

from .boxes import Box, _centre, binomial_box, frac_box, hbox, sqrt_box, text_box
from .convert import _convert_math_impl, _root_prefix
from .symbols import (
    ANSI_ITALIC,
    ANSI_RESET,
    ARROW_CHARS,
    GREEK_CHARS,
    OPERATOR_CHARS,
    RELATION_CHARS,
    SYMBOL_STYLE,
)
from .tex import _ROW_SEP_RE, _balanced_groups, _read_bracket

#: Joins the rows of one display grid. Never survives into rendered output.
DISPLAY_BREAK = "\x00mathbr\x00"

__all__ = ["DISPLAY_BREAK", "render_display"]

#: ``\begin{env}`` body ``\end{env}`` covering the whole block, any env name.
_FULL_ENV_RE = re.compile(r"^\s*\\begin\{([A-Za-z*]+)\}(.*?)\\end\{\1\}\s*$", re.DOTALL)

#: ``... & ...`` cell split on the first alignment tab (one level of braces safe).
_ALIGN_SPLIT_RE = re.compile(r"(?<!\\)&", re.UNICODE)

#: Leading ``[pos]`` / ``{cols}`` / ``{n}`` arguments some environments take.
_ENV_ARGS_RE = re.compile(r"^(?:\s*\[[^\]]*\])?(?:\s*\{[^{}]*\})?")

MATRIX_ENVS = {"matrix", "pmatrix", "bmatrix", "Bmatrix", "vmatrix", "Vmatrix", "smallmatrix"}
ARRAY_ENVS = {"array", "tabular", "longtable"}
CASES_ENVS = {"cases", "dcases", "rcases", "scases", "lcases"}
ALIGNED_ENVS = {
    "aligned",
    "align",
    "align*",
    "alignedat",
    "split",
    "eqnarray",
    "eqnarray*",
    "flalign",
    "flalign*",
    "gather",
    "gather*",
    "gathered",
}

#: Bracket shapes: top-left, mid-left, low-left, top-right, mid-right, low-right.
_BRACKET_PIECES = {
    "pmatrix": ("⎛", "⎜", "⎝", "⎞", "⎟", "⎠"),
    "bmatrix": ("⎡", "⎢", "⎣", "⎤", "⎥", "⎦"),
    "Bmatrix": ("⎧", "⎨", "⎩", "⎫", "⎬", "⎭"),
    "vmatrix": ("│", "│", "│", "│", "│", "│"),
    "Vmatrix": ("‖", "‖", "‖", "‖", "‖", "‖"),
    "matrix": ("", "", "", "", "", ""),
    "smallmatrix": ("⎛", "⎜", "⎝", "⎞", "⎟", "⎠"),
}
_FRAC_NAMES = {"frac", "dfrac", "tfrac", "cfrac", "sfrac", "nicefrac"}
_BINOM_NAMES = {"binom", "dbinom", "tbinom"}

#: Operators whose ``_{...}``/``^{...}`` limits stack above/below in display
#: style (KaTeX ``\sum``-family and ``\lim``-family).
_LIMIT_OPS = {
    "sum",
    "prod",
    "coprod",
    "bigcap",
    "bigcup",
    "bigoplus",
    "bigotimes",
    "lim",
    "liminf",
    "limsup",
    "sup",
    "inf",
    "max",
    "min",
    "arg",
    "det",
    "gcd",
    "Pr",
}

_SINGLE_BRACKET = {
    "pmatrix": ("(", ")"),
    "bmatrix": ("[", "]"),
    "Bmatrix": ("{", "}"),
    "vmatrix": ("│", "│"),
    "Vmatrix": ("‖", "‖"),
    "matrix": ("", ""),
    "smallmatrix": ("(", ")"),
}

#: Columns are padded with non-breaking spaces so markdown's whitespace
#: collapsing (``ansi.wrap`` squashes runs of ordinary spaces) cannot destroy
#: the alignment. NBSP is width-1 and survives wrapping.
_NBSP = "\u00a0"

# KaTeX-inspired terminal styling: operators bold, Greek/identifiers italic.
_BOLD = ansi.BOLD
_ITALIC = ansi.ITALIC
_RESET = ansi.RESET

# Greek letters (Unicode) that KaTeX renders italic in math mode.
_GREEK_RE = re.compile(r"[α-ωΑ-Ωϑϕϖϱςϰϝ϶ℵℶℷℸ∂∇]")

# Large operators / named function-like operators to bold.
_OP_BOLD_RE = re.compile(
    r"(?<![A-Za-z0-9_])"
    r"(liminf|limsup|argmax|argmin|sup|inf|max|min|arg|det|gcd|lim|Pr|sin|cos|tan|sec|csc|cot|"
    r"sinh|cosh|tanh|log|ln|exp|mod)"
    r"(?![A-Za-z0-9_])"
)

# Single-char big operators to bold.
_BIG_OP_CHARS = set("∑∏∐∫∬∭∮⋂⋃⨆⋁⋀⨄⨀⨁⨂")

_GREEK_SET = GREEK_CHARS
_OPERATOR_SET = OPERATOR_CHARS
_RELATION_SET = RELATION_CHARS
_ARROW_SET = ARROW_CHARS


def _vlen(text: str) -> int:
    return ansi.width(text)


def _pad(text: str, width: int) -> str:
    return text + _NBSP * max(0, width - _vlen(text))


def _style_math(text: str) -> str:
    """Apply KaTeX-inspired ANSI styling to a rendered math string.

    - Greek letters and math identifier chars: italic
    - Named operators and big operator symbols: bold
    Styling is additive and preserves visible width (SGR only). If the text
    already contains SGR escapes, leave it unchanged to avoid double-styling.
    """
    if not text or "\x1b" in text:
        return text

    # Bold big operator symbols first (single pass over chars).
    out: list[str] = []
    for ch in text:
        if ch in _BIG_OP_CHARS:
            out.append(f"{_BOLD}{ch}{_RESET}")
        else:
            out.append(ch)
    text = "".join(out)

    # Bold named operators.
    text = _OP_BOLD_RE.sub(lambda m: f"{_BOLD}{m.group(0)}{_RESET}", text)

    # Italicize Greek letters. Avoid double-wrapping inside existing escapes.
    parts: list[str] = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == "\x1b":
            m = re.match(r"\x1b\[[0-9;]*m", text[i:])
            if m:
                parts.append(m.group(0))
                i += m.end()
                continue
        if ch in _GREEK_SET or _GREEK_RE.match(ch):
            style = SYMBOL_STYLE.get(ch, ANSI_ITALIC)
            parts.append(f"{style}{ch}{ANSI_RESET}")
        else:
            parts.append(ch)
        i += 1
    return "".join(parts)


def _style_lines(lines: list[str] | None) -> list[str] | None:
    if lines is None:
        return None
    return [_style_math(line) for line in lines]


def _split_rows(body: str) -> list[str]:
    return [row for row in _ROW_SEP_RE.split(body) if row.strip()]


def _cell(text: str) -> str:
    return _convert_math_impl(text.strip()).strip()


def _columns(rows: list[list[str]]) -> list[int]:
    count = max((len(row) for row in rows), default=0)
    widths = [0] * count
    for row in rows:
        for i, cell in enumerate(row):
            widths[i] = max(widths[i], _vlen(cell))
    return widths


def _bracket_columns(env: str, nrows: int) -> list[tuple[str, str]]:
    if nrows <= 1:
        left, right = _SINGLE_BRACKET.get(env, ("", ""))
        return [(left, right)]
    tl, ml, bl, tr, mr, br = _BRACKET_PIECES.get(env, ("", "", "", "", "", ""))
    cols = []
    for index in range(nrows):
        if index == 0:
            cols.append((tl, tr))
        elif index == nrows - 1:
            cols.append((bl, br))
        else:
            cols.append((ml, mr))
    return cols


def _render_matrix(env: str, body: str) -> list[str] | None:
    rows = [[_cell(c) for c in row.split("&")] for row in _split_rows(body)]
    if not rows:
        return None
    widths = _columns(rows)
    brackets = _bracket_columns(env, len(rows))
    out = []
    for (left, right), row in zip(brackets, rows, strict=False):
        cells = [_pad(cell, widths[i]) for i, cell in enumerate(row)]
        content = (_NBSP * 2).join(cells).rstrip(_NBSP + " ")
        line = f"{left}{content}{right}" if left or right else content
        out.append(line)
    return out


def _render_cases(env: str, body: str) -> list[str] | None:
    rows = []
    for row in _split_rows(body):
        parts = row.split("&", 1)
        rows.append([_cell(p) for p in parts])
    if not rows:
        return None
    two_col = any(len(row) == 2 for row in rows)
    if two_col:
        exprs = [row[0] for row in rows]
        conds = [row[1] if len(row) > 1 else "" for row in rows]
        expr_w = max(_vlen(e) for e in exprs)
        cond_w = max((_vlen(c) for c in conds), default=0)
        body_lines = [
            f"{_pad(e, expr_w)}{_NBSP * 2}{_pad(c, cond_w)}".rstrip(_NBSP + " ")
            for e, c in zip(exprs, conds, strict=False)
        ]
    else:
        body_lines = [row[0] for row in rows]

    brace = "l" if env == "lcases" else "r" if env == "rcases" else "b"
    n = len(body_lines)
    left_marks = _brace_marks(n) if brace in ("l", "b") else [""] * n
    out = []
    for i, line in enumerate(body_lines):
        lmark = left_marks[i]
        rmark = _brace_marks(n)[i] if brace == "r" else ""
        out.append((f"{lmark} {line}" if lmark else line) + (f" {rmark}" if rmark else ""))
    return out


def _brace_marks(n: int) -> list[str]:
    if n <= 1:
        return ["{"]
    marks = ["⎧"] + ["⎨"] * (n - 2) + ["⎩"]
    return marks if n >= 2 else ["⎧"]


def _render_aligned(body: str) -> list[str] | None:
    raw_rows = _split_rows(body)
    if not raw_rows:
        return None
    split_rows = [_ALIGN_SPLIT_RE.split(row, 1) for row in raw_rows]
    has_tabs = any(len(parts) == 2 for parts in split_rows)
    if not has_tabs:
        return [_cell(row) for row in raw_rows]
    lefts = [_cell(parts[0]) for parts in split_rows]
    rights = [_cell(parts[1]) if len(parts) == 2 else "" for parts in split_rows]
    left_w = max((_vlen(x) for x in lefts), default=0)
    out = []
    for left, right in zip(lefts, rights, strict=False):
        line = f"{_pad(left, left_w)}{_NBSP}{right}".rstrip(_NBSP + " ")
        out.append(line or left)
    return out


def _expression_box(tex: str) -> Box:
    """Typeset an expression as a baseline-aligned row of 2D boxes.

    Top-level ``\\frac``/``\\binom`` (depth 0) are stacked, and ``\\sqrt``
    draws its vinculum over a radicand box — a fraction inside a radical
    therefore stacks inside it. A fraction nested inside a script stays
    linear, where a stack would break the one-row contract of its container.
    ``\\sum``-style limits stack only
    when the operator is the *last* atom of the expression — mid-expression
    limits stay inline (``∑ᵢ₌₁ⁿ``) so surrounding text keeps one baseline.
    """
    pieces: list[Box] = []
    buf: list[str] = []
    depth = 0
    i = 0
    n = len(tex)

    def flush() -> None:
        box = _text_run("".join(buf))
        buf.clear()
        if box is not None:
            pieces.append(box)

    while i < n:
        ch = tex[i]
        if ch == "{":
            depth += 1
            buf.append(ch)
            i += 1
            continue
        if ch == "}":
            depth = max(0, depth - 1)
            buf.append(ch)
            i += 1
            continue
        if depth == 0 and ch == "\\":
            j = i + 1
            while j < n and tex[j].isalpha():
                j += 1
            name = tex[i + 1 : j]
            if name in _FRAC_NAMES or name in _BINOM_NAMES:
                parsed = _read_two_args(tex, j)
                if parsed is not None:
                    num, den, end = parsed
                    flush()
                    num_box = _expression_box(num)
                    den_box = _expression_box(den)
                    if name in _FRAC_NAMES:
                        pieces.append(frac_box(num_box, den_box))
                    else:
                        pieces.append(binomial_box(num_box, den_box))
                    i = end
                    continue
            if name == "sqrt":
                k = j
                while k < n and tex[k] in " \t\n":
                    k += 1
                root: str | None = None
                if k < n and tex[k] == "[":
                    bracket = _read_bracket(tex, k)
                    if bracket is not None:
                        root, k = bracket
                        while k < n and tex[k] in " \t\n":
                            k += 1
                arg = _read_arg(tex, k)
                if arg is not None:
                    radicand, end = arg
                    flush()
                    # The index sits in the notch as plain text: strip any
                    # SGR the superscript fallback may have added, which
                    # would inflate the box width measured in characters.
                    index = (
                        re.sub(r"\x1b\[[0-9;]*m", "", _root_prefix(_convert_math_impl(root)))
                        if root is not None
                        else ""
                    )
                    pieces.append(sqrt_box(_expression_box(radicand), index))
                    i = end
                    continue
            if name in _LIMIT_OPS:
                scripts = _read_scripts(tex, j)
                if scripts is not None and not tex[scripts[2] :].strip():
                    sub, sup, end = scripts
                    flush()
                    pieces.append(_op_limits_box(name, sub, sup))
                    i = end
                    continue
        buf.append(ch)
        i += 1
    flush()
    return hbox(pieces)


def _text_run(run: str) -> Box | None:
    if not run:
        return None
    lead = run[:1].isspace()
    tail = run[-1:].isspace()
    text = _convert_math_impl(run).strip()
    if not text:
        return text_box(_NBSP) if run else None
    # Boundary spaces become NBSP so they survive markdown's space collapsing.
    if lead:
        text = _NBSP + text
    if tail:
        text = text + _NBSP
    return text_box(text)


def _read_arg(tex: str, i: int) -> tuple[str, int] | None:
    """One TeX argument: a ``{...}`` group, a ``\\cmd`` token, or a single char."""
    j = i
    while j < len(tex) and tex[j] in " \t\n":
        j += 1
    if j >= len(tex):
        return None
    if tex[j] == "{":
        grp = _balanced_groups(tex, j)
        return None if grp is None else (grp[0], grp[1])
    if tex[j] == "\\":
        k = j + 1
        while k < len(tex) and tex[k].isalpha():
            k += 1
        if k == j + 1:
            k = j + 2  # control symbol like \\, or \%
        return tex[j:k], min(k, len(tex))
    return tex[j], j + 1


def _read_two_args(tex: str, i: int) -> tuple[str, str, int] | None:
    args: list[str] = []
    j = i
    for _ in range(2):
        arg = _read_arg(tex, j)
        if arg is None:
            return None
        args.append(arg[0])
        j = arg[1]
    return args[0], args[1], j


def _read_scripts(tex: str, i: int) -> tuple[str | None, str | None, int] | None:
    """``_{...}``/``^{...}`` pairs after an operator; either order, up to two."""
    sub: str | None = None
    sup: str | None = None
    j = i
    for _ in range(2):
        k = j
        while k < len(tex) and tex[k] in " \t\n":
            k += 1
        if k >= len(tex) or tex[k] not in "_^":
            break
        arg = _read_arg(tex, k + 1)
        if arg is None:
            break
        if tex[k] == "_":
            sub = arg[0]
        else:
            sup = arg[0]
        j = arg[1]
    if sub is None and sup is None:
        return None
    return sub, sup, j


def _op_limits_box(name: str, sub: str | None, sup: str | None) -> Box:
    """Operator with its limits stacked above/below, operator on the baseline."""
    sym = _convert_math_impl("\\" + name).strip() or name
    sub_box = _expression_box(sub) if sub else None
    sup_box = _expression_box(sup) if sup else None
    width = max([_vlen(sym)] + [b.width for b in (sub_box, sup_box) if b is not None])
    top = sup_box.lines if sup_box else []
    bottom = sub_box.lines if sub_box else []
    lines = [_centre(line, width) for line in top]
    lines.append(_centre(sym, width))
    lines.extend(_centre(line, width) for line in bottom)
    return Box(lines, len(top))


def render_display(tex: str) -> list[str] | None:
    """Lay out one display-math body as grid lines, or ``None`` to render inline."""
    tex = tex.strip()
    lines = _render_env_block(tex)
    if lines is not None:
        return _style_lines(lines)
    # A label before the environment (``A = \begin{pmatrix}...``): keep the
    # label on the first row and hang the rest under it, as a paper would.
    start = tex.find("\\begin{")
    if start > 0:
        prefix = _cell(tex[:start])
        inner = _render_env_block(tex[start:])
        if prefix and inner:
            pad = _NBSP * (_vlen(prefix) + 1)
            return _style_lines(
                [f"{prefix}{_NBSP}{inner[0]}"] + [pad + line for line in inner[1:]]
            )
    # Otherwise typeset the expression with the 2D box engine. A single row
    # means nothing stacked, so fall back to the compact inline form.
    box = _expression_box(tex)
    if box.height > 1:
        return _style_lines([line.rstrip(_NBSP + " ") for line in box.lines])
    return None


def _render_env_block(tex: str) -> list[str] | None:
    match = _FULL_ENV_RE.match(tex)
    if not match:
        return None
    env, body = match.group(1), match.group(2)
    body = _ENV_ARGS_RE.sub("", body, count=1) if env in ARRAY_ENVS else body
    if env in MATRIX_ENVS:
        return _render_matrix(env, body)
    if env in CASES_ENVS:
        return _render_cases(env, body)
    if env in ALIGNED_ENVS:
        return _render_aligned(body)
    if env in ARRAY_ENVS:
        return _render_matrix("matrix", body)
    return None
