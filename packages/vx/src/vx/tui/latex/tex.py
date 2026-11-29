"""Low-level TeX argument scanning shared by the converter and renderer.

KaTeX-styled parsing: command argument arities and tokenization follow KaTeX's
macro/primitive conventions closely enough for terminal math layout. The scanner
is intentionally small - it reads balanced groups, bracket options, and command
tokens without building a full AST.
"""

from __future__ import annotations

import re

# Row separator in matrices/alignments: \\ with optional [..] spacing, or \cr.
_ROW_SEP_RE = re.compile(r"\\\\(?:\[[^\]]*\])?|\\cr(?![A-Za-z])")


def _balanced_groups(s: str, start: int) -> tuple[str, int] | None:
    """Return ``(inner, end)`` for a braced group starting at *start*.

    Handles escaped braces (``\\{`` ``\\}``) like KaTeX's token scanner, so
    ``\\text{a \\{ b\\}}`` stays balanced.
    """
    if start >= len(s) or s[start] != "{":
        return None
    depth = 0
    i = start
    while i < len(s):
        ch = s[i]
        if ch == "\\" and i + 1 < len(s) and s[i + 1] in "{}":
            i += 2
            continue
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return s[start + 1 : i], i + 1
        i += 1
    return None


def _read_groups(s: str, i: int, n: int) -> tuple[list[str], int] | None:
    """Read *n* required braced arguments, skipping KaTeX-style whitespace."""
    args: list[str] = []
    j = i
    for _ in range(n):
        while j < len(s) and s[j] in " \t\n":
            j += 1
        if j >= len(s) or s[j] != "{":
            return None
        grp = _balanced_groups(s, j)
        if grp is None:
            return None
        args.append(grp[0])
        j = grp[1]
    return args, j


def _read_bracket(s: str, i: int) -> tuple[str, int] | None:
    """Read a ``[...]`` optional argument, respecting nested brackets."""
    if i >= len(s) or s[i] != "[":
        return None
    depth = 0
    j = i
    while j < len(s):
        ch = s[j]
        if ch == "\\" and j + 1 < len(s):
            j += 2
            continue
        if ch == "[":
            depth += 1
        elif ch == "]":
            depth -= 1
            if depth == 0:
                return s[i + 1 : j], j + 1
        j += 1
    return None


def _read_one(s: str, i: int) -> tuple[str, int] | None:
    while i < len(s) and s[i] in " \t\n":
        i += 1
    if i >= len(s):
        return None
    if s[i] == "{":
        grp = _balanced_groups(s, i)
        return (grp[0], grp[1]) if grp else None
    if s[i] == "\\" and i + 1 < len(s):
        j = i + 1
        while j < len(s) and s[j].isalpha():
            j += 1
        if j > i + 1:
            return s[i:j], j
        return s[i : i + 2], i + 2
    return s[i], i + 1


def _read_arg(text: str, i: int) -> tuple[str, int] | None:
    """Read one TeX argument at *i*: ``{...}`` group, ``\\cmd``, or single char."""
    while i < len(text) and text[i] in " \t\n":
        i += 1
    if i >= len(text):
        return None
    if text[i] == "{":
        grp = _balanced_groups(text, i)
        return (grp[0], grp[1]) if grp else None
    if text[i] == "\\" and i + 1 < len(text):
        j = i + 1
        while j < len(text) and text[j].isalpha():
            j += 1
        name_end = j
        # Consume following braced args for commands that take them
        # (e.g. \frac{a}{b} used as one \choose/\atop operand).
        if name_end > i + 1:
            cmd = text[i + 1 : name_end]
            k = name_end
            while k < len(text) and text[k] in " \t":
                k += 1
            if k < len(text) and text[k] == "{" and cmd in _ARG_COMMANDS | _TWO_ARG_COMMANDS:
                grp = _balanced_groups(text, k)
                if grp is not None:
                    end = grp[1]
                    if cmd in _TWO_ARG_COMMANDS:
                        m = end
                        while m < len(text) and text[m] in " \t":
                            m += 1
                        grp2 = _balanced_groups(text, m)
                        if grp2 is not None:
                            end = grp2[1]
                    return text[i:end], end
        return text[i:name_end], name_end
    # Single non-space char, or a lone \x escape like \% \& \{ \}
    if text[i] == "\\" and i + 1 < len(text):
        return text[i : i + 2], i + 2
    return text[i], i + 1


_TWO_ARG_COMMANDS = {
    "frac",
    "dfrac",
    "tfrac",
    "cfrac",
    "sfrac",
    "nicefrac",
    "binom",
    "dbinom",
    "tbinom",
    "choose",
    "pmod",
    "sqrt",
    "hat",
    "bar",
    "vec",
    "dot",
    "ddot",
    "dddot",
    "ddddot",
    "tilde",
    "widehat",
    "widetilde",
    "widecheck",
    "overline",
    "underline",
    "overbrace",
    "underbrace",
    "overrightarrow",
    "overleftarrow",
    "underrightarrow",
    "underleftarrow",
    "mathbf",
    "mathrm",
    "mathit",
    "mathsf",
    "mathtt",
    "mathbb",
    "mathcal",
    "mathfrak",
    "mathscr",
    "boldsymbol",
    "bm",
    "pmb",
    "emph",
    "text",
    "textrm",
    "textbf",
    "textit",
    "texttt",
    "textsf",
    "mbox",
    "operatorname",
    "mathop",
    "overset",
    "underset",
    "stackrel",
    "substack",
    "cancel",
    "bcancel",
    "xcancel",
    "sout",
    "boxed",
    "fbox",
    "phantom",
    "hphantom",
    "vphantom",
    "color",
    "textcolor",
    "mathcolor",
    "colorbox",
    "tag",
    "label",
    "ref",
    "eqref",
    "not",
    "bmod",
}

_ARG_COMMANDS = {
    "frac",
    "dfrac",
    "tfrac",
    "binom",
    "choose",
    "sqrt",
    "vec",
    "hat",
    "bar",
    "dot",
    "ddot",
    "tilde",
    "overline",
    "underline",
    "widehat",
    "widetilde",
    "overrightarrow",
    "overleftarrow",
    "overleftrightarrow",
    "text",
    "mathrm",
    "mathbf",
    "mathit",
    "mathsf",
    "mathtt",
    "operatorname",
    "textbf",
    "textit",
    "mathop",
    "buildrel",
    "pmod",
    "bmod",
}
