"""ANSI widths, wrapping and clipping for the vx TUI.

Ported from vx's ``display_width`` / ``assistant_wrap`` / ``row_text``
helpers. Only the pieces the UI needs live here; everything is stdlib.
"""

from __future__ import annotations

import os
import re
import unicodedata
from functools import lru_cache

from ctx.term import theme as _theme

RESET = "\x1b[0m"
BOLD = "\x1b[1m"
DIM_OFF = "\x1b[22m"
ITALIC = "\x1b[3m"
ITALIC_OFF = "\x1b[23m"
UNDERLINE = "\x1b[4m"
UNDERLINE_OFF = "\x1b[24m"

_ANSI_RE = re.compile(r"\x1b\[[0-9;:?]*[ -/]*[@-~]")
_OSC_RE = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")


# -- palette accessors -------------------------------------------------------


def _t():
    return _theme.current()


def style(name: str) -> str:
    """The escape slot ``name`` of the active theme."""
    return getattr(_t(), name)


def dim() -> str:
    return _t().dim_style


def tag() -> str:
    return _t().tag_style


# -- widths ------------------------------------------------------------------


def strip_ansi(text: str) -> str:
    return _ANSI_RE.sub("", _OSC_RE.sub("", text))


#: Cells a tab advances to, the terminal's default tab stop.
TAB_CELLS = 8

#: Code points that take no cell at all: joiners, zero-width spaces, the
#: byte-order mark and the keycap enclosing mark (``1`` + VS16 + U+20E3 is
#: two cells, not three). Counted as one, each one shifts the rest of the
#: row left.
_ZERO_WIDTH = frozenset({0x200B, 0x200C, 0x200D, 0x2060, 0x20E3, 0xFEFF})
#: Variation selectors: 15 asks for text presentation, 16 for emoji (2 cells).
_VS15 = 0xFE0E
_VS16 = 0xFE0F

#: Endings that mean a terminal may draw East-Asian-Ambiguous glyphs in two
#: cells. Every rule, separator and box-drawing character vx prints is one of
#: those, so getting this wrong doubles each of them and tears the frame.
_CJK_LANGUAGES = ("ja", "zh", "ko")
_AMBIGUOUS_ENV = "VX_AMBIGUOUS_WIDTH"


#: The measured answer, when a terminal has been asked directly (see
#: ``Terminal.probe_ambiguous_width``). None means "not measured".
_ambiguous_override: bool | None = None


def set_ambiguous_wide(wide: bool | None) -> None:
    """Pin the ambiguous-width policy; ``None`` goes back to detecting it."""
    global _ambiguous_override
    _ambiguous_override = wide
    char_width.cache_clear()


def ambiguous_is_pinned() -> bool:
    """Whether the policy is already decided, so no terminal probe is needed."""
    return _ambiguous_override is not None or bool(os.environ.get(_AMBIGUOUS_ENV, "").strip())


def ambiguous_wide() -> bool:
    """Whether this terminal draws ambiguous-width glyphs in two cells.

    A measurement beats ``VX_AMBIGUOUS_WIDTH=wide``/``narrow``, which beats the
    locale: a CJK ``LANG`` is the signal every other terminal tool uses, and its
    absence means narrow, which is what most terminals and nearly every
    phone/desktop emulator does.
    """
    if _ambiguous_override is not None:
        return _ambiguous_override
    override = os.environ.get(_AMBIGUOUS_ENV, "").strip().lower()
    if override in ("wide", "double", "2"):
        return True
    if override in ("narrow", "single", "1"):
        return False
    for name in ("LC_ALL", "LC_CTYPE", "LANG"):
        value = os.environ.get(name, "")
        if not value:
            continue
        return value.split(".")[0].split("_")[0].lower() in _CJK_LANGUAGES
    return False


@lru_cache(maxsize=4096)
def char_width(ch: str) -> int:
    """Cells one character takes: 0 (combining), 1, or 2 (wide)."""
    code = ord(ch)
    if code < 0xA1:
        # ASCII and its controls are always one cell, so plain rows skip the
        # table lookups below. The middle dot and multiplication sign live just
        # above that line and are ambiguous-width, which is why the fast path
        # cannot reach 0x0300.
        return 1
    if code in _ZERO_WIDTH or _VS15 <= code <= _VS16 or 0x1F3FB <= code <= 0x1F3FF:
        # Skin-tone modifiers ride on the previous glyph's cells.
        return 0
    if unicodedata.combining(ch):
        # Combining marks cluster onto the previous cell wherever they live.
        return 0
    east_asian = unicodedata.east_asian_width(ch)
    if east_asian in ("W", "F"):
        return 2
    if east_asian == "A" and ambiguous_wide():
        # ``·``, ``─``, ``│``, ``●``, ``→``: narrow by default, two cells in a
        # terminal set to ambiguous=double.
        return 2
    return 1


def width(text: str) -> int:
    """Visible cells of ``text`` ignoring SGR/OSC sequences."""
    plain = text if "\x1b" not in text else strip_ansi(text)
    if plain.isascii() and "\t" not in plain:
        # The overwhelmingly common row: no escapes, one cell per character.
        return len(plain)
    total = 0
    previous = 1
    joined = False
    for ch in plain:
        if ch == "\t":
            # A tab is not one cell: the terminal jumps to the next stop.
            total += TAB_CELLS - (total % TAB_CELLS)
            previous, joined = 1, False
            continue
        if ch == "\ufe0f":
            # Emoji presentation: the character before it becomes two cells.
            if previous == 1:
                total += 1
            previous, joined = 2, False
            continue
        if ch == "\u200d":
            # A joiner glues the next glyph onto this one: they share its cells.
            previous, joined = 1, True
            continue
        cells = 0 if joined else char_width(ch)
        joined = False
        total += cells
        if cells:
            previous = cells
    return total


def repeat(ch: str, cells: int) -> str:
    """``ch`` repeated to fill ``cells`` cells, not ``cells`` characters.

    A rule drawn as ``"─" * cols`` is twice the pane in a terminal that draws
    ambiguous glyphs wide; this is the one place that multiplication happens.
    """
    if cells <= 0 or not ch:
        return ""
    each = max(1, char_width(ch))
    count = cells // each
    return ch * count + " " * (cells - count * each)


visible_width = width


def clip(text: str, limit: int) -> str:
    """Keep at most ``limit`` cells of styled text, cutting on a unit boundary.

    The cut mirrors :func:`width` cell-for-cell (tabs, ZWJ sequences,
    VS16), and any hyperlink or SGR style still open at the cut is closed,
    so the discarded remainder cannot style whatever follows the clip.
    """
    if limit <= 0:
        return ""
    if "\x1b" not in text and "\t" not in text and text.isascii():
        return text if len(text) <= limit else text[:limit]
    if width(text) <= limit:
        # A row that already fits -- the common case when painting -- costs one
        # width scan instead of a per-unit walk.
        return text
    out: list[str] = []
    used = 0
    previous = 1
    joined = False
    in_link = False
    styled = False
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == "\x1b":
            m = _OSC_RE.match(text, i)
            if m:
                seq = m.group(0)
                out.append(seq)
                body = seq[2:-1] if seq.endswith("\x07") else seq[2:-2]
                if body.startswith("8;;"):
                    in_link = bool(body[3:])
                i = m.end()
                continue
            m = _ANSI_RE.match(text, i)
            if m:
                seq = m.group(0)
                out.append(seq)
                if seq.endswith("m"):
                    styled = seq != RESET
                i = m.end()
                continue
        if ch == "\t":
            cells = TAB_CELLS - (used % TAB_CELLS)
            next_previous, next_joined = 1, False
        elif ch == "\ufe0f":
            cells = 1 if previous == 1 else 0
            next_previous, next_joined = 2, False
        elif ch == "\u200d":
            cells = 0
            next_previous, next_joined = 1, True
        else:
            cells = 0 if joined else char_width(ch)
            next_previous = cells if cells else previous
            next_joined = False
        if used + cells > limit:
            break
        out.append(ch)
        used += cells
        previous, joined = next_previous, next_joined
        i += 1
    result = "".join(out)
    if in_link:
        result += "\x1b]8;;\x1b\\"
    if styled:
        result += RESET
    return result


def clip_ellipsis(text: str, limit: int) -> str:
    """vx's trailing ellipsis projection: ``abc…`` inside ``limit`` cells."""
    if limit <= 0:
        return ""
    if width(text) <= limit:
        return text
    if limit == 1:
        return "…"
    return clip(text, limit - 1) + "…"


REVERSE = "\x1b[7m"
REVERSE_OFF = "\x1b[27m"


def highlight_matches(text: str, spans: list[tuple[int, int]]) -> str:
    """Reverse-video plain-text character spans without losing the row's SGR.

    ``27`` turns *only* reverse video off, so a match inside a coloured/spinner
    row keeps its colours on both sides. Spans are (start, end) indices into
    the text with escapes removed; escapes are copied through untouched.
    """
    events: dict[int, list[str]] = {}
    for start, end in sorted(spans):
        if end <= start:
            continue
        events.setdefault(start, []).append(REVERSE)
        events.setdefault(end, []).append(REVERSE_OFF)
    if not events:
        return text

    out: list[str] = []
    plain_i = 0
    i = 0
    for code in events.get(0, ()):
        out.append(code)
    while i < len(text):
        if text[i] == "\x1b":
            match = _ANSI_RE.match(text, i) or _OSC_RE.match(text, i)
            if match:
                out.append(match.group(0))
                i = match.end()
                continue
        out.append(text[i])
        plain_i += 1
        i += 1
        for code in events.get(plain_i, ()):
            out.append(code)
    return "".join(out)


def osc8(url: str, text: str) -> str:
    """Wrap ``text`` in an OSC 8 hyperlink so terminals can open it directly."""
    safe = "".join(ch for ch in str(url).strip() if ch.isprintable() and ch not in "\x1b\\")
    if not safe:
        return text
    return f"\x1b]8;;{safe}\x1b\\{text}\x1b]8;;\x1b\\"


def link_at(text: str, col: int) -> str | None:
    """The OSC 8 destination covering display column ``col`` of ``text``."""
    if col < 0:
        return None
    uri: str | None = None
    cell = 0
    i = 0
    while i < len(text):
        if text[i] == "\x1b":
            match = _OSC_RE.match(text, i)
            if match:
                raw = match.group(0)
                body = raw[2:-1] if raw.endswith("\x07") else raw[2:-2]
                if body.startswith("8;;"):
                    uri = body[3:] or None
                i = match.end()
                continue
            match = _ANSI_RE.match(text, i)
            if match:
                i = match.end()
                continue
        size = char_width(text[i])
        if uri is not None and cell <= col < cell + size:
            return uri
        cell += size
        i += 1
    return None


def _prefix_plain(text: str, limit: int) -> str:
    out = []
    used = 0
    for ch in text:
        cw = char_width(ch)
        if used + cw > limit:
            break
        out.append(ch)
        used += cw
    return "".join(out)


def _suffix_plain(text: str, limit: int) -> str:
    out: list[str] = []
    used = 0
    for ch in reversed(text):
        cw = char_width(ch)
        if used + cw > limit:
            break
        out.append(ch)
        used += cw
    return "".join(reversed(out))


def pad(text: str, target: int) -> str:
    """Pad a styled row with spaces to ``target`` cells."""
    missing = target - width(text)
    if missing <= 0:
        return text
    return text + " " * missing


def fit_widths(widths: list[int], available: int, *, minimum: int = 3) -> list[int] | None:
    """Shrink *widths* into *available* cells by leveling the widest down.

    The widest column loses cells first (the first such column on a
    tie), so a dominant prose column absorbs nearly all the shrink
    before narrow columns are touched. Every column keeps at least
    ``min(minimum, width)`` cells (an empty column counts as one), and
    no column grows past its natural width. Returns ``None`` when even
    those floors do not fit, so callers can switch layout instead of
    overflowing the row.
    """
    natural = [max(1, w) for w in widths]
    if not natural:
        return []
    floors = [min(minimum, w) for w in natural]
    if available < sum(floors):
        return None
    if sum(natural) <= available:
        return natural
    # Level-by-level widest-first decrement: same result as removing one
    # cell at a time from the widest column, without paying a scan per
    # cell on very wide tables.
    out = list(natural)
    by_level: dict[int, list[int]] = {}
    for index, w in enumerate(out):
        if w > floors[index]:
            by_level.setdefault(w, []).append(index)
    levels = sorted(by_level, reverse=True)
    active: list[int] = []
    remaining = sum(natural) - available
    for position, level in enumerate(levels):
        active.extend(by_level[level])
        active.sort()
        target = levels[position + 1] if position + 1 < len(levels) else minimum
        target = max(target, minimum)
        span = level - target
        if span <= 0:
            continue
        capacity = span * len(active)
        if remaining > capacity:
            for index in active:
                out[index] -= span
            remaining -= capacity
            continue
        rounds, rest = divmod(remaining, len(active))
        for index in active:
            out[index] -= rounds
        for index in active[:rest]:
            out[index] -= 1
        break
    return out


# -- wrapping ----------------------------------------------------------------


def wrap(text: str, limit: int) -> list[str]:
    """Word-wrap styled text, keeping SGR state across continuation rows.

    vx reflows prose at word breaks and never breaks a word that fits; a word
    longer than the row is hard-split on display-unit boundaries.
    """
    if limit <= 0:
        return [text]
    rows: list[str] = []
    for paragraph in text.split("\n"):
        if not visible_width(paragraph):
            rows.append("")
            continue
        rows.extend(_wrap_paragraph(paragraph, limit))
    return rows


def _wrap_paragraph(paragraph: str, limit: int) -> list[str]:
    rows: list[str] = []
    cur: list[str] = []
    cur_w = 0
    word: list[str] = []
    word_w = 0
    active: list[str] = []

    def flush() -> None:
        nonlocal cur, cur_w, word, word_w
        if not word:
            return
        if cur_w and cur_w + 1 + word_w > limit:
            rows.append("".join(cur))
            cur = list(active)
            cur_w = 0
        if cur_w + word_w > limit:
            # A single unbreakable word wider than the row, whether or not
            # the row already held something. The word may already hold
            # escape sequences, which have no width and must not be
            # measured as characters.
            for piece in word:
                if piece.startswith("\x1b"):
                    cur.append(piece)
                    continue
                cw = char_width(piece)
                if cw and cur_w + cw > limit:
                    rows.append("".join(cur))
                    cur = list(active)
                    cur_w = 0
                cur.append(piece)
                cur_w += cw
            word.clear()
            word_w = 0
            return
        if cur_w:
            cur.append(" ")
            cur_w += 1
        cur.extend(word)
        cur_w += word_w
        word.clear()
        word_w = 0

    i = 0
    n = len(paragraph)
    while i < n:
        ch = paragraph[i]
        if ch == "\x1b":
            m = _ANSI_RE.match(paragraph, i) or _OSC_RE.match(paragraph, i)
            if m:
                seq = m.group(0)
                word.append(seq)
                if seq == RESET:
                    active.clear()
                elif seq.endswith("m"):
                    active.append(seq)
                i = m.end()
                continue
        if ch == " ":
            flush()
            i += 1
            continue
        cw = char_width(ch)
        if cw and cur_w + word_w + cw > limit and word_w == 0 and cur_w:
            # No room left on this row for the first unit of a word.
            flush()
        word.append(ch)
        word_w += cw
        i += 1
    flush()
    rows.append("".join(cur))
    return rows


def hard_wrap(text: str, limit: int) -> list[str]:
    """Character-wise wrap for literal text (code, paths)."""
    if limit <= 0:
        return [text]
    rows: list[str] = []
    cur: list[str] = []
    cur_w = 0
    for ch in text:
        if ch == "\n":
            rows.append("".join(cur))
            cur = []
            cur_w = 0
            continue
        cw = char_width(ch)
        if cw and cur_w + cw > limit:
            rows.append("".join(cur))
            cur = []
            cur_w = 0
        cur.append(ch)
        cur_w += cw
    rows.append("".join(cur))
    return rows


# -- memoized variants ---------------------------------------------------------
#
# Streaming re-renders the same finished lines on every token: a paragraph that
# closed two deltas ago wraps identically again. The caches key on the styled
# text itself, so a theme change produces different keys rather than stale rows.


@lru_cache(maxsize=16384)
def _wrap_cached(text: str, limit: int) -> tuple[str, ...]:
    return tuple(wrap(text, limit))


@lru_cache(maxsize=16384)
def _hard_wrap_cached(text: str, limit: int) -> tuple[str, ...]:
    return tuple(hard_wrap(text, limit))


def wrap_cached(text: str, limit: int) -> tuple[str, ...]:
    """``wrap`` memoized; callers treat the result as read-only."""
    return _wrap_cached(text, limit)


def hard_wrap_cached(text: str, limit: int) -> tuple[str, ...]:
    """``hard_wrap`` memoized; callers treat the result as read-only."""
    return _hard_wrap_cached(text, limit)


# -- ctx rich markup ---------------------------------------------------------

_TAG_RE = re.compile(r"\[(/?)([A-Za-z_][A-Za-z0-9_#-]*)\]")

_COLORS = {
    "black": 30,
    "red": 31,
    "green": 32,
    "yellow": 33,
    "blue": 34,
    "magenta": 35,
    "cyan": 36,
    "white": 37,
    "grey": 90,
    "gray": 90,
    "bright_black": 90,
    "bright_red": 91,
    "bright_green": 92,
    "bright_yellow": 93,
    "bright_blue": 94,
    "bright_magenta": 95,
    "bright_cyan": 96,
    "bright_white": 97,
}

_ATTRS = {"bold": 1, "dim": 2, "italic": 3, "underline": 4, "blink": 5, "reverse": 7, "strike": 9}


def _sgr_for_tag(name: str) -> str | None:
    # vx's palette is monochrome: named colors from ctx markup collapse onto
    # the theme's muted slots so tool output keeps vx's look.
    if name == "term-code":
        return _t().inline_code_open.strip("\x1b[m").replace("38;5;", "38;5;")
    if name in _ATTRS:
        return str(_ATTRS[name])
    if name in _COLORS:
        return _t().dim_style.strip("\x1b[m")
    if name.startswith("#") and len(name) == 7:
        try:
            r, g, b = int(name[1:3], 16), int(name[3:5], 16), int(name[5:7], 16)
        except ValueError:
            return None
        return f"38;2;{r};{g};{b}"
    return None


def markup_to_ansi(text: str) -> str:
    """Convert ctx rich markup (``[dim]x[/dim]``) into ANSI escapes."""
    if "[" not in text:
        return text
    out: list[str] = []
    active: list[tuple[str, str]] = []
    current = ""
    pos = 0

    def combined() -> str:
        codes: list[str] = []
        for _, sgr in active:
            for code in sgr.split(";"):
                if code and code not in codes:
                    codes.append(code)
        return ";".join(codes)

    for m in _TAG_RE.finditer(text):
        if m.start() > pos:
            out.append(text[pos : m.start()])
        closing = m.group(1) == "/"
        name = m.group(2)
        literal = False
        if closing:
            for i in range(len(active) - 1, -1, -1):
                if active[i][0] == name:
                    del active[i]
                    break
            else:
                literal = True
        else:
            sgr = _sgr_for_tag(name)
            if sgr is None:
                literal = True
            else:
                active.append((name, sgr))
        if literal:
            out.append(m.group(0))
        new = combined()
        if new != current:
            out.append(RESET if not new else f"\x1b[{new}m")
            current = new
        pos = m.end()
    if pos < len(text):
        out.append(text[pos:])
    if current:
        out.append(RESET)
    return "".join(out)
