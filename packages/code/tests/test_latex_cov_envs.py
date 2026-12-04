"""LaTeX environment coverage: generic env args, matrix internals, unknown envs."""

import pytest
from ctx.code.tui.latex import preprocess_latex


class TestGenericEnvArgs:
    """Generic math envs take no brace args; a leading group is body, not an arg."""

    def test_equation_with_leading_group(self):
        assert preprocess_latex(r"$\begin{equation} {a+b} \end{equation}$") == "a+b"

    def test_equation_bare(self):
        assert preprocess_latex(r"\begin{equation} a+b \end{equation}") == "a+b"

    def test_equation_with_cases_inside(self):
        out = preprocess_latex(r"$\begin{equation}\begin{cases}a&b\end{cases}\end{equation}$")
        assert out == "a | b"

    def test_align_cases_first_row_not_eaten(self):
        out = preprocess_latex(
            r"$\begin{align} \begin{cases} a & b \end{cases} \\ c=d \end{align}$"
        )
        assert out == "a | b ; c=d"

    def test_equation_with_matrix_inside(self):
        out = preprocess_latex(
            r"$\begin{equation}\begin{pmatrix} a & b \\ c & d \end{pmatrix}\end{equation}$"
        )
        assert out == "(a, b; c, d)"

    def test_equation_multiline_body(self):
        out = preprocess_latex(r"$\begin{equation} a=b \\ c=d \end{equation}$")
        assert out == "a=b ; c=d"


class TestMatrixInternals:
    def test_hline_stripped(self):
        out = preprocess_latex(r"$\begin{pmatrix} a & b \\hline c & d \end{pmatrix}$")
        assert out == "(a, b; c, d)"

    def test_cline_stripped(self):
        out = preprocess_latex(r"$\begin{pmatrix} a & b \\cline{1-2} c & d \end{pmatrix}$")
        assert out == "(a, b; c, d)"

    def test_row_spacing_bracket_stripped(self):
        out = preprocess_latex(r"$\begin{pmatrix} a & b \\[2pt] c & d \end{pmatrix}$")
        assert out == "(a, b; c, d)"

    def test_row_spacing_in_array(self):
        out = preprocess_latex(r"$\begin{array}{cc} a & b \\[1em] c & d \end{array}$")
        assert out == "[a, b; c, d]"

    def test_row_spacing_in_matrix_env(self):
        out = preprocess_latex(r"$\begin{matrix} a & b \\[3pt] c & d \end{matrix}$")
        assert out == "a, b; c, d"

    def test_noalign_stripped(self):
        out = preprocess_latex(
            r"$\begin{pmatrix} a & b \\noalign{\vspace{1pt}} c & d \end{pmatrix}$"
        )
        assert out == "(a, b; c, d)"

    def test_nested_pmatrix(self):
        out = preprocess_latex(
            r"$\begin{pmatrix} \begin{pmatrix} a & b \end{pmatrix} & c \end{pmatrix}$"
        )
        assert out == "((a, b), c)"


class TestIntertextAndShove:
    def test_intertext_unwrapped(self):
        out = preprocess_latex(r"$\begin{align} a=b \intertext{because} \\ c=d \end{align}$")
        assert out == "a=b because ; c=d"

    def test_shortintertext_unwrapped(self):
        out = preprocess_latex(r"$\begin{align} a=b \shortintertext{note} \\ c=d \end{align}$")
        assert out == "a=b note ; c=d"

    def test_shoveleft_unwrapped(self):
        out = preprocess_latex(r"$\begin{multline} a=b \\ \shoveleft{c=d} \end{multline}$")
        assert out == "a=b ; c=d"


class TestUnknownEnvs:
    def test_figure_unwrapped(self):
        assert preprocess_latex(r"\begin{figure}[h] some text \end{figure}") == " some text "

    def test_table_unwrapped(self):
        assert preprocess_latex(r"\begin{table} rows \end{table}") == " rows "

    def test_center_unwrapped(self):
        assert preprocess_latex(r"\begin{center} centered \end{center}") == " centered "

    def test_minipage_unwrapped(self):
        assert preprocess_latex(r"\begin{minipage}{3cm} mini \end{minipage}") == " mini "

    def test_footnote_unwrapped(self):
        assert preprocess_latex(r"\begin{footnote}{hi} text \end{footnote}") == " text "

    def test_verbatim_body_kept(self):
        # Body is unwrapped; inline $x$ inside still converts (known limitation).
        assert preprocess_latex(r"\begin{verbatim} raw $x$ \end{verbatim}") == " raw x "


class TestCasesVariants:
    def test_cases_plain(self):
        assert preprocess_latex(r"$\begin{cases} a & b \\ c & d \end{cases}$") == "a | b; c | d"

    def test_dcases(self):
        out = preprocess_latex(r"$\begin{dcases} a & x>0 \\ b & x<0 \end{dcases}$")
        assert out == "a | x>0; b | x<0"

    @pytest.mark.xfail(reason="rcases emits braces in wrong positions")
    def test_rcases_right_brace(self):
        out = preprocess_latex(r"$\begin{rcases} a & x>0 \\ b & x<0 \end{rcases}$")
        assert out == "}a | x>0; b | x<0"

    @pytest.mark.xfail(reason="lcases emits no { brace")
    def test_lcases_left_brace(self):
        out = preprocess_latex(r"$\begin{lcases} a & x>0 \end{lcases}$")
        assert out == "{a | x>0"


class TestStarredAndMiscEnvs:
    def test_align_star(self):
        out = preprocess_latex(r"$\begin{align*} a&=b \\ c&=d \end{align*}$")
        assert out == "a =b ; c =d"

    def test_gather_star(self):
        out = preprocess_latex(r"$\begin{gather*} a=b \\ c=d \end{gather*}$")
        assert out == "a=b ; c=d"

    def test_multline_star(self):
        out = preprocess_latex(r"$\begin{multline*} a=b \\ c=d \end{multline*}$")
        assert out == "a=b ; c=d"

    def test_equation_star(self):
        assert preprocess_latex(r"\begin{equation*} x \end{equation*}") == "x"

    def test_gathered(self):
        out = preprocess_latex(r"$\begin{gathered} a=b \\ c=d \end{gathered}$")
        assert out == "a=b ; c=d"

    def test_split(self):
        out = preprocess_latex(r"$\begin{split} a&=b \\ &=c \end{split}$")
        assert out == "a =b ; =c"


class TestDelimiterAndFenceEdges:
    def test_crlf_fence_math_after_converts(self):
        out = preprocess_latex("```\r\ncode\r\n```\r\n$y^2$")
        assert out == "```\r\ncode\r\n```\r\ny²"

    def test_mixed_ending_fence(self):
        out = preprocess_latex("```\n$x$\n```\r\n$y^2$")
        assert out == "```\n$x$\n```\r\ny²"

    def test_multiline_inline_paren(self):
        assert preprocess_latex("\\(a\nb\\)") == "a\nb"

    def test_nested_matrix_in_cases(self):
        out = preprocess_latex(
            r"$\begin{cases} \begin{pmatrix} a & b \\ c & d \end{pmatrix} & x>0 \end{cases}$"
        )
        assert out == "(a, b; c, d) | x>0"
