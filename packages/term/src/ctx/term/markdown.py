"""vx's markdown rendering: headings, lists, fences, quotes, rules, tables.

The output rows carry no transcript gutter; the block layer adds vx's
two-column gutter and the ``│ `` command rail.
"""

from __future__ import annotations

import re
from functools import lru_cache
from html import unescape as _unescape
from typing import Any

from ctx.term import ansi, cache
from ctx.term import theme as _theme
from ctx.term.latex import DISPLAY_BREAK, preprocess_latex

_FENCE_RE = re.compile(r"^(?P<indent>[ ]{0,3})(?P<marker>`{3,}|~{3,})(?P<info>.*)$")
_HEADING_RE = re.compile(r"^ {0,3}(#{1,6})[ \t]+(.*?)(?:[ \t]+#+)?[ \t]*$")
_RULE_RE = re.compile(r"^ {0,3}([-*_])(?:[ \t]*\1){2,}[ \t]*$")
_QUOTE_RE = re.compile(r"^ {0,3}>[ ]?(.*)$")
_BULLET_RE = re.compile(r"^([ \t]*)([-*+•])[ \t]+(.*)$")
_ORDERED_RE = re.compile(r"^([ \t]*)(\d{1,3})[.)][ \t]+(.*)$")
_TABLE_SEP_RE = re.compile(r"^[ \t]*\|?[ \t]*:?-{1,}:?[ \t]*(\|[ \t]*:?-{1,}:?[ \t]*)*\|?[ \t]*$")
_SETEXT_RE = re.compile(r"^ {0,3}(=+|-+)[ \t]*$")
_ENTITY_RE = re.compile(r"&(?:#[0-9]+|#x[0-9A-Fa-f]+|[A-Za-z][A-Za-z0-9]{1,31});")
_HTML_TAG_RE = re.compile(r"</?[A-Za-z][^>\n]*>")
#: A same-line inline-math span, or a code span (left alone) -- used to keep
#: a bare ``|`` inside math (the divides symbol) out of table splitting.
_MATH_TOKEN_RE = re.compile(r"(`+)[^\n]*?\1|(?<!\\)\$[^$\n]+\$|\\\([^\n]*?\\\)")
_TASK_RE = re.compile(r"^\[(?P<mark>[ xX])\][ \t]+(?P<body>.*)$")
_BR_RE = re.compile(r"<br\s*/?>", re.IGNORECASE)
_HR_HTML_RE = re.compile(r"^<hr\s*/?>$", re.IGNORECASE)
_BR_LINE = "\x00br\x00"

_INLINE_CODE_RE = re.compile(r"`([^`\n]+)`")
_BOLD_RE = re.compile(r"\*\*(?!\s)(.+?)(?<!\s)\*\*")
_UNDER_BOLD_RE = re.compile(r"(?<![\w_])__(?!\s)(.+?)(?<!\s)__(?![\w_])")
_ITALIC_RE = re.compile(r"(?<![*\w])\*(?!\s)(.+?)(?<!\s)\*(?![*\w])")
_UNDER_ITALIC_RE = re.compile(r"(?<![\w_])_(?!\s)(.+?)(?<!\s)_(?![\w_])")
_STRIKE_RE = re.compile(r"~~(?!\s)(.+?)(?<!\s)~~")
_LINK_RE = re.compile(r"\[([^\]\n]+)\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)")


def _link_destination(text: str, start: int) -> tuple[str, int] | None:
    """Parse a markdown link destination that may be angle-bracketed."""
    n = len(text)
    if start >= n:
        return None
    if text[start] == "<":
        end = text.find(">", start + 1)
        if end == -1:
            return None
        return text[start + 1 : end], end + 1
    j = start
    depth = 0
    while j < n:
        ch = text[j]
        if ch in " \t\n":
            break
        if ch == "(":
            depth += 1
        elif ch == ")":
            if depth == 0:
                break
            depth -= 1
        j += 1
    if j == start:
        return None
    return text[start:j], j


_BRACKET_RE = re.compile(r"[\[\]\\]")


def _bracket_matches(text: str) -> dict[int, int]:
    """The index of the matching ``]`` for every ``[`` in *text*.

    One stack pass over the bracket characters (found at C speed) replaces a
    per-``[`` rescan of the rest of the string: a paragraph full of brackets
    took a hundred milliseconds a render, every frame of a stream.
    """
    matches: dict[int, int] = {}
    stack: list[int] = []
    skip = -1
    for m in _BRACKET_RE.finditer(text):
        at = m.start()
        if at < skip:
            continue
        ch = text[at]
        if ch == "\\":
            skip = at + 2
        elif ch == "[":
            stack.append(at)
        elif stack:
            matches[stack.pop()] = at
    return matches


def _markup_tag_end(text: str, i: int) -> int | None:
    """End of the raw HTML tag/comment at *i*, or ``None``.

    Angle-bracket autolinks (``<https://…>``) are not tags; returning
    ``None`` there lets the autolink branch handle the URL.
    """
    if text.startswith("<!--", i):
        end = text.find("-->", i + 4)
        return end + 3 if end != -1 else None
    m = _HTML_TAG_RE.match(text, i)
    if not m:
        return None
    inner = m.group(0)[1:].lstrip("/")
    if inner.lower().startswith(("http://", "https://")):
        return None
    return m.end()


def _span_end(text: str, i: int, dead: set[str]) -> int | None:
    """End of the emphasis/strike span ``_inline_impl`` would open at *i*.

    Mirrors that parser's eligibility rules so table splitting keeps a
    span's pipes inside its cell exactly when the rendered cell would
    style the span. *dead* holds single markers with no closer left in
    *text*, the same short-circuit the inline parser uses.
    """
    if text.startswith("**", i) or text.startswith("__", i):
        mark = text[i : i + 2]
        end = text.find(mark, i + 2)
        return end + 2 if end > i + 2 else None
    if text.startswith("~~", i):
        end = text.find("~~", i + 2)
        return end + 2 if end > i + 2 else None
    ch = text[i]
    if ch not in "*_" or ch in dead:
        return None
    n = len(text)
    if i + 1 >= n or text[i + 1] in " \t":
        return None
    if ch == "_" and i > 0 and (text[i - 1].isalnum() or text[i - 1] == "_"):
        return None
    found = -1
    end = text.find(ch, i + 1)
    while end != -1:
        if not text[end - 1].isspace():
            if ch == "_" and end + 1 < n and (text[end + 1].isalnum() or text[end + 1] == "_"):
                end = text.find(ch, end + 1)
                continue
            found = end
            break
        end = text.find(ch, end + 1)
    if found == -1:
        dead.add(ch)
        return None
    return found + 1 if found > i + 1 else None


def _inline(text: str) -> str:
    """Inline markdown to ANSI, memoized per paint generation.

    A streamed token re-renders the whole reply, but every finished paragraph,
    heading and table cell produces the same styled text again -- the cache
    turns those repeats into dict lookups. The generation is part of the key
    because the output embeds the active theme's escapes.
    """
    return _inline_cached(text, cache.generation())


@lru_cache(maxsize=16384)
def _inline_cached(text: str, generation: int) -> str:
    return _inline_impl(text)


def _inline_impl(text: str) -> str:
    """Inline markdown to ANSI (code, links/images, emphasis, autolinks)."""
    t = _theme.current()
    out: list[str] = []
    i = 0
    n = len(text)
    brackets = _bracket_matches(text) if "[" in text else {}
    #: Emphasis markers with no eligible closer left in *text*: closers are
    #: opener-independent, so a marker that failed once fails for every later
    #: opener too, and rescanning the rest of the paragraph for each ``*``
    #: was quadratic on star-heavy text.
    dead_emphasis: set[str] = set()
    while i < n:
        ch = text[i]
        if ch == "\x1b":
            # Source text never carries escapes of its own; drop any it
            # arrived with instead of letting them style the transcript.
            m = ansi._OSC_RE.match(text, i) or ansi._ANSI_RE.match(text, i)
            i = m.end() if m else i + 1
            continue
        if text.startswith(_BR_LINE, i):
            out.append("\n")
            i += len(_BR_LINE)
            continue
        if ch == "\\" and i + 1 < n and text[i + 1] in "\\`*_{}[]()#+-.!|>~":
            out.append(text[i + 1])
            i += 2
            continue
        if ch == "`":
            # Multi-backtick code span.
            tick_end = i
            while tick_end < n and text[tick_end] == "`":
                tick_end += 1
            ticks = text[i:tick_end]
            end = text.find(ticks, tick_end)
            if end != -1:
                code = ansi.strip_ansi(text[tick_end:end]).replace("\x1b", "")
                if len(code) >= 2 and code[0] == " " and code[-1] == " ":
                    code = code[1:-1]
                out.append(f"{t.inline_code_open}{code}{t.inline_code_close}")
                i = end + len(ticks)
                continue
        if ch == "!" and i + 1 < n and text[i + 1] == "[":
            close = brackets.get(i + 1)
            if close is not None and close + 1 < n and text[close + 1] == "(":
                dest = _link_destination(text, close + 2)
                if dest is not None:
                    url, after = dest
                    if after < n and text[after] == ")":
                        alt = (
                            ansi.strip_ansi(text[i + 2 : close]).replace("\x1b", "").strip()
                            or "image"
                        )
                        out.append(f"{t.dim_style}image: {alt}{ansi.RESET}")
                        i = after + 1
                        continue
        if ch == "[":
            close = brackets.get(i)
            if close is not None and close + 1 < n and text[close + 1] == "(":
                dest = _link_destination(text, close + 2)
                if dest is not None:
                    url, after = dest
                    if after < n and text[after] == ")":
                        label = _inline(text[i + 1 : close])
                        link = f"{t.link_style}{ansi.UNDERLINE}{label}{ansi.UNDERLINE_OFF}\x1b[39m"
                        out.append(ansi.osc8(url, link))
                        i = after + 1
                        continue
        if ch == "&":
            m = _ENTITY_RE.match(text, i)
            if m:
                out.append(_unescape(m.group(0)))
                i = m.end()
                continue
        if ch == "<":
            tag_end = _markup_tag_end(text, i)
            if tag_end is not None:
                # Raw HTML passes through as its inner text, tags dropped.
                i = tag_end
                continue
        if text.startswith("**", i) or text.startswith("__", i):
            mark = text[i : i + 2]
            end = text.find(mark, i + 2)
            if end > i + 2:
                out.append(f"{ansi.BOLD}{_inline(text[i + 2 : end])}{ansi.DIM_OFF}")
                i = end + 2
                continue
        if text.startswith("~~", i):
            end = text.find("~~", i + 2)
            if end > i + 2:
                out.append(f"\x1b[9m{_inline(text[i + 2 : end])}\x1b[29m")
                i = end + 2
                continue
        if (
            (ch == "*" or ch == "_")
            and ch not in dead_emphasis
            and i + 1 < n
            and text[i + 1] not in " \t"
        ):
            # Basic delimiter rule: avoid mid-word _ for snake_case.
            if ch == "_" and i > 0 and (text[i - 1].isalnum() or text[i - 1] == "_"):
                out.append(ch)
                i += 1
                continue
            found = -1
            end = text.find(ch, i + 1)
            while end != -1:
                if not text[end - 1].isspace():
                    if (
                        ch == "_"
                        and end + 1 < n
                        and (text[end + 1].isalnum() or text[end + 1] == "_")
                    ):
                        end = text.find(ch, end + 1)
                        continue
                    found = end
                    break
                end = text.find(ch, end + 1)
            if found == -1:
                dead_emphasis.add(ch)
            if found > i + 1:
                out.append(f"{ansi.ITALIC}{_inline(text[i + 1 : found])}{ansi.ITALIC_OFF}")
                i = found + 1
                continue
        if (text.startswith("http://", i) or text.startswith("https://", i)) and (
            i == 0 or not (text[i - 1].isalnum() or text[i - 1] in "_[(")
        ):
            j = i
            while j < n and text[j] not in " \t\n<>\"'":
                j += 1
            url = text[i:j]
            trail = ""
            while url and url[-1] in ".,;:!?)]}":
                # Keep balanced parens in URLs like Wikipedia links.
                if url[-1] == ")" and url.count("(") >= url.count(")"):
                    break
                trail = url[-1] + trail
                url = url[:-1]
            if len(url) > 8:
                link = f"{t.link_style}{ansi.UNDERLINE}{url}{ansi.UNDERLINE_OFF}\x1b[39m"
                out.append(ansi.osc8(url, link))
                if trail:
                    out.append(trail)
                i += len(url) + len(trail)
                continue
        out.append(ch)
        i += 1
    return "".join(out)


def _task_prefix(body: str) -> tuple[str | None, str]:
    m = _TASK_RE.match(body)
    if not m:
        return None, body
    mark = "x" if m.group("mark").lower() == "x" else " "
    return f"[{mark}]", m.group("body")


_TASK_RE = re.compile(r"^\[([ xX])\][ \t]+(.*)$")


def _checkbox(indent: int, mark: str, body: str, done: bool, cols: int) -> list[str]:
    """A task row: ``☑ title``, with a finished task dimmed."""
    t = _theme.current()
    lead = " " * indent
    style = t.dim_style if done else ""
    tail = ansi.RESET if done else ""
    marker = f"{t.dim_style}{mark}{ansi.RESET} "
    prefix_w = indent + ansi.width(mark) + 1
    rows = ansi.wrap_cached(body, max(1, cols - prefix_w))
    out: list[str] = []
    for index, row in enumerate(rows):
        if index == 0:
            out.append(f"{lead}{marker}{style}{row}{tail}")
        else:
            out.append(" " * prefix_w + f"{style}{row}{tail}")
    return out


def _bullet(indent: int, body: str, cols: int) -> list[str]:
    lead = " " * indent
    task, body = _task_prefix(body)
    marker_text = f"{task} " if task else "• "
    marker = f"{ansi.dim()}{marker_text}{ansi.RESET}"
    prefix_w = indent + ansi.width(marker_text)
    rows = ansi.wrap_cached(body, max(1, cols - prefix_w))
    out = []
    for i, r in enumerate(rows):
        if i == 0:
            out.append(lead + marker + r)
        else:
            out.append(" " * prefix_w + r)
    return out


def _ordered(indent: int, number: str, body: str, cols: int) -> list[str]:
    lead = " " * indent
    marker_text = f"{number})"
    field = max(4, len(marker_text))
    pad = " " * (field - len(marker_text))
    marker = f"{pad}{ansi.dim()}{marker_text}{ansi.RESET}"
    prefix_w = indent + field + 1
    rows = ansi.wrap_cached(body, max(1, cols - prefix_w))
    out = []
    for i, r in enumerate(rows):
        if i == 0:
            out.append(lead + marker + " " + r)
        else:
            out.append(" " * prefix_w + r)
    return out


def _quote_block(lines_in: list[str], cols: int, *, streaming: bool = False) -> list[str]:
    """Render quoted content with a dim rail, supporting nested markdown."""
    rail = f"{ansi.dim()}│ {ansi.RESET}"
    inner_width = max(1, cols - 2)
    inner = render("\n".join(lines_in), inner_width, streaming=streaming)
    if not inner:
        return [rail.rstrip()]
    return [f"{rail}{r}" if r else rail.rstrip() for r in inner]


#: vx draws a horizontal rule narrower than the transcript
#: (ansi.horizontal_rule_width), so it reads as a break, not a divider.
RULE_WIDTH = 60


def _rule(cols: int) -> str:
    width = min(max(1, cols), RULE_WIDTH)
    return f"{ansi.dim()}{ansi.repeat('─', width)}{ansi.RESET}"


def _table_alignments(sep_line: str, columns: int) -> list[str]:
    cells = [c.strip() for c in _split_row(sep_line)]
    aligns: list[str] = []
    for i in range(columns):
        cell = cells[i] if i < len(cells) else ""
        left = cell.startswith(":")
        right = cell.endswith(":")
        if left and right:
            aligns.append("center")
        elif right:
            aligns.append("right")
        else:
            aligns.append("left")
    return aligns


def _align_cell(text: str, width: int, align: str) -> str:
    pad = max(0, width - ansi.width(text))
    if align == "right":
        return " " * pad + text
    if align == "center":
        left = pad // 2
        return " " * left + text + " " * (pad - left)
    return text + " " * pad


def _styled_segments(cell: str) -> list[str]:
    """One raw cell as styled lines: ``<br>`` splits, tabs expand in-cell.

    Tabs are expanded here, relative to the cell, because the terminal's
    own tab stops are row-absolute and would tear the column alignment.
    Only spaces/tabs are stripped at the edges, so NBSP padding survives.
    """
    segments = []
    for part in cell.split(_BR_LINE):
        part = part.strip(" \t")
        segments.append(_inline(part.expandtabs(ansi.TAB_CELLS)))
    return segments or [""]


def _render_table(
    rows: list[list[str]], sep_line: str | None, cols: int, *, streaming: bool = False
) -> list[str]:
    """Render a markdown table with alignment and width-aware shrinking.

    Columns shrink to fit the terminal -- widest first -- and cell text
    wraps onto continuation lines within its column, as in GitHub/VS Code
    markdown previews, so no content is lost to ellipsis. Below minimum
    column widths the separators tighten, and below even that cells
    stack. While *streaming*, column widths come from the header row
    alone so they stop moving as body rows arrive.
    """
    if not rows:
        return []
    cols = max(1, cols)
    # The separator (or, failing that, the header row) fixes the column
    # count, as in GFM. A stray unescaped ``|`` inside a cell -- common in
    # generated text like ``label | description | metadata`` -- is content
    # of the last column, rejoined below, not a phantom column that steals
    # width from every other row and spills past the terminal edge.
    columns = max(1, len(_split_row(sep_line))) if sep_line else max(1, len(rows[0]))
    normalized: list[list[str]] = []
    for r in rows:
        if len(r) > columns:
            r = [*r[: columns - 1], " | ".join(c.strip(" \t") for c in r[columns - 1 :])]
        normalized.append(list(r) + [""] * (columns - len(r)))
    aligns = _table_alignments(sep_line or "", columns)
    # styled[row][column] is the list of <br>-separated styled segments.
    styled = [[_styled_segments(c) for c in r] for r in normalized]
    natural = [1] * columns
    for r in styled:
        for i, segments in enumerate(r):
            natural[i] = max(natural[i], max((ansi.width(s) for s in segments), default=0))
    if streaming:
        weights = [
            max(1, max((ansi.width(s) for s in segments), default=0)) for segments in styled[0]
        ]
    else:
        weights = natural

    def cell_lines(segments: list[str], width: int) -> list[str]:
        lines: list[str] = []
        for s in segments:
            lines.extend(ansi.wrap_cached(s, width) or [""])
        return lines or [""]

    def emit(
        index: int, lines_per_cell: list[list[str]], sep: str, widths: list[int]
    ) -> list[str]:
        height = max((len(lines) for lines in lines_per_cell), default=1)
        made: list[str] = []
        for line_no in range(height):
            parts = []
            for i, lines in enumerate(lines_per_cell):
                text = lines[line_no] if line_no < len(lines) else ""
                cell = _align_cell(text, widths[i], aligns[i] if i < len(aligns) else "left")
                if index == 0:
                    cell = f"{ansi.BOLD}{cell}{ansi.DIM_OFF}"
                parts.append(cell)
            made.append(sep.join(parts))
        return made

    sep_wide = f" {ansi.dim()}│{ansi.RESET} "
    avail_wide = cols - ansi.width(sep_wide) * (columns - 1)
    widths = ansi.fit_widths(weights, avail_wide, minimum=3)
    out: list[str] = []
    if widths is not None:
        for index, r in enumerate(styled):
            lines = [cell_lines(segments, widths[i]) for i, segments in enumerate(r)]
            out.extend(emit(index, lines, sep_wide, widths))
            if index == 0:
                rule = f"{ansi.dim()}─┼─{ansi.RESET}".join(ansi.repeat("─", w) for w in widths)
                out.append(rule)
        return out

    # Below minimum column widths: tighten the separator first, and
    # stack cells when not even 1-cell columns fit side by side.
    sep_tight = f"{ansi.dim()}│{ansi.RESET}"
    tight = False
    if avail_wide >= columns:
        sep, avail = sep_wide, avail_wide
        wrap_widths = ansi.fit_widths(weights, avail, minimum=1)
    else:
        avail = cols - (columns - 1)
        sep, tight = sep_tight, True
        wrap_widths = ansi.fit_widths(weights, avail, minimum=1) if avail >= columns else None
    if wrap_widths is not None:
        joiner = "┼" if tight else "─┼─"
        for index, r in enumerate(styled):
            lines = [cell_lines(segments, wrap_widths[i]) for i, segments in enumerate(r)]
            out.extend(emit(index, lines, sep, wrap_widths))
            if index == 0:
                rule = f"{ansi.dim()}{joiner}{ansi.RESET}".join(
                    ansi.repeat("─", w) for w in wrap_widths
                )
                out.append(rule)
        return out

    rule = f"{ansi.dim()}{ansi.repeat('─', cols)}{ansi.RESET}"
    for index, r in enumerate(styled):
        for i, segments in enumerate(r):
            for text in cell_lines(segments, cols):
                cell = _align_cell(text, cols, aligns[i] if i < len(aligns) else "left")
                if index == 0:
                    cell = f"{ansi.BOLD}{cell}{ansi.DIM_OFF}"
                out.append(cell)
        if index < len(styled) - 1:
            out.append(rule)
    return out


def _split_row(line: str) -> list[str]:
    """Split a table row on separator pipes only.

    A pipe escaped as ``\\|`` or inside an inline code span, link or
    image, emphasis span, autolink, or raw HTML tag is cell content,
    not a separator: ``_inline`` later unescapes ``\\|`` to ``|`` and
    styles the span. Construct recognition mirrors ``_inline_impl``,
    so splitting and rendering agree on what belongs to a cell.
    """
    body = line.strip()
    if "http" not in body and not any(c in body for c in "`\\[*_~<"):
        if body.startswith("|"):
            body = body[1:]
        if body.endswith("|"):
            body = body[:-1]
        return body.split("|")
    brackets = _bracket_matches(body) if "[" in body else {}
    dead_emphasis: set[str] = set()
    cells: list[str] = []
    current: list[str] = []
    trailing_separator = False
    i = 0
    n = len(body)
    while i < n:
        ch = body[i]
        if ch == "\\" and i + 1 < n:
            current.append(body[i : i + 2])
            i += 2
        elif ch == "`":
            tick_end = i
            while tick_end < n and body[tick_end] == "`":
                tick_end += 1
            ticks = body[i:tick_end]
            end = body.find(ticks, tick_end)
            if end == -1:
                current.append(ticks)
                i = tick_end
            else:
                end += len(ticks)
                # At table level ``\|`` is the escaped-pipe form even in
                # code spans; the backslash is not part of the content.
                current.append(body[i:end].replace("\\|", "|"))
                i = end
        elif ch == "<" and (tag_end := _markup_tag_end(body, i)) is not None:
            current.append(body[i:tag_end])
            i = tag_end
        elif ch == "[":
            close = brackets.get(i)
            dest = None
            if close is not None and close + 1 < n and body[close + 1] == "(":
                dest = _link_destination(body, close + 2)
            if dest is not None and dest[1] < n and body[dest[1]] == ")":
                current.append(body[i : dest[1] + 1])
                i = dest[1] + 1
            else:
                current.append(ch)
                i += 1
        elif ch in "*_~" and (span_end := _span_end(body, i, dead_emphasis)) is not None:
            current.append(body[i:span_end])
            i = span_end
        elif (body.startswith("http://", i) or body.startswith("https://", i)) and (
            i == 0 or not (body[i - 1].isalnum() or body[i - 1] in "_[(")
        ):
            j = i
            while j < n and body[j] not in " \t\n<>\"'":
                j += 1
            current.append(body[i:j])
            i = j
        elif ch == "|":
            cells.append("".join(current))
            current = []
            i += 1
            trailing_separator = True
            continue
        else:
            current.append(ch)
            i += 1
        trailing_separator = False
    cells.append("".join(current))
    if body.startswith("|") and cells and not cells[0]:
        cells.pop(0)
    if trailing_separator and cells and not cells[-1]:
        cells.pop()
    return cells or [""]


def _html_breaks(line: str) -> str:
    """Replace safe <br> tags outside code spans with a hard-break sentinel."""
    if "<" not in line or not _BR_RE.search(line):
        return line
    out: list[str] = []
    i = 0
    n = len(line)
    while i < n:
        ch = line[i]
        if ch == "`":
            tick_end = i
            while tick_end < n and line[tick_end] == "`":
                tick_end += 1
            ticks = line[i:tick_end]
            end = line.find(ticks, tick_end)
            if end != -1:
                end += len(ticks)
                out.append(line[i:end])
                i = end
                continue
        if ch == "<":
            m = _BR_RE.match(line, i)
            if m:
                out.append(_BR_LINE)
                i = m.end()
                continue
        out.append(ch)
        i += 1
    return "".join(out)


def _protect_pipes(text: str) -> str:
    """Turn bare ``|`` inside same-line inline math into the divides mark.

    Inside ``$...$`` a pipe is the divides symbol, not a table-cell
    separator, but LaTeX conversion strips the delimiters before table
    splitting ever sees the line. Fenced code and code spans are left
    alone.
    """
    out: list[str] = []
    in_fence = False
    fence_char = ""
    fence_len = 0
    for raw in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        fm = _FENCE_RE.match(raw)
        if in_fence:
            out.append(raw)
            if (
                fm
                and fm.group("marker")[0] == fence_char
                and len(fm.group("marker")) >= fence_len
                and not fm.group("info").strip()
            ):
                in_fence = False
            continue
        if fm:
            in_fence = True
            fence_char = fm.group("marker")[0]
            fence_len = len(fm.group("marker"))
            out.append(raw)
            continue
        out.append(
            _MATH_TOKEN_RE.sub(
                lambda m: m.group(0) if m.group(1) else m.group(0).replace("|", "∣"), raw
            )
        )
    return "\n".join(out)


def _table_segments(table_rows: list[str]) -> list[list[str]]:
    """Split collected table lines at each fresh header+separator pair.

    Only the row right after a header is that table's separator; a
    separator-shaped row later in the body is data, kept verbatim.
    """
    segments: list[list[str]] = []
    current: list[str] = []
    has_sep = False
    for index, row in enumerate(table_rows):
        is_sep = bool(_TABLE_SEP_RE.match(row))
        if (
            current
            and has_sep
            and not is_sep
            and index + 1 < len(table_rows)
            and _TABLE_SEP_RE.match(table_rows[index + 1])
            and len(_split_row(row)) == len(_split_row(table_rows[index + 1]))
        ):
            segments.append(current)
            current = [row]
            has_sep = False
            continue
        current.append(row)
        if is_sep and len(current) == 2:
            has_sep = True
    if current:
        segments.append(current)
    return segments


def _table_indent(segment: list[str], cols: int) -> int:
    """Common leading indent of a table's lines, capped to fit *cols*.

    A table nested under a list item keeps the item's indent instead of
    flushing to the margin.
    """
    indent = cols
    for line in segment:
        stripped = line.lstrip(" \t")
        indent = min(indent, len(line[: len(line) - len(stripped)].expandtabs(4)))
    return min(max(0, indent), 3, max(0, cols - 1))


def render(text: str, cols: int, *, streaming: bool = False) -> list[str]:
    """Render markdown to styled rows (no gutter, no trailing blanks)."""
    # LaTeX math becomes Unicode before line splitting so multi-line
    # ``$$...$$`` blocks convert too; the helper leaves fenced code alone.
    # Math pipes are protected first: conversion strips the delimiters
    # that mark them as content rather than cell separators.
    text = preprocess_latex(_protect_pipes(text))
    rows: list[str] = []
    raw_lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    lines: list[str] = []
    in_fence = False
    fence_char = ""
    fence_len = 0
    for raw in raw_lines:
        fm = _FENCE_RE.match(raw)
        if in_fence:
            lines.append(raw)
            if (
                fm
                and fm.group("marker")[0] == fence_char
                and len(fm.group("marker")) >= fence_len
                and not fm.group("info").strip()
            ):
                in_fence = False
            continue
        if fm:
            in_fence = True
            fence_char = fm.group("marker")[0]
            fence_len = len(fm.group("marker"))
            lines.append(raw)
            continue
        lines.append(_html_breaks(raw))

    i = 0
    n = len(lines)
    paragraph: list[str] = []
    fence_marker: str | None = None
    fence_rows: list[str] = []
    table_rows: list[str] = []

    def flush_paragraph() -> None:
        nonlocal paragraph
        if not paragraph:
            return
        if any(DISPLAY_BREAK in item for item in paragraph):
            # A display grid is emitted verbatim: its rows carry NBSP padding
            # and a hanging indent that ``strip``/reflow would destroy.
            for chunk in "".join(paragraph).split(DISPLAY_BREAK):
                rows.extend(ansi.wrap_cached(_inline(chunk), cols) or [""])
            paragraph = []
            return
        joined = " ".join(x.strip() for x in paragraph)
        paragraph = []
        for chunk in joined.split(_BR_LINE):
            chunk = chunk.strip()
            if not chunk:
                if rows and rows[-1] != "":
                    rows.append("")
                continue
            rows.extend(ansi.wrap_cached(_inline(chunk), cols) or [""])

    def flush_table() -> None:
        nonlocal table_rows
        if not table_rows:
            return
        segments = _table_segments(table_rows)
        table_rows = []
        for segment in segments:
            sep_line = segment[1] if len(segment) > 1 and _TABLE_SEP_RE.match(segment[1]) else None
            if sep_line is None or len(_split_row(segment[0])) != len(_split_row(sep_line)):
                # Not a GFM table after all (no delimiter row where one
                # belongs, or header/delimiter cell counts disagree):
                # the lines are prose, pipes and all.
                joined = " ".join(r.strip() for r in segment)
                for chunk in joined.split(_BR_LINE):
                    chunk = chunk.strip()
                    if chunk:
                        rows.extend(ansi.wrap_cached(_inline(chunk), cols) or [""])
                    elif rows and rows[-1] != "":
                        rows.append("")
                continue
            indent = _table_indent(segment, cols)
            body = [segment[0], *segment[2:]]
            rendered = _render_table(
                [_split_row(r) for r in body], sep_line, max(1, cols - indent), streaming=streaming
            )
            prefix = " " * indent
            rows.extend(prefix + r if r else r for r in rendered)

    while i < n:
        line = lines[i]
        i += 1

        if fence_marker is not None:
            m = _FENCE_RE.match(line)
            if (
                m
                and m.group("marker")[0] == fence_marker[0]
                and len(m.group("marker")) >= len(fence_marker)
                and not m.group("info").strip()
            ):
                fence_marker = None
                rows.extend(_render_code(fence_rows, cols))
                fence_rows = []
                continue
            fence_rows.append(line)
            continue
        if line.strip() == _BR_LINE:
            flush_paragraph()
            if rows and rows[-1] != "":
                rows.append("")
            continue

        stripped = line.strip()
        is_table_sep = bool(stripped and _TABLE_SEP_RE.match(line))
        # A table is broken by the beginning of another block-level
        # structure, even when that line happens to contain a pipe; and
        # it only starts at a header whose delimiter row matches its
        # cell count -- a lone ``|``-prefixed line is prose, not a table.
        starts_block = "|" in line and bool(
            _FENCE_RE.match(line)
            or _HEADING_RE.match(line)
            or _QUOTE_RE.match(line)
            or _BULLET_RE.match(line)
            or _ORDERED_RE.match(line)
        )
        is_table_row = (
            not starts_block
            and "|" in line
            and (
                is_table_sep
                or bool(table_rows)
                or (
                    i < n
                    and _TABLE_SEP_RE.match(lines[i])
                    and len(_split_row(line)) == len(_split_row(lines[i]))
                )
            )
        )
        if is_table_row:
            if is_table_sep and not table_rows:
                # Orphan separator without a header row; render as plain text.
                flush_paragraph()
                rows.extend(ansi.wrap_cached(_inline(stripped), cols) or [""])
                continue
            flush_paragraph()
            table_rows.append(line)
            continue
        flush_table()

        m = _FENCE_RE.match(line)
        if m:
            flush_paragraph()
            fence_marker = m.group("marker")
            lang = m.group("info").strip().split(" ")[0] if m.group("info").strip() else ""
            fence_rows = [f"\x00lang:{lang}"] if lang else []
            continue

        if not line.strip():
            flush_paragraph()
            if rows and rows[-1] != "":
                rows.append("")
            continue
        if line.strip() == _BR_LINE:
            flush_paragraph()
            rows.append("")
            continue

        hm = _HEADING_RE.match(line)
        if hm:
            flush_paragraph()
            level = len(hm.group(1))
            body = _inline(hm.group(2).strip())
            if level == 1:
                styled = f"{ansi.BOLD}{ansi.UNDERLINE}{body}{ansi.UNDERLINE_OFF}{ansi.DIM_OFF}"
            else:
                styled = f"{ansi.BOLD}{body}{ansi.DIM_OFF}"
            rows.extend(ansi.wrap_cached(styled, cols))
            continue

        sm = _SETEXT_RE.match(line)
        if sm and paragraph:
            # A paragraph underlined by ``===``/``---`` is a heading.
            level = 1 if sm.group(1).startswith("=") else 2
            joined = " ".join(x.strip() for x in paragraph)
            paragraph = []
            for chunk in joined.split(_BR_LINE):
                chunk = chunk.strip()
                if not chunk:
                    continue
                body = _inline(chunk)
                if level == 1:
                    body = f"{ansi.BOLD}{ansi.UNDERLINE}{body}{ansi.UNDERLINE_OFF}{ansi.DIM_OFF}"
                else:
                    body = f"{ansi.BOLD}{body}{ansi.DIM_OFF}"
                rows.extend(ansi.wrap_cached(body, cols))
            continue

        if _RULE_RE.match(line) or _HR_HTML_RE.match(line.strip()):
            flush_paragraph()
            rows.append(_rule(cols))
            continue

        qm = _QUOTE_RE.match(line)
        if qm:
            flush_paragraph()
            quote_lines = [qm.group(1)]
            while i < n:
                nxt = lines[i]
                if not nxt.strip():
                    break
                if _FENCE_RE.match(nxt) or _HEADING_RE.match(nxt) or _RULE_RE.match(nxt):
                    break
                if _BULLET_RE.match(nxt) or _ORDERED_RE.match(nxt):
                    break
                qn = _QUOTE_RE.match(nxt)
                if qn:
                    quote_lines.append(qn.group(1))
                    i += 1
                    continue
                # Lazy continuation line.
                quote_lines.append(nxt.strip())
                i += 1
            rows.extend(_quote_block(quote_lines, cols, streaming=streaming))
            continue

        bm = _BULLET_RE.match(line)

        if bm and (len(bm.group(1)) < 4 or True):
            flush_paragraph()
            indent = min(len(bm.group(1)), 8)
            task = _TASK_RE.match(bm.group(3))
            if task:
                # A task list reads as a checkbox, like vx's `- [x] done`.
                done = task.group(1).lower() == "x"
                mark = "☑" if done else "☐"
                body = _inline(task.group(2))
                rows.extend(_checkbox(indent, mark, body, done, cols))
                continue
            rows.extend(_bullet(indent, _inline(bm.group(3)), cols))
            continue

        om = _ORDERED_RE.match(line)
        if om:
            flush_paragraph()
            indent = min(len(om.group(1)), 8)
            rows.extend(_ordered(indent, om.group(2), _inline(om.group(3)), cols))
            continue

        if line.startswith("    ") and not paragraph:
            # Indented code block.
            code_rows = [line[4:]]
            while i < n and (lines[i].startswith("    ") or not lines[i].strip()):
                code_rows.append(lines[i][4:] if lines[i].startswith("    ") else "")
                i += 1
            rows.extend(_render_code(code_rows, cols))
            continue

        paragraph.append(line)

    flush_paragraph()
    flush_table()
    if fence_marker is not None:
        rows.extend(_render_code(fence_rows, cols))

    while rows and rows[-1] == "":
        rows.pop()
    return rows


def code_panel(body: list[str], language: str, cols: int) -> list[str]:
    """vx's transcript code panel: ``─ zig ─`` over the code and a rule below.

    Mirrors ``renderCodeBlockForTranscript`` in
    src/ui/render_engine/transcript_blocks.zig: dim rules, no side rails, and
    a panel as wide as the code or its label, whichever is wider.
    """
    code = [line for line in body if not line.startswith("\x00lang:")]
    max_code = max((ansi.width(line) for line in code), default=0)
    label_width = min(ansi.width(language), max(0, cols - 4)) if language else 0
    panel = min(cols, max(6, max_code, label_width + 4))
    if panel <= 0:
        return []
    rows: list[str] = [_panel_header(language, panel)]
    for line in code or [""]:
        for chunk in ansi.hard_wrap_cached(line.expandtabs(4), max(1, cols - 2)) if line else [""]:
            rows.append(_highlight(chunk, _theme.current()))
    rows.append(f"{ansi.dim()}{ansi.repeat('─', panel)}{ansi.RESET}")
    return rows


def _panel_header(language: str, panel: int) -> str:
    language = ansi.strip_ansi(language).replace("\x1b", "")
    label = ansi.clip(language, panel - 4) if language else ""
    if language and not label:
        label = "?"
    if not label:
        return f"{ansi.dim()}{ansi.repeat('─', panel)}{ansi.RESET}"
    fill = max(0, panel - 3 - ansi.width(label))
    return f"{ansi.dim()}─ {label} {ansi.repeat('─', fill)}{ansi.RESET}"


def _render_code(body: list[str], cols: int) -> list[str]:
    language = ""
    if body and body[0].startswith("\x00lang:"):
        language = body[0][len("\x00lang:") :]
    return code_panel(body, language, cols)


_KEYWORDS = {
    "def",
    "class",
    "return",
    "if",
    "else",
    "elif",
    "for",
    "while",
    "try",
    "except",
    "finally",
    "with",
    "as",
    "import",
    "from",
    "pass",
    "raise",
    "yield",
    "await",
    "async",
    "lambda",
    "in",
    "is",
    "not",
    "and",
    "or",
    "None",
    "True",
    "False",
    "fn",
    "const",
    "var",
    "let",
    "pub",
    "struct",
    "enum",
    "impl",
    "match",
    "use",
    "mod",
    "func",
    "package",
    "type",
    "interface",
    "go",
    "defer",
    "range",
    "switch",
    "case",
    "break",
    "continue",
    "local",
    "then",
    "do",
    "done",
    "fi",
    "esac",
}
_COMMENT_PREFIXES = ("#", "//", "/*", "*", "--", ";;")


def highlight_line(line: str, theme: Any | None = None) -> str:
    """One code line, painted. A search hit reads like a line out of a file."""
    return _highlight(line, theme if theme is not None else _theme.current())


def _highlight(line: str, theme) -> str:
    """A quiet vx-style highlight: comments dim, strings and numbers lighter."""
    return _highlight_cached(line, theme)


@lru_cache(maxsize=16384)
def _highlight_cached(line: str, theme) -> str:
    return _highlight_impl(line, theme)


def _highlight_impl(line: str, theme) -> str:
    line = ansi.strip_ansi(line).replace("\x1b", "")
    stripped = line.lstrip()
    indent = line[: len(line) - len(stripped)]
    if stripped.startswith(_COMMENT_PREFIXES):
        return f"{indent}{theme.syntax.comment_style}{stripped}{ansi.RESET}"
    out: list[str] = []
    i = 0
    n = len(line)
    while i < n:
        ch = line[i]
        if ch in "\"'`":
            j = i + 1
            while j < n and line[j] != ch:
                j += 2 if line[j] == "\\" else 1
            j = min(j + 1, n)
            out.append(f"{theme.syntax.string_style}{line[i:j]}{ansi.RESET}")
            i = j
            continue
        if ch.isalpha() or ch == "_":
            j = i
            while j < n and (line[j].isalnum() or line[j] == "_"):
                j += 1
            word = line[i:j]
            if word in _KEYWORDS:
                out.append(f"{theme.syntax.keyword_style}{word}{ansi.RESET}")
            else:
                out.append(word)
            i = j
            continue
        if ch.isdigit():
            j = i
            while j < n and (line[j].isdigit() or line[j] in "._"):
                j += 1
            out.append(f"{theme.syntax.number_style}{line[i:j]}{ansi.RESET}")
            i = j
            continue
        out.append(ch)
        i += 1
    return "".join(out)
