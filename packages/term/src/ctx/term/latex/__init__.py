"""LaTeX math rendering for the vx TUI.

Public surface
--------------
``render`` converts math in a block of text to terminal rows, like
``markdown.render``. ``preprocess_latex`` is the string-in/string-out form:
it converts ``$...$`` / ``\\(...\\)`` / ``$$...$$`` / ``\\[...\\]`` math in a
block of markdown to Unicode (or ASCII), leaving fenced code untouched.
Display blocks that contain a matrix, cases, aligned environment or stacked
radical (``\\sqrt``) are laid out as a real grid by
:func:`ctx.term.latex.display.render_display`; inline radicals stay compact.
"""

from __future__ import annotations

import re

from .ascii import _ascii_fallback, _unicode_enabled
from .convert import _convert_math
from .display import DISPLAY_BREAK, render_display
from .environments import (
    _UNKNOWN_ENV_RE,
    _convert_arrays,
    _convert_cases,
    _generic_envs,
    _convert_matrices,
    _text_envs,
)
from .symbols import _WRAP_PLAIN
from .tex import _balanced_groups

__all__ = ["DISPLAY_BREAK", "preprocess_latex", "render", "render_display"]

_DISPLAY_DOLLAR_RE = re.compile(r"(?<!\\)\$\$(.+?)\$\$", re.DOTALL)
_DISPLAY_BRACKET_RE = re.compile(r"\\\[(.+?)\\\]", re.DOTALL)
_INLINE_PAREN_RE = re.compile(r"\\\((.+?)\\\)", re.DOTALL)
_FENCE_OPEN_RE = re.compile(r"(?m)^ {0,3}(`{3,}|~{3,})")
#: Inline code spans shield their content from math conversion. Content may
#: contain single newlines but not a blank line (which ends the paragraph).
_CODE_SPAN_RE = re.compile(r"(`+)(?:(?!\n[ \t\r]*\n).)+?\1", re.DOTALL)
_CODE_TOKEN_RE = re.compile(r"\x00vxcs(\d+)\x00")
#: A body tempered against a nested ``\begin{`` so the *innermost* matrix
#: matches first; ``_convert_matrices`` loops, letting the outer env see the
#: already-converted inner one. A plain ``.*?`` stops at the first
#: ``\end{pmatrix}`` and mangles same-name nesting.

#: ``\text{...}``-family command followed by its braced argument. Used to
#: find text-like groups whose *inner* ``$...$`` math must be converted before
#: the outer inline pass runs.
_TEXT_CMD_RE = re.compile(r"\\([A-Za-z]+)\s*\{")


def _fence_spans(text: str) -> list[tuple[int, int]]:
    """(start, end) spans of fenced code blocks.

    A closing fence uses the same marker char, is at least as long as the
    opener, and sits alone on its line (up to 3 leading spaces). An unclosed
    opener runs to end of text.
    """
    spans = []
    pos = 0
    while (m := _FENCE_OPEN_RE.search(text, pos)) is not None:
        marker = m.group(1)
        close_re = re.compile(rf"(?m)^ {{0,3}}{re.escape(marker[0])}{{{len(marker)},}}[ \t]*\r?$")
        c = close_re.search(text, m.end())
        end = c.end() if c else len(text)
        spans.append((m.start(), end))
        pos = end
    return spans


def _inline_dollar(text: str) -> str:
    """Convert ``$...$`` spans, with the same matches ``_INLINE_DOLLAR_RE`` gives.

    The regex is quadratic on a line full of unmatched ``$`` (prices, shell
    variables): every candidate opener lazily rescans the rest of the line for
    a closer that never satisfies the lookarounds, and a long reply full of
    them took hundreds of milliseconds per render -- on the TUI's event loop,
    at 60 fps, that is a frozen transcript while the SDK streams fine into
    its socket buffer. Eligible closers do not depend on the opener, so once
    an opener has scanned to the end of its line and found none, no later
    opener on that line can pair either: the scan is linear.
    """
    out: list[str] = []
    start = 0
    pos = 0
    n = len(text)
    while True:
        j = text.find("$", pos)
        if j == -1:
            break
        # Opener: (?<!\$)(?<!\\)\$(?=\S)
        if j > 0 and text[j - 1] in "$\\":
            pos = j + 1
            continue
        if j + 1 >= n or text[j + 1].isspace():
            pos = j + 1
            continue
        line_end = text.find("\n", j)
        if line_end == -1:
            line_end = n
        # Closer: the first later ``$`` whose preceding char is not whitespace
        # or a backslash, not followed by ``$``, and on the opener's line
        # (the regex body cannot cross a newline).
        closer = -1
        k = text.find("$", j + 2)
        while k != -1 and k < line_end:
            prev = text[k - 1]
            if not prev.isspace() and prev != "\\" and (k + 1 >= n or text[k + 1] != "$"):
                closer = k
                break
            k = text.find("$", k + 1)
        if closer == -1:
            pos = line_end
            continue
        out.append(text[start:j])
        out.append(_convert_math(text[j + 1 : closer]))
        start = closer + 1
        pos = closer + 1
    if not out:
        return text
    out.append(text[start:])
    return "".join(out)


def _text_math(part: str) -> str:
    """Convert math *inside* text-like commands before the outer pass.

    ``$\\text{if $x>0$}$`` would otherwise let the inline-dollar regex stop at
    the inner closing ``$`` and mangle the span. Rewriting ``$...$`` /
    ``\\(...\\)`` inside ``\\text{...}``-family groups first keeps the outer
    span intact; groups without math delimiters pass through unchanged.
    """
    out: list[str] = []
    i = 0
    n = len(part)
    while i < n:
        m = _TEXT_CMD_RE.search(part, i)
        if m is None:
            out.append(part[i:])
            break
        grp = _balanced_groups(part, m.end() - 1) if m.group(1) in _WRAP_PLAIN else None
        if grp is None:
            out.append(part[i : m.end()])
            i = m.end()
            continue
        inner, end = grp
        inner = _text_math(inner)
        inner = _inline_dollar(inner)
        inner = _INLINE_PAREN_RE.sub(lambda mm: _convert_math(mm.group(1)), inner)
        out.append(part[i : m.end()])
        out.append(inner)
        out.append("}")
        i = end
    return "".join(out)


def preprocess_latex(text: str, unicode: bool | None = None) -> str:
    r"""Convert LaTeX math delimiters in *text* to Unicode, leaving code fences untouched.

    Handles inline ``$...$``, ``\(...\)``, display ``$$...$$``, and ``\[...\]``.
    Math inside fenced code blocks (`` ``` ``) is preserved verbatim.

    Args:
        unicode: If True, convert to Unicode (default behavior). If False, convert to
            ASCII approximations. If None, auto-detect from environment.
    """
    effective_unicode = _unicode_enabled(unicode)

    if "$" not in text and "\\(" not in text and "\\[" not in text and "\\begin{" not in text:
        return text

    def _display_body(body: str) -> str:
        # Only Unicode terminals get the 2D grid: its bracket pieces have no
        # ASCII form, so a limited terminal keeps the compact linear output.
        lines = render_display(body) if effective_unicode else None
        if lines:
            return "\n\n" + DISPLAY_BREAK.join(lines) + "\n\n"
        return "\n\n" + _convert_math(body) + "\n\n"

    def _process_part(part: str) -> str:
        # Code spans are literal: stash them so `$...$` / `\(...\)` inside
        # backticks is not converted. Restored after all math processing.
        code_spans: list[str] = []

        def _stash(m: re.Match) -> str:
            code_spans.append(m.group(0))
            return f"\x00vxcs{len(code_spans) - 1}\x00"

        part = _CODE_SPAN_RE.sub(_stash, part)
        # Display blocks first: a matrix / cases / aligned body is laid out as a
        # real grid here, before the linear env converters could flatten it.
        if "$$" in part:
            part = _DISPLAY_DOLLAR_RE.sub(lambda m: _display_body(m.group(1)), part)
        if "\\[" in part:
            part = _DISPLAY_BRACKET_RE.sub(lambda m: _display_body(m.group(1)), part)
        if "\\begin{" in part:
            # Bare environments (e.g. \begin{matrix}...\end{matrix}) convert too.
            part = _convert_arrays(_convert_cases(_convert_matrices(part)))
            # Bare display-math envs (equation/align/...) and text envs outside
            # math delimiters convert as well.
            part = _generic_envs(part)
            part = _text_envs(part)
            # Unknown envs (figure/table/verbatim/...) lose tags, keep body.
            prev = None
            while prev != part:
                prev = part
                part = _UNKNOWN_ENV_RE.sub(r"\2", part)
        if "$" in part or "\\(" in part:
            # Math nested inside \text{...}-style groups is converted first so
            # the inline pass below sees one clean outer span.
            part = _text_math(part)
        if "$" in part:
            part = _inline_dollar(part)
        if "\\(" in part:
            part = _INLINE_PAREN_RE.sub(lambda m: _convert_math(m.group(1)), part)
        result = part
        if not effective_unicode:
            result = _ascii_fallback(result)
        if code_spans:
            result = _CODE_TOKEN_RE.sub(
                lambda m: (
                    code_spans[int(m.group(1))]
                    if int(m.group(1)) < len(code_spans)
                    else m.group(0)
                ),
                result,
            )
        return result

    spans = _fence_spans(text)
    if not spans:
        return _process_part(text)
    out = []
    pos = 0
    for start, end in spans:
        out.append(_process_part(text[pos:start]))
        out.append(text[start:end])
        pos = end
    out.append(_process_part(text[pos:]))
    return "".join(out)


def render(text: str, cols: int | None = None, *, unicode: bool | None = None) -> list[str]:
    """Render the math in ``text`` to terminal rows, like ``markdown.render``.

    ``cols`` wraps plain (non-display) lines word-wise; display grids are
    emitted row by row and never wrapped. ``cols=None`` leaves lines as-is.
    Blank rows framing a display block are trimmed, matching
    ``markdown.render``. For the string form, use :func:`preprocess_latex`.
    """
    from ctx.term import ansi

    out = preprocess_latex(text, unicode=unicode)
    rows: list[str] = []
    for line in out.split("\n"):
        if DISPLAY_BREAK in line:
            rows.extend(line.split(DISPLAY_BREAK))
        elif cols is None:
            rows.append(line)
        else:
            rows.extend(ansi.wrap(line, cols) or [""])
    while rows and not rows[0].strip():
        rows.pop(0)
    while rows and not rows[-1].strip():
        rows.pop()
    return rows
