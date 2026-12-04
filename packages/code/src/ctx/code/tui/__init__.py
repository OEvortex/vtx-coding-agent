"""vx's own terminal UI: the transcript, composer and panels for ctx-agent.

The product-neutral primitives — raw input, widths, the diffing canvas, fx
themes and the markdown/HTML/LaTeX/image renderers — live in :mod:`ctx.term`.
This package keeps the parts that are about *this* agent: transcript blocks,
the composer footer, the sidebar, the swarm board, and the theme bridge that
teaches ``ctx.term`` about ctx's own theme registry.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from ctx.term import theme as _theme


def _lookup_colors(theme_id: str) -> dict[str, Any] | None:
    """Return a ctx theme's ``colors`` mapping for :mod:`ctx.term.theme`."""
    try:
        from ctx.core.themes import get_theme
    except Exception:
        return None
    try:
        colors = get_theme(theme_id).model_dump().get("colors") or {}
    except Exception:
        return None
    return colors or None


def _list_themes() -> Iterable[tuple[str, str]]:
    """Return ctx's theme ``(id, label)`` pairs for the ``/themes`` picker."""
    try:
        from ctx.core.themes import get_theme_options
    except Exception:
        return []
    try:
        return list(get_theme_options())
    except Exception:
        return []


# Bridge ctx's theme registry into the toolkit without the toolkit importing it.
_theme.register_theme_source(_lookup_colors, _list_themes)
