"""ASCII downgrade and KaTeX-style ANSI styling for terminal math.

Unicode terminals get KaTeX-inspired styling (italic Greek, bold operators/
relations/arrows) while limited terminals fall back to plain ASCII.
"""

from __future__ import annotations

import os
import re
import unicodedata

from .symbols import (
    _ASCII_REPL,
    _SUB_BASE,
    _SUB_RUN_RE,
    _SUPER_BASE,
    _SUPER_RUN_RE,
    ANSI_RESET,
    ARROW_CHARS,
    GREEK_CHARS,
    OPERATOR_CHARS,
    RELATION_CHARS,
    SYMBOL_STYLE,
)

# Chars _ASCII_REPL does not cover: display-grid delimiter pieces
# (display.py bracket shapes) and box-drawing rails (boxes.py _RULE, vmatrix).
_LOCAL_ASCII = {
    # stretchy delimiter pieces -> side-appropriate ASCII bracket
    "⎛": "(",
    "⎜": "|",
    "⎝": "(",
    "⎞": ")",
    "⎟": "|",
    "⎠": ")",
    "⎡": "[",
    "⎢": "|",
    "⎣": "[",
    "⎤": "]",
    "⎥": "|",
    "⎦": "]",
    "⎧": "{",
    "⎨": "|",
    "⎩": "{",
    "⎫": "}",
    "⎬": "|",
    "⎭": "}",
    "⎲": "-",
    "⎳": "-",  # summation top/bottom bars
    "⎴": "[",
    "⎵": "]",
    "⎶": "[]",
    "⎷": "v",  # square brackets, radical hook
    "⎮": "|",
    "⎯": "-",
    # box-drawing horizontals/verticals and junctions
    "─": "-",
    "━": "-",
    "│": "|",
    "┃": "|",
    "║": "||",
    "═": "=",
    "╎": "|",
    "╏": "|",
    "╴": "-",
    "╵": "|",
    "╶": "-",
    "╷": "|",
    "╸": "-",
    "╹": "|",
    "╺": "-",
    "╻": "|",
    "╼": "-",
    "╽": "|",
    "╾": "-",
    "╿": "|",
    "┌": "(",
    "┐": ")",
    "└": "(",
    "┘": ")",
    "├": "|",
    "┤": "|",
    "┬": "-",
    "┴": "-",
    "┼": "+",
    "╞": "|=",
    "╡": "=|",
    "╤": "=",
    "╧": "=",
    # misc math glyphs the symbol tables can emit but _ASCII_REPL lacks
    "ο": "o",
    "Ο": "O",
    "↽": "<-",
    "∢": "angle",
    "≇": "!~=",
    "≨": "<",
    "≩": ">",
    "≼": "<=",
    "≽": ">=",
    "≾": "<~",
    "≿": ">~",
    "⊟": "box-",
    "⋠": "!=",
    "⋡": "!=",
    "⪇": "!=",
    "⪈": "!=",
    "⫋": "subset!=",
    "⫌": "supset!=",
}
# Dedupe: _ASCII_REPL wins on conflicts.
_ASCII = {**_LOCAL_ASCII, **{k: v for k, v in _ASCII_REPL.items() if len(k) == 1}}
_ASCII_TABLE = {ord(k): v for k, v in _ASCII.items()}


def _unicode_enabled(unicode: bool | None) -> bool:
    if unicode is not None:
        return unicode
    env = os.environ.get("VX_LATEX_UNICODE")
    if env is not None:
        return env.lower() not in {"0", "false", "no", "ascii"}
    if os.environ.get("NO_UNICODE") or os.environ.get("ASCII_ONLY"):
        return False
    term = os.environ.get("TERM", "")
    return term != "dumb"


# Reverse maps are built lazily inside _ascii_fallback from SUPERSCRIPT/SUBSCRIPT.

_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")

# KaTeX-style roles from symbols.py: Greek italic, operators/relations/arrows bold.
_STYLED_CHARS = GREEK_CHARS | OPERATOR_CHARS | RELATION_CHARS | ARROW_CHARS


def _script_ascii(run: str, base: dict, mark: str) -> str:
    s = "".join(base[c] for c in run)
    return mark + s if len(s) == 1 else f"{mark}({s})"


def _ascii_fallback(text: str) -> str:
    """Downgrade Unicode math output to ASCII for limited terminals."""
    # Strip ANSI styling injected by other renderers; fallback must be plain.
    if "\x1b" in text:
        text = _ANSI_RE.sub("", text)
    # Group script runs so x^{n+1} -> x^(n+1), not x^n^+^1.
    text = _SUPER_RUN_RE.sub(lambda m: _script_ascii(m.group(0), _SUPER_BASE, "^"), text)
    text = _SUB_RUN_RE.sub(lambda m: _script_ascii(m.group(0), _SUB_BASE, "_"), text)
    # Map known symbols before NFKD so decomposable negations (∉, ≮, ...) survive.
    text = text.translate(_ASCII_TABLE)
    text = unicodedata.normalize("NFKD", text)
    combining = ((0x0300, 0x036F), (0x20D0, 0x20FF), (0xFE20, 0xFE2F), (0x1AB0, 0x1AFF))
    text = "".join(c for c in text if not any(lo <= ord(c) <= hi for lo, hi in combining))
    out = []
    for ch in text:
        if ord(ch) < 128:
            out.append(ch)
        elif ch in _ASCII:
            out.append(_ASCII[ch])
        else:
            name = unicodedata.name(ch, "")
            if "MATHEMATICAL" in name:
                tail = name.split()[-1]
                if len(tail) == 1 and tail.isalnum():
                    out.append(tail)
                    continue
                digits = {
                    "ZERO": "0",
                    "ONE": "1",
                    "TWO": "2",
                    "THREE": "3",
                    "FOUR": "4",
                    "FIVE": "5",
                    "SIX": "6",
                    "SEVEN": "7",
                    "EIGHT": "8",
                    "NINE": "9",
                }
                if tail in digits:
                    out.append(digits[tail])
                    continue
            decomp = unicodedata.normalize("NFKD", ch)
            decomp = "".join(c for c in decomp if not 0x0300 <= ord(c) <= 0x036F)
            if decomp and all(ord(c) < 128 for c in decomp):
                out.append(decomp)
            else:
                out.append("?")
    return "".join(out)


def _style_math(text: str) -> str:
    """Apply KaTeX-inspired ANSI styling to Unicode math output.

    Greek letters get italic; operators/relations/arrows get bold. Existing
    ANSI sequences are preserved. Plain ASCII and already-styled spans pass
    through.
    """
    if "\x1b" in text:
        parts = _ANSI_RE.split(text)
        escapes = _ANSI_RE.findall(text)
        styled = [_style_plain_segment(p) for p in parts]
        out: list[str] = []
        for i, seg in enumerate(styled):
            out.append(seg)
            if i < len(escapes):
                out.append(escapes[i])
        return "".join(out)
    return _style_plain_segment(text)


def _style_plain_segment(text: str) -> str:
    if not text:
        return text
    out: list[str] = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        style = SYMBOL_STYLE.get(ch)
        if style is not None and ch in _STYLED_CHARS:
            j = i
            while j < n and SYMBOL_STYLE.get(text[j]) == style and text[j] in _STYLED_CHARS:
                j += 1
            out.append(f"{style}{text[i:j]}{ANSI_RESET}")
            i = j
        else:
            out.append(ch)
            i += 1
    return "".join(out)
