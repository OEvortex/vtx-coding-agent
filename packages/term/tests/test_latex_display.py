"""ChatGPT-style display layout: matrices, cases and aligned systems as grids."""

import re

from ctx.term import markdown
from ctx.term.latex import preprocess_latex
from ctx.term.latex.display import DISPLAY_BREAK, render_display

_STRIP = re.compile(r"\x1b\[[0-9;]*m")


def _n(text: str) -> str:
    """Grid columns are padded with NBSP; read them back as plain spaces."""
    return text.replace("\u00a0", " ")


def rows_of(text: str, cols: int = 80) -> list[str]:
    return [_n(_STRIP.sub("", r)) for r in markdown.render(text, cols)]


def grid(tex: str) -> list[str] | None:
    lines = render_display(tex)
    return None if lines is None else [_n(line) for line in lines]


class TestMatrixGrid:
    def test_two_row_pmatrix(self):
        assert grid(r"\begin{pmatrix} 1 & 2 \\ 3 & 4 \end{pmatrix}") == ["⎛1  2⎞", "⎝3  4⎠"]

    def test_three_row_bmatrix_uses_middle_rail(self):
        lines = grid(r"\begin{bmatrix} a & b & c \\ d & e & f \\ g & h & i \end{bmatrix}")
        assert lines == ["⎡a  b  c⎤", "⎢d  e  f⎥", "⎣g  h  i⎦"]

    def test_vmatrix_uses_bars(self):
        assert grid(r"\begin{vmatrix} a & b \\ c & d \end{vmatrix}") == ["│a  b│", "│c  d│"]

    def test_columns_are_padded_to_a_shared_width(self):
        lines = render_display(r"\begin{matrix} x & 100 \\ longcell & y \end{matrix}")
        assert lines is not None
        # The second column starts at the same offset on both rows.
        assert lines[0].index("100") == lines[1].index("y")

    def test_array_drops_column_spec(self):
        assert grid(r"\begin{array}{cc} 1 & 2 \\ 3 & 4 \end{array}") == ["1  2", "3  4"]


class TestCasesGrid:
    def test_cases_behind_a_left_brace(self):
        lines = render_display(r"\begin{cases} x^2 & x \ge 0 \\ -x & \text{otherwise} \end{cases}")
        assert lines is not None and len(lines) == 2
        assert lines[0].startswith("⎧") and lines[1].startswith("⎩")
        assert "x ≥ 0" in lines[0] and "otherwise" in lines[1]

    def test_conditions_align(self):
        lines = render_display(r"\begin{cases} 1 & a \\ long & b \end{cases}")
        assert lines is not None
        # ``a`` and ``b`` sit in the same column.
        assert lines[0].index("a") == lines[1].index("b")


class TestAlignedGrid:
    def test_aligns_on_ampersand(self):
        lines = grid(r"\begin{aligned} x &= a + b \\ y &= c \end{aligned}")
        assert lines == ["x = a + b", "y = c"]

    def test_equalities_line_up(self):
        lines = render_display(r"\begin{align} a &= 1 \\ longer &= 2 \end{align}")
        assert lines is not None
        assert lines[0].index("=") == lines[1].index("=")

    def test_gather_lists_rows(self):
        assert grid(r"\begin{gather} a=b \\ c=d \end{gather}") == ["a=b", "c=d"]


class TestInlineFallback:
    def test_fractionless_display_is_not_a_grid(self):
        assert render_display(r"E = mc^2 + \sum_{i=1}^n x_i") is None

    def test_display_fraction_is_typeset(self):
        assert grid(r"\frac{a}{b}") == ["a", "─", "b"]

    def test_prose_is_not_a_grid(self):
        assert render_display("E = mc^2") is None


class TestSqrtDisplay:
    def test_radical_draws_a_vinculum(self):
        assert grid(r"\sqrt{x+1}") == [" ‾‾‾", "√x+1"]

    def test_root_index_sits_in_the_notch(self):
        assert grid(r"\sqrt[3]{x}") == ["³ ‾", " √x"]
        assert grid(r"\sqrt[10]{x}") == ["¹⁰ ‾", "  √x"]
        assert grid(r"\sqrt[n]{x}") == ["ⁿ ‾", " √x"]

    def test_radical_aligns_on_the_baseline(self):
        assert grid(r"y + \sqrt{x}") == ["     ‾", "y + √x"]

    def test_fraction_stacks_inside_the_radical(self):
        assert grid(r"\sqrt{\frac{a}{b}}") == [" ‾", "√a", "│─", "│b"]

    def test_radical_stacks_inside_a_fraction(self):
        assert grid(r"\frac{\sqrt{x}}{2}") == [" ‾", "√x", "──", "2"]

    def test_display_block_in_markdown(self):
        rows = rows_of(r"$$\sqrt{x+1}$$")
        assert rows == [" ‾‾‾", "√x+1"]

    def test_inline_radical_stays_compact(self):
        rows = rows_of(r"see $\sqrt{x+1}$ inline")
        joined = "\n".join(rows)
        assert "√(x+1)" in joined
        assert "‾" not in joined

    def test_bare_sqrt_without_argument_is_not_a_grid(self):
        assert render_display(r"\sqrt") is None


class TestMarkdownIntegration:
    def test_matrix_keeps_its_rows(self):
        text = "$$\\begin{pmatrix} a & b \\\\ c & d \\end{pmatrix}$$"
        rows = rows_of(text)
        joined = "\n".join(rows)
        assert "⎛a  b⎞" in joined and "⎝c  d⎠" in joined
        assert DISPLAY_BREAK not in joined

    def test_display_block_is_wrapped_in_blank_lines(self):
        text = "before\n\n$$\\begin{pmatrix} 1 & 2 \\\\ 3 & 4 \\end{pmatrix}$$\n\nafter"
        rows = rows_of(text)
        assert rows[0] == "before"
        assert "" in rows  # the display block is its own paragraph
        assert any("after" in r for r in rows)

    def test_inline_matrix_stays_compact(self):
        rows = rows_of(r"A = $\begin{pmatrix} 1 & 2 \\ 3 & 4 \end{pmatrix}$.")
        assert "(1, 2; 3, 4)" in "\n".join(rows)

    def test_display_fraction_stacks(self):
        rows = rows_of("$$\\frac{1}{2}$$")
        assert rows == ["1", "─", "2"]


def test_preprocess_uses_break_sentinel_for_display_environments():
    out = preprocess_latex("$$\\begin{pmatrix} 1 & 2 \\\\ 3 & 4 \\end{pmatrix}$$")
    assert DISPLAY_BREAK in out
    assert out.startswith("\n\n") and out.endswith("\n\n")


class TestPrefixedEnvironment:
    def test_label_hangs_the_matrix_under_it(self):
        lines = grid(r"A = \begin{pmatrix} 1 & 2 \\ 3 & 4 \end{pmatrix}")
        assert lines == ["A = ⎛1  2⎞", "    ⎝3  4⎠"]

    def test_markdown_keeps_the_hanging_indent(self):
        rows = rows_of("$$A = \\begin{pmatrix} 1 & 2 \\\\ 3 & 4 \\end{pmatrix}$$")
        joined = "\n".join(rows)
        assert joined.splitlines()[0].startswith("A = ⎛")
        assert joined.splitlines()[1].lstrip().startswith("⎝")


class TestBoxModel:
    """Unit tests for the KaTeX-style primitives in ``ctx.term.latex.boxes``."""

    def test_spacer_box_is_nbsp_glue(self):
        from ctx.term.latex.boxes import spacer_box

        box = spacer_box(3)
        assert box.width == 3
        assert box.lines == [" " * 3]
        assert spacer_box(0).width == 0

    def test_hbox_aligns_on_baseline(self):
        from ctx.term.latex.boxes import frac_box, hbox, text_box

        box = hbox([text_box("x"), frac_box(text_box("a"), text_box("b"))])
        assert box.height == 3
        # "x" sits on the fraction rule's row (the baseline).
        assert box.baseline == 1
        assert box.lines[1].startswith("x─")

    def test_delimited_box_stretches_parens(self):
        from ctx.term.latex.boxes import delimited_box, stack_box, text_box

        body = stack_box(text_box("top"), text_box("bot"))
        box = delimited_box(body)
        assert box.height == 2
        assert box.lines[0].startswith("⎛") and box.lines[0].endswith("⎞")
        assert box.lines[1].startswith("⎝") and box.lines[1].endswith("⎠")

    def test_delimited_box_keeps_body_baseline(self):
        from ctx.term.latex.boxes import delimited_box, frac_box, text_box

        body = frac_box(text_box("a"), text_box("b"))
        box = delimited_box(body)
        assert box.baseline == body.baseline
        assert box.width == body.width + 2

    def test_binomial_box_wraps_stack_in_parens(self):
        from ctx.term.latex.boxes import binomial_box, text_box

        box = binomial_box(text_box("n"), text_box("k"))
        assert box.height == 3  # top, rule, bottom — parens stretch across them
        assert box.lines[0] == "⎛n⎞"
        assert box.lines[1] == "⎜─⎟"
        assert box.lines[2] == "⎝k⎠"

    def test_binomial_without_parens_is_bare_stack(self):
        from ctx.term.latex.boxes import binomial_box, text_box

        box = binomial_box(text_box("n"), text_box("k"), parens=False)
        assert box.height == 3
        assert "─" in box.lines[1]

    def test_align_box_columns_line_up(self):
        from ctx.term.latex.boxes import align_box, text_box

        rows = [[text_box("x"), text_box("= 1")], [text_box("long"), text_box("= 2")]]
        box = align_box(rows)
        lines = [line.replace(" ", " ") for line in box.lines]
        assert lines[0].index("=") == lines[1].index("=")

    def test_align_box_handles_uneven_rows(self):
        from ctx.term.latex.boxes import align_box, text_box

        box = align_box([[text_box("a"), text_box("b")], [text_box("c")]])
        lines = [line.replace(" ", " ").rstrip() for line in box.lines]
        assert lines[0].startswith("a") and lines[1].startswith("c")
        assert len(box.lines) == 2

    def test_sqrt_box_vinculum_and_baseline(self):
        from ctx.term.latex.boxes import sqrt_box, text_box

        box = sqrt_box(text_box("x + 1"))
        lines = [line.replace("\u00a0", " ") for line in box.lines]
        assert lines == [" ‾‾‾‾‾", "√x + 1"]
        assert box.baseline == 1
        assert box.height == 2

    def test_sqrt_box_with_index_and_stacked_body(self):
        from ctx.term.latex.boxes import frac_box, sqrt_box, text_box

        box = sqrt_box(frac_box(text_box("a"), text_box("b")), "3")
        lines = [line.replace("\u00a0", " ") for line in box.lines]
        assert lines == ["3 ‾", " √a", " │─", " │b"]
        assert box.baseline == 2

    def test_vbox_stacks_with_gap(self):
        from ctx.term.latex.boxes import text_box, vbox

        box = vbox([text_box("a"), text_box("b")], gap=1)
        assert box.height == 3
        assert box.baseline == 2
        assert [line.strip() for line in box.lines] == ["a", "", "b"]
