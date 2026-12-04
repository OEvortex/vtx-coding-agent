"""TeX environments (matrices, cases, arrays, aligned, text blocks).

The cell converter lives in :mod:`ctx.code.tui.latex.convert`; it is reached through a
late-bound proxy so this module can import cleanly while ``convert`` imports the
converters below.
"""

from __future__ import annotations

import re

from .tex import _ROW_SEP_RE


def _convert_math_impl(tex: str) -> str:
    """Late-bound proxy: ``convert`` imports this module, so bind the symbol at call time."""
    from . import convert

    return convert._convert_math_impl(tex)


_MATRIX_ENV_RE = re.compile(
    r"\\begin\{(pmatrix|bmatrix|Bmatrix|vmatrix|Vmatrix|matrix|smallmatrix)\}"
    r"(?:\[[lcr]+\])?((?:(?!\\begin\{).)*?)\\end\{\1\}",
    re.DOTALL,
)
_MATRIX_BRACKETS = {
    "pmatrix": ("(", ")"),
    "bmatrix": ("[", "]"),
    "Bmatrix": ("{", "}"),
    "vmatrix": ("|", "|"),
    "Vmatrix": ("‖", "‖"),
    "matrix": ("", ""),
    "smallmatrix": ("(", ")"),
}
_CASES_ENV_RE = re.compile(
    r"\\begin\{(cases|dcases|rcases|scases|lcases)\}(.*?)\\end\{\1\}", re.DOTALL
)
_ARRAY_ENV_RE = re.compile(
    r"\\begin\{(array|tabular|longtable)\}(?:\[[a-zA-Z]*\])?\{[^{}]*\}(.*?)\\end\{\1\}", re.DOTALL
)
_ANY_ENV_RE = re.compile(r"\\(begin|end)\{[^{}]*\}")
_UNKNOWN_ENV_RE = re.compile(
    r"\\begin\{([A-Za-z*]+)\}(?:\[[^\]]*\])?(?:\{[^{}]*\})?(.*?)\\end\{\1\}", re.DOTALL
)


def _strip_layout_directives(body: str) -> str:
    """Drop ``\\hline``/``\\cline{}``/``\\noalign{}`` rows without eating ``\\\\``.

    A row break is ``\\\\``; stripping ``\\noalign{...}`` with a leading
    backslash used to consume the second half of that break, gluing two rows
    into one. Protecting the double backslash first keeps the break intact.
    """
    sentinel = "\x00RS\x00"
    body = body.replace("\\\\", sentinel)
    body = re.sub(r"\\?(?:hline\b|cline\{[^{}]*\}|noalign\{(?:[^{}]|\{[^{}]*\})*\})", "", body)
    return body.replace(sentinel, "\\\\")


# One brace group, allowing one level of nesting (``{2}``, ``{*}``, ``{\text{x}}``).
_GROUP = r"\{(?:[^{}]|\{[^{}]*\})*\}"
_SPAN_CMD_RE = re.compile(r"\\(?:multicolumn|multirow)\d*" + _GROUP * 3)


def _strip_span_cmds(text: str) -> str:
    """Replace ``\\multicolumn{n}{a}{x}``/``\\multirow{n}{w}{x}`` with ``x``.

    ``\\multirow`` repeats its content on every spanned row in a linear
    rendering; there is no vertical merge in a single line, so keep it simple.
    """
    return _SPAN_CMD_RE.sub(lambda m: _last_group(m.group(0)), text)


def _last_group(s: str) -> str:
    """Return the content of the last balanced ``{...}`` group in *s*."""
    depth = 0
    start = -1
    for i in range(len(s) - 1, -1, -1):
        if s[i] == "}":
            depth += 1
        elif s[i] == "{":
            depth -= 1
            if depth == 0:
                start = i
                break
    if start < 0:
        return ""
    depth = 0
    for j in range(start, len(s)):
        if s[j] == "{":
            depth += 1
        elif s[j] == "}":
            depth -= 1
            if depth == 0:
                return s[start + 1 : j]
    return s[start + 1 :]


def _matrix_cells(body: str) -> list[list[str]]:
    """Split an env body into rows of raw cell strings.

    Rows split on ``\\\\``/``\\cr`` before ``&``, so a ``&`` inside a nested
    ``\\begin{...}`` env never leaks into the outer grid. Empty cells stay
    empty so column positions survive (``a &  & c`` keeps its middle gap).
    """
    body = _strip_layout_directives(body)
    body = _strip_span_cmds(body)
    rows = []
    for row in _ROW_SEP_RE.split(body):
        cells = [c.strip() for c in row.split("&")]
        if any(cells):
            rows.append(cells)
    return rows


def _matrix_rows(body: str) -> list[str]:
    """Convert each cell of a matrix/array body and join with KaTeX-ish separators."""
    rows = [", ".join(_convert_math_impl(c) for c in cells) for cells in _matrix_cells(body)]
    return rows


def _convert_matrices(tex: str) -> str:
    """Render ``\\begin{pmatrix}...\\end{pmatrix}``-style envs as bracketed rows.

    KaTeX-style inline form: cells comma-separated within a row, rows joined by
    ``; ``. The environment's own delimiters are preserved.
    """

    def repl(m: re.Match) -> str:
        env, body = m.group(1), m.group(2)
        left, right = _MATRIX_BRACKETS[env]
        rows = _matrix_rows(body)
        if not rows:
            return ""
        inner = "; ".join(rows)
        return f"{left}{inner}{right}" if (left or right) else inner

    prev = None
    while prev != tex:
        prev = tex
        tex = _MATRIX_ENV_RE.sub(repl, tex)
    return tex


def _convert_cases(tex: str) -> str:
    """Render ``\\begin{cases} expr & cond \\\\ ... \\end{cases}`` as ``{...}``.

    Inline form keeps a readable condition separator: ``expr | cond``.
    ``rcases``/``lcases`` keep their brace orientation.
    """

    def repl(m: re.Match) -> str:
        env, body = m.group(1), m.group(2)
        left, right = {"rcases": ("}", ""), "lcases": ("{", "")}.get(env, ("{", "}"))
        parts: list[str] = []
        for row in _ROW_SEP_RE.split(body):
            row = row.strip()
            if not row:
                continue
            if "&" in row:
                expr, cond = row.split("&", 1)
                expr = _convert_math_impl(expr.strip())
                cond = _convert_math_impl(cond.replace(r"\mid", "|").strip())
                if expr and cond:
                    parts.append(f"{expr} | {cond}")
                elif cond:
                    parts.append(f"| {cond}")
                else:
                    parts.append(expr)
            else:
                converted = _convert_math_impl(row)
                if converted:
                    parts.append(converted)
        return left + "; ".join(parts) + right if parts else ""

    return _CASES_ENV_RE.sub(repl, tex)


def _convert_arrays(tex: str) -> str:
    """Render ``\\begin{array}{cols}...\\end{array}`` like a bracket-less matrix."""

    def repl(m: re.Match) -> str:
        rows = _matrix_rows(m.group(2))
        return "[" + "; ".join(rows) + "]" if rows else ""

    return _ARRAY_ENV_RE.sub(repl, tex)


_GENERIC_ENV_RE = re.compile(
    r"\\begin\{(equation\*?|align\*?|aligned|gather\*?|gathered|multline\*?|split|flalign\*?|alignat\*?|alignedat|xalignat\*?|xxalignat\*?|eqnarray\*?|displaymath|math|subequations)\}"
    r"(?:\s*\[[^\]]*\])?(?:\s*\{\d+\}){0,2}"
    r"(.*?)"
    r"\\end\{\1\}",
    re.DOTALL,
)


def _convert_generic_environments(tex: str) -> str:
    """Render aligned/gather-like envs into compact inline rows.

    KaTeX-style aligned rows keep the relation/tab break as a single space so the
    alignment intent survives in the linear form: ``a &= b`` -> ``a = b``.
    """

    def repl(m: re.Match) -> str:
        body = m.group(2)
        rows = []
        for row in _ROW_SEP_RE.split(body.strip()):
            row = row.strip()
            if not row:
                continue
            row = re.sub(r"\\tag\*?\{[^{}]*\}", "", row)
            row = re.sub(r"\\label\{[^{}]*\}", "", row)
            row = re.sub(r"\\nonumber\b|\\notag\b", "", row)
            row = re.sub(r"\\(?:short)?intertext\{([^{}]*)\}", r"\1", row)
            row = re.sub(r"\\shove(?:left|right)\{([^{}]*)\}", r"\1", row)
            # Alignment tabs are semantic separators in KaTeX aligned blocks.
            row = re.sub(r"(?<!\\)&", " ", row)
            row = re.sub(r"[ \t]+", " ", row).strip()
            if row:
                rows.append(_convert_math_impl(row))
        return " ; ".join(rows)

    prev = None
    while prev != tex:
        prev = tex
        tex = _GENERIC_ENV_RE.sub(repl, tex)
    return tex


_THEOREM_ENV_RE = re.compile(
    r"\\begin\{(theorem|lemma|proposition|corollary|definition|remark|example|proof|axiom|conjecture|claim|assumption|notation|question|solution)\}(.*?)\\end\{\1\}",
    re.DOTALL,
)
_QUOTE_ENV_RE = re.compile(r"\\begin\{(quote|quotation|verse)\}(.*?)\\end\{\1\}", re.DOTALL)
_LIST_ENV_RE = re.compile(r"\\begin\{(itemize|enumerate|description)\}(.*?)\\end\{\1\}", re.DOTALL)


def _convert_text_environments(text: str) -> str:
    """Render text-mode environments (theorem-like, lists, quotes) readably."""

    def theorem_repl(m: re.Match) -> str:
        body = m.group(2).strip()
        label = m.group(1).capitalize()
        if m.group(1) == "proof":
            label = "Proof"
        return f"{label}. {body}" if body else label + "."

    def quote_repl(m: re.Match) -> str:
        body = m.group(2).strip("\n")
        return "\n".join("> " + line if line.strip() else ">" for line in body.split("\n"))

    def list_repl(m: re.Match) -> str:
        env, body = m.group(1), m.group(2)
        items = [it.strip() for it in re.split(r"\\item\b", body) if it.strip()]
        out = []
        for i, it in enumerate(items, 1):
            if env == "itemize":
                out.append("- " + it.replace("\n", "\n  "))
            elif env == "enumerate":
                out.append(f"{i}. " + it.replace("\n", "\n   "))
            else:  # description: \item[label] body
                lm = re.match(r"\[([^\]]+)\]\s*(.*)", it, re.DOTALL)
                if lm:
                    out.append(f"{lm.group(1)}: {lm.group(2).strip()}")
                else:
                    out.append("- " + it)
        return "\n" + "\n".join(out) + "\n"

    prev = None
    while prev != text:
        prev = text
        text = _THEOREM_ENV_RE.sub(theorem_repl, text)
        text = _QUOTE_ENV_RE.sub(quote_repl, text)
        text = _LIST_ENV_RE.sub(list_repl, text)
    return text
