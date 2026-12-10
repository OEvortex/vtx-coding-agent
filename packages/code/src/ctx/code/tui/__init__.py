"""vx's own terminal UI: the agent transcript and session chrome for ctx-agent.

The product-neutral toolkit — raw input, widths, the diffing canvas, vx
themes and the markdown/HTML/LaTeX/image renderers — lives in :mod:`ctx.term`.
This package builds vx's own UI on that skeleton: transcript blocks, the
composer footer, the sidebar, the job drawer, the swarm board, the splash and
usage views, the transcript viewport, and the theme bridge that teaches
``ctx.term`` about ctx's own theme registry.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from ctx.term import theme as _theme


def _lookup_colors(theme_id: str) -> dict[str, Any] | None:
    """Return a ctx theme's ``colors`` mapping for :mod:`ctx.term.theme`."""
    try:
        from ctx.core.themes import get_theme
    except Exception:  # noqa: BLE001
        return None
    try:
        colors = get_theme(theme_id).model_dump().get("colors") or {}
    except Exception:  # noqa: BLE001
        return None
    return colors or None


def _list_themes() -> Iterable[tuple[str, str]]:
    """Return ctx's theme ``(id, label)`` pairs for the ``/themes`` picker."""
    try:
        from ctx.core.themes import get_theme_options
    except Exception:  # noqa: BLE001
        return []
    try:
        return list(get_theme_options())
    except Exception:  # noqa: BLE001
        return []


# Bridge ctx's theme registry into the toolkit without the toolkit importing it.
_theme.set_theme_source(_lookup_colors, _list_themes)
