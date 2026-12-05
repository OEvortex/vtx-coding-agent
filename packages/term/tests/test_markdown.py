"""Markdown rendering: structure detection and inline styling."""

import re
import time

from ctx.term import ansi, markdown

_STRIP = re.compile(r"\x1b\[[0-9;]*m")


def plain_rows(text: str, cols: int = 80) -> list[str]:
    return [_STRIP.sub("", r) for r in markdown.render(text, cols)]


class TestHeadings:
    def test_h1_renders_bold_underlined(self):
        rows = markdown.render("# Title", 80)
        assert any("Title" in r for r in rows)
        assert any("\x1b[1m" in r or "\x1b[4m" in r for r in rows)

    def test_h3(self):
        rows = plain_rows("### Sub")
        assert any("Sub" in r for r in rows)


class TestLists:
    def test_bullet(self):
        rows = plain_rows("- item one\n- item two")
        text = "\n".join(rows)
        assert "item one" in text and "item two" in text
        assert "•" in text

    def test_ordered(self):
        rows = plain_rows("1. first\n2. second")
        text = "\n".join(rows)
        assert "first" in text and "1)" in text

    def test_task_checkbox(self):
        rows = plain_rows("- [x] done thing\n- [ ] todo thing")
        text = "\n".join(ansi.strip_ansi(r) for r in rows)
        assert "☑" in text and "☐" in text


class TestFences:
    def test_code_fence_renders_panel(self):
        rows = plain_rows("```python\nprint(1)\n```")
        text = "\n".join(rows)
        assert "python" in text
        assert "print(1)" in text

    def test_unclosed_fence_still_renders(self):
        rows = plain_rows("```\ncode line")
        assert any("code line" in r for r in rows)


class TestQuotesAndRules:
    def test_blockquote(self):
        rows = plain_rows("> quoted text")
        assert any("quoted text" in r for r in rows)
        assert any("│" in r for r in rows)

    def test_horizontal_rule(self):
        rows = plain_rows("---")
        assert any("─" in r for r in rows)


class TestInline:
    def test_inline_code(self):
        rows = markdown.render("use `foo()` here", 80)
        assert any("foo()" in r for r in rows)

    def test_bold(self):
        rows = markdown.render("a **bold** word", 80)
        assert any("\x1b[1m" in r for r in rows)

    def test_link_renders_label(self):
        rows = plain_rows("see [docs](https://x.com)")
        assert any("docs" in r for r in rows)

    def test_image_renders_alt(self):
        rows = plain_rows("![chart](https://x.com/i.png)")
        assert any("chart" in r for r in rows)

    def test_autolink(self):
        rows = markdown.render("visit https://example.com now", 80)
        assert any("https://example.com" in r for r in rows)

    def test_link_is_an_osc8_hyperlink(self):
        rows = markdown.render("see [docs](https://x.com)", 80)
        assert any("\x1b]8;;https://x.com\x1b\\" in r for r in rows)

    def test_autolink_is_an_osc8_hyperlink(self):
        rows = markdown.render("visit https://example.com now", 80)
        assert any("\x1b]8;;https://example.com\x1b\\" in r for r in rows)


class TestTable:
    def test_table_renders_cells(self):
        md = "| A | B |\n|---|---|\n| 1 | 2 |"
        rows = plain_rows(md)
        text = "\n".join(rows)
        assert "A" in text and "1" in text and "2" in text

    def test_escaped_pipe_stays_in_cell(self):
        md = "| A | B |\n|---|---|\n| 1 | x \\| y |"
        rows = plain_rows(md)
        assert "x | y" in "\n".join(rows)
        assert rows[-1].count("│") == 1

    def test_pipe_inside_code_span_stays_in_cell(self):
        md = "| A | B |\n|---|---|\n| `x|y` | z |"
        rows = plain_rows(md)
        assert "x|y" in "\n".join(rows)
        assert rows[-1].count("│") == 1

    def test_extra_pipes_merge_into_last_cell(self):
        # A stray ``|`` in a cell must not mint phantom columns that
        # squeeze (and push past) every other row of the table.
        md = "| Layer | Capabilities |\n|---|---|\n| Menu | label | description | metadata |"
        rows = plain_rows(md, cols=80)
        assert "label | description | metadata" in "\n".join(rows)
        assert all(len(r) <= 80 for r in rows)
        assert all(r.count("│") <= 1 for r in rows[2:])


class TestPathologicalShapes:
    """Shapes a stream can hold a renderer hostage to are linear now.

    Each of these re-rendered the whole reply at 60 fps while streaming, so
    a quadratic scan froze the TUI for seconds at a stretch mid-reply (the
    SDK kept streaming fine). Bounds are loose; the shapes took seconds
    before and take milliseconds now.
    """

    def _renders_quickly(self, text: str) -> None:
        started = time.perf_counter()
        rows = markdown.render(text, 100)
        elapsed = time.perf_counter() - started
        assert isinstance(rows, list)
        assert elapsed < 2.0, f"render took {elapsed:.2f}s for {len(text)} chars"

    def test_unclosed_brackets(self):
        self._renders_quickly("see a[0] " + "[" * 20000)

    def test_unmatched_emphasis_markers(self):
        self._renders_quickly("word " * 2000 + "*x " * 8000)

    def test_wide_pipe_line(self):
        wide = ("| " + " | ".join(f"column_{i}" for i in range(200)) + " |") * 20
        self._renders_quickly(wide)
