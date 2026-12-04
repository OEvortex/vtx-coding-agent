"""ASCII fallback (unicode=False): symbol names, scripts, accents, known gaps."""

from ctx.code.tui.latex import preprocess_latex


def ascii_latex(text: str) -> str:
    return preprocess_latex(text, unicode=False)


class TestGreekAndOperators:
    def test_greek_letters(self):
        assert ascii_latex(r"$\alpha + \beta + \gamma$") == "alpha + beta + gamma"

    def test_greek_in_text(self):
        assert ascii_latex(r"$\Delta \theta \lambda$") == "Delta theta lambda"

    def test_relations(self):
        assert ascii_latex(r"$\neq \leq \geq$") == "!= <= >="

    def test_arrows(self):
        assert ascii_latex(r"$\to \Rightarrow \leftarrow \leftrightarrow$") == ("-> => <- <->")

    def test_operators(self):
        assert ascii_latex(r"$\pm \mp \times \div \cdot \sum$") == ("+/- -/+ x / * sum")

    def test_in_and_not(self):
        assert ascii_latex(r"$\in \notin$") == "in not in"

    def test_infty_and_emptyset(self):
        assert ascii_latex(r"$\infty \emptyset$") == "inf {}"


class TestAlphabetsAndScripts:
    def test_mathbb(self):
        assert ascii_latex(r"$\mathbb{R} \mathcal{L} \mathfrak{g}$") == "R L g"

    def test_mathbf(self):
        assert ascii_latex(r"$\mathbf{x} + \mathit{y}$") == "x + y"

    def test_simple_scripts(self):
        assert ascii_latex(r"$x^2 + y_i$") == "x^2 + y_i"

    def test_grouped_superscript(self):
        assert ascii_latex(r"$x^{n+1}$") == "x^(n+1)"

    def test_grouped_subscript(self):
        assert ascii_latex(r"$x_{i+1}$") == "x_(i+1)"

    def test_multi_digit_grouped_script(self):
        assert ascii_latex(r"$x^{10}$") == "x^(10)"

    def test_stacked_scripts(self):
        assert ascii_latex(r"$a^{i}_{j}$") == "a^i_j"


class TestRootsFractions:
    def test_frac(self):
        assert ascii_latex(r"$\frac{a}{b}$") == "a/b"

    def test_frac_complex(self):
        assert ascii_latex(r"$\frac{\alpha+\beta}{x_1}$") == "(alpha+beta)/(x_1)"

    def test_sqrt(self):
        assert ascii_latex(r"$\sqrt{x}$") == "sqrt(x)"

    def test_sqrt_nth(self):
        assert ascii_latex(r"$\sqrt[3]{x}$") == "^3sqrt(x)"


class TestPreviouslyMappedSymbols:
    def test_eth_digamma_angle(self):
        assert ascii_latex(r"$\eth \digamma \angle$") == "eth digamma angle"

    def test_therefore_because(self):
        assert ascii_latex(r"$\therefore \because$") == "therefore because"

    def test_colon_and_relations(self):
        assert ascii_latex(r"$\colon \succeq \leqslant \geqslant$") == (": >= <= >=")

    def test_intercal_diamond(self):
        assert ascii_latex(r"$\intercal \diamond$") == "intercal <>"

    def test_centerdot_bowtie_bigcirc(self):
        assert ascii_latex(r"$\centerdot \bowtie \bigcirc$") == "* <> o"

    def test_big_operators(self):
        assert ascii_latex(r"$\bigodot \bigoplus \bigotimes \doublebarwedge$") == (
            "bigodot big(+) big(x) &&"
        )

    def test_imath_jmath(self):
        assert ascii_latex(r"$\imath \jmath \backepsilon \measuredangle$") == (
            "i j backepsilon measuredangle"
        )

    def test_colon_variants(self):
        assert ascii_latex(r"$\colonapprox \eqcolon \asymp \preceq$") == (":~= =: ~= <=")


class TestAccents:
    def test_accents_keep_base_letters(self):
        assert ascii_latex(r"$\hat{x}\vec{a}\overline{y}$") == "xay"

    def test_bar_dot(self):
        assert ascii_latex(r"$\bar{x} + \dot{y}$") == "x + y"


class TestDelimiters:
    def test_display_math(self):
        assert ascii_latex(r"$$\alpha$$") == "\n\nalpha\n\n"

    def test_paren_delimiters(self):
        assert ascii_latex(r"\(x+y\)") == "x+y"

    def test_plain_text_untouched(self):
        text = "no math $5 and $10"
        assert ascii_latex(text) == text

    def test_text_command(self):
        assert ascii_latex(r"$\text{hello world} + y$") == "hello world + y"


class TestNewSymbolAsciiMappings:
    """Symbols added in the rewrite that previously degraded to '?'."""

    def test_double_vertical_line(self):
        assert ascii_latex(r"$\Vert x \rVert$") == "|| x ||"

    def test_bar_bar(self):
        assert ascii_latex(r"$\|x\|$") == "||x||"

    def test_prec(self):
        assert ascii_latex(r"$a \prec b$") == "a < b"

    def test_minus(self):
        assert ascii_latex(r"$a \minus b$") == "a - b"

    def test_uplus(self):
        assert ascii_latex(r"$a \uplus b$") == "a u+ b"

    def test_vmatrix_ascii(self):
        out = ascii_latex(r"$\begin{Vmatrix} a & b \\ c & d \end{Vmatrix}$")
        assert out == "||a, b; c, d||"
