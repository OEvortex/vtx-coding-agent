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

    def test_setext_h2(self):
        rows = markdown.render("Title\n---\nbody text", 80)
        plain = [ansi.strip_ansi(r) for r in rows]
        assert "Title" in plain[0]
        assert any("\x1b[1m" in r for r in rows)
        assert not any(set(r) == {"─"} for r in plain)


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

    def test_fence_drops_raw_escapes(self):
        rows = markdown.render("```\na\x1b[31mb\n```", 80)
        assert "[31m" not in "\n".join(rows)
        assert any("ab" in ansi.strip_ansi(r) for r in rows)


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

    def test_entity_decodes(self):
        rows = plain_rows("fish &amp; chips &#124; ok")
        assert any("fish & chips | ok" in r for r in rows)

    def test_raw_html_tag_dropped_text_kept(self):
        rows = plain_rows("a <b>bold</b> <span>x</span>")
        assert any("a bold x" in r for r in rows)

    def test_raw_escape_dropped(self):
        rows = markdown.render("a\x1b[31mb", 80)
        assert "[31m" not in "\n".join(rows)
        assert any("ab" in ansi.strip_ansi(r) for r in rows)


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

    def test_single_dash_separator(self):
        rows = plain_rows("| A | B |\n|-|-|\n| 1 | 2 |")
        text = "\n".join(rows)
        assert "┼" in text and "1" in text

    def test_header_separator_count_mismatch_is_prose(self):
        for md in (
            "| A | B | C |\n|---|---|\n| 1 | 2 | 3 |",
            "| A | B |\n|---|---|---|\n| 1 | 2 |",
        ):
            text = "\n".join(plain_rows(md))
            assert "┼" not in text
            assert "A" in text and "1" in text

    def test_pipe_prose_without_separator_is_not_a_table(self):
        text = "\n".join(plain_rows("| grep -r foo .\nplain text after"))
        assert "┼" not in text and "─" not in text
        assert "grep" in text

    def test_two_tables_back_to_back_stay_separate(self):
        rows = plain_rows("| A |\n|---|\n| 1 |\n| B |\n|---|\n| 2 |")
        assert sum(1 for r in rows if set(r) == {"─"}) == 2

    def test_separator_shaped_data_row_is_kept(self):
        rows = plain_rows("| A | B |\n|---|---|\n| --- | --- |")
        assert "---" in rows[-1]

    def test_blank_line_rows_without_separator_are_prose(self):
        rows = plain_rows("| A | B |\n|---|---|\n| 1 | 2 |\n\n| 3 | 4 |")
        assert "\n".join(rows).count("┼") == 1

    def test_link_pipe_in_mid_cell(self):
        rows = plain_rows(
            "| A | B | C |\n|---|---|---|\n| [a | b](https://example.com) | mid | end |"
        )
        assert "a | b" in rows[-1]
        assert rows[-1].count("│") == 2

    def test_bold_pipe_in_mid_cell(self):
        rows = plain_rows("| A | B | C |\n|---|---|---|\n| **a | b** | mid | end |")
        assert "**" not in rows[-1]
        assert "a | b" in rows[-1]
        assert rows[-1].count("│") == 2

    def test_bare_url_pipe_in_mid_cell(self):
        rows = plain_rows("| A | B | C |\n|---|---|---|\n| see http://x/a|b end | mid | end |")
        assert "http://x/a|b" in rows[-1]
        assert rows[-1].count("│") == 2

    def test_math_pipe_in_cell(self):
        rows = plain_rows("| A | B |\n|---|---|\n| $a|b$ | 2 |")
        assert "a∣b" in rows[-1]
        assert rows[-1].count("│") == 1

    def test_br_in_cell_renders_two_lines(self):
        rows = markdown.render("| A | B |\n|---|---|\n| x<br>y | 2 |", 80)
        assert all("\x00" not in r for r in rows)
        plain = [ansi.strip_ansi(r) for r in rows]
        assert len(plain) == 4
        assert plain[2].startswith("x") and plain[3].startswith("y")

    def test_code_span_escaped_pipe_shows_pipe(self):
        rows = plain_rows("| A | B |\n|---|---|\n| `a\\|b` | 2 |")
        assert "a|b" in rows[-1]
        assert "a\\|b" not in rows[-1]

    def test_html_and_entity_in_cell(self):
        rows = plain_rows("| A | B |\n|---|---|\n| <b>bold</b> &amp; | 2 |")
        assert "bold &" in rows[-1]
        assert "<b>" not in rows[-1]

    def test_wide_table_wraps_instead_of_clipping(self):
        md = (
            "| Layer | Module | Capabilities |\n"
            "|---|---|---|\n"
            "| Input | `terminal.py` | Raw mode, alternate screen, bracketed paste, "
            "mouse support |\n"
            "| Menu/Picker | `menu.py` | three-col: label \\| description \\| "
            "metadata@right; scrollable |"
        )
        rows = plain_rows(md, cols=80)
        text = "\n".join(rows)
        assert "…" not in text
        assert all(len(r) <= 80 for r in rows)
        # Wrapped-off tails survive on continuation lines.
        assert "support" in text
        assert "scrollable" in text
        assert any("support" in r and r.count("│") == 2 for r in rows)

    def test_long_word_wraps_not_clipped(self):
        rows = plain_rows("| A | B |\n|---|---|\n| abcdefghijklmnop | x |", cols=10)
        text = "\n".join(rows)
        assert "…" not in text
        assert "mnop" in text

    def test_narrow_table_wraps_and_fits(self):
        rows = markdown.render(
            "| Aaaa | Bbbb | Cccc | Dddd |\n|---|---|---|---|\n| 1111 | 2222 | 3333 | 4444 |", 12
        )
        assert all(ansi.width(r) <= 12 for r in rows)
        text = "\n".join(ansi.strip_ansi(r) for r in rows)
        assert "11" in text and "444" in text

    def test_tiny_width_single_column_wraps(self):
        rows = markdown.render("| Abcdef |\n|---|\n| 123456 |", 2)
        assert all(ansi.width(r) <= 2 for r in rows)
        assert "56" in "\n".join(ansi.strip_ansi(r) for r in rows)

    def test_tab_in_cell_expands_and_aligns(self):
        rows = plain_rows("| A | B |\n|---|---|\n| x\ty | 2 |", cols=80)
        assert all("\t" not in r for r in rows)
        assert rows[1].index("┼") == rows[2].index("│")

    def test_nbsp_padding_survives_strip(self):
        rows = plain_rows("| A | B |\n|---|---|\n| \u00a0x\u00a0 | 2 |")
        assert "\u00a0x\u00a0" in rows[-1]

    def test_heading_with_pipe_terminates_table(self):
        rows = markdown.render("| A | B |\n|---|---|\n| 1 | 2 |\n# Head | ing", 80)
        plain = [ansi.strip_ansi(r) for r in rows]
        assert "Head | ing" in plain[-1]
        assert "│" not in plain[-1]
        assert "\x1b[1m" in rows[-1]

    def test_bullet_with_pipe_terminates_table(self):
        rows = plain_rows("| A | B |\n|---|---|\n| 1 | 2 |\n- bullet | item")
        assert any("•" in r and "bullet" in r for r in rows)
        assert not any(r.startswith("- bullet │") for r in rows)

    def test_indented_table_under_bullet_keeps_indent(self):
        rows = plain_rows("- item:\n  | A | B |\n  |---|---|\n  | 1 | 2 |")
        assert rows[1].startswith("  A")

    def test_streaming_widths_come_from_header(self):
        md = "| A | B |\n|---|---|\n| loooooooooong | 2 |"
        streamed = plain_rows(md, cols=80)
        # plain_rows goes through render(); exercise streaming directly.
        rows = [ansi.strip_ansi(r) for r in markdown.render(md, 80, streaming=True)]
        assert all(len(r) == 5 for r in rows)
        assert max(len(r) for r in streamed) > 5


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
