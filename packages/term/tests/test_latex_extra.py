"""Tests for extended LaTeX preprocessor capabilities."""

import pytest
from ctx.code.tui.latex import preprocess_latex


class TestMathAlphabets:
    r"""Test math alphabet rendering: \mathbb, \mathcal, \mathfrak, \mathscr, \mathbf."""

    def test_mathbb_r(self):
        assert preprocess_latex(r"$\mathbb{R}$") == "ℝ"

    def test_mathcal_l(self):
        assert preprocess_latex(r"$\mathcal{L}$") == "ℒ"

    def test_mathfrak_g(self):
        assert preprocess_latex(r"$\mathfrak{g}$") == "𝔤"

    def test_mathscr_l(self):
        assert preprocess_latex(r"$\mathscr{L}$") == "ℒ"

    @pytest.mark.xfail(reason="\\mathbf currently strips to plain text; desired bold math output")
    def test_mathbf_x(self):
        r"""\mathbf{x} should render a bold-style x."""
        out = preprocess_latex(r"$\mathbf{x}$")
        # Desired: bold math x (𝐱, U+1D431). Current renderer strips to plain x.
        assert out == "𝐱"


class TestNotAndCancel:
    """Test \\not, \\cancel, \\boxed composition."""

    def test_not_in(self):
        assert preprocess_latex(r"$\not\in$") == "∉"

    def test_not_equals(self):
        assert preprocess_latex(r"$\not=$") == "≠"

    def test_cancel_x(self):
        assert preprocess_latex(r"$\cancel{x}$") == "x̸"

    def test_boxed_e_mc2(self):
        assert preprocess_latex(r"$\boxed{E=mc^2}$") == "[E=mc²]"

    def test_xrightarrow_f(self):
        r"""\xrightarrow{f} -> --f-->"""
        assert preprocess_latex(r"$\xrightarrow{f}$") == "--f-->"

    def test_overset(self):
        r"""\overset{?}{=} -> =^(?)"""
        assert preprocess_latex(r"$\overset{?}{=}$") == "=^(?)"

    def test_underset(self):
        r"""\underset{x}{min} -> min_(x)"""
        assert preprocess_latex(r"$\underset{x}{min}$") == "min_(x)"

    def test_substack(self):
        r"""\substack{a\\b} -> a; b"""
        assert preprocess_latex(r"$\substack{a\\b}$") == "a; b"

    @pytest.mark.xfail(
        reason="\\phantom currently collapses width; desired space-preserving output"
    )
    def test_phantom_xx(self):
        r"""\phantom{xx} should preserve horizontal width."""
        out = preprocess_latex(r"$a\phantom{xx}b$")
        # Desired: two-space gap. Current renderer drops phantom content entirely.
        assert out == "a  b"


class TestEnvironments:
    """Test LaTeX math environments."""

    def test_equation_env_inline(self):
        r"""$\begin{equation}x=1\end{equation}$ -> x=1"""
        assert preprocess_latex(r"$\begin{equation}x=1\end{equation}$") == "x=1"

    def test_gather_env(self):
        r"""$\begin{gather}a\\b\end{gather}$ -> a ; b"""
        assert preprocess_latex(r"$\begin{gather}a\\b\end{gather}$") == "a ; b"

    def test_split_env(self):
        r"""$\begin{split}a=b\\c=d\end{split}$ -> a=b ; c=d"""
        assert preprocess_latex(r"$\begin{split}a=b\\c=d\end{split}$") == "a=b ; c=d"


class TestASCIIFallback:
    """Test unicode=False ASCII fallback."""

    def test_unicode_false_x2_yi(self):
        r"""preprocess_latex(r'$x^2+y_i$', unicode=False) -> ASCII-safe output."""
        out = preprocess_latex(r"$x^2+y_i$", unicode=False)
        assert out == "x^2+y_i"

    def test_unicode_false_alpha_beta(self):
        r"""$\alpha+\beta$ with unicode=False -> alpha+beta."""
        out = preprocess_latex(r"$\alpha+\beta$", unicode=False)
        assert out == "alpha+beta"

    def test_unicode_false_sum(self):
        r"""$\sum$ with unicode=False -> sum."""
        out = preprocess_latex(r"$\sum$", unicode=False)
        assert out == "sum"


class TestSqrtIndex:
    """Test \\sqrt[n]{x} indexing."""

    def test_sqrt3_x(self):
        assert preprocess_latex(r"$\sqrt[3]{x}$") == "³√(x)"
