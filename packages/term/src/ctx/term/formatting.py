"""Small formatting helpers for ctx.term, independent of any application."""

from __future__ import annotations

import re

_CODE_SPAN_RE = re.compile(r"(`+)(?!`)(.*?)(?<!`)\1(?!`)", re.S)
_EMPHASIS_RE = re.compile(r"[*_]+")


def format_tokens(n: int) -> str:
    """Compact token count on 1024-based units: ``940``, ``33.8k``, ``1.2M``."""
    for cutoff, unit in ((1 << 40, "T"), (1 << 30, "B"), (1 << 20, "M"), (1 << 10, "k")):
        if n >= cutoff:
            return f"{n / cutoff:.1f}".replace(".0", "") + unit
    return str(n)


def strip_markdown_for_collapsed_text(text: str) -> str:
    """Flatten one line of markdown down to the words it shows."""
    if "*" not in text and "_" not in text and "`" not in text:
        return text
    parts: list[str] = []
    pos = 0
    for match in _CODE_SPAN_RE.finditer(text):
        parts.append(_EMPHASIS_RE.sub("", text[pos : match.start()]))
        parts.append(match.group(2))
        pos = match.end()
    parts.append(_EMPHASIS_RE.sub("", text[pos:]))
    return "".join(parts)
