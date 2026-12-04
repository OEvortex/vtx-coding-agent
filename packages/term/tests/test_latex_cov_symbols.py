"""Coverage for commands added in the single-pass latex.py rewrite."""

import pytest
from ctx.code.tui.latex import preprocess_latex


class TestBoldMath:
    def test_mathbf_letters(self):
        assert preprocess_latex(r"$\mathbf{x}$") == "𝐱"
        assert preprocess_latex(r"$\mathbf{ABC}$") == "𝐀𝐁𝐂"

    def test_mathbf_digits_and_mix(self):
        assert preprocess_latex(r"$\mathbf{abc123}$") == "𝐚𝐛𝐜𝟏𝟐𝟑"

    def test_bold_variants(self):
        assert preprocess_latex(r"$\boldsymbol{v} + \bm{w} + \pmb{u}$") == "𝐯 + 𝐰 + 𝐮"

    def test_mathbf_subscript_and_frac(self):
        assert preprocess_latex(r"$\mathbf{v}_i$") == "𝐯ᵢ"
        assert preprocess_latex(r"$\frac{\mathbf{x}}{2}$") == "𝐱/2"

    def test_boldsymbol_greek_passthrough(self):
        assert preprocess_latex(r"$\boldsymbol{\alpha}$") == "α"


class TestPhantom:
    def test_phantom_preserves_width(self):
        assert preprocess_latex(r"$x\phantom{yy}z$") == "x  z"
        assert preprocess_latex(r"$a\phantom{x}b$") == "a b"

    def test_phantom_only_collapses_at_boundary(self):
        assert preprocess_latex(r"$\phantom{x}a$") == "a"
        assert preprocess_latex(r"$\phantom{ab}$") == ""

    def test_hphantom_vphantom(self):
        assert preprocess_latex(r"$a\hphantom{x}b$") == "a b"
        assert preprocess_latex(r"$a\vphantom{x}b$") == "ab"


class TestAccents:
    def test_basic_accents_no_stray_space(self):
        assert preprocess_latex(r"$\hat{x}$") == "x̂"
        assert preprocess_latex(r"$\tilde{a}$") == "ã"
        assert preprocess_latex(r"$\vec{v}$") == "v⃗"
        assert preprocess_latex(r"$\overline{y}$") == "y̅"
        assert preprocess_latex(r"$\acute{a}$") == "á"
        assert preprocess_latex(r"$\ddot{x}$") == "ẍ"

    def test_more_accents(self):
        assert preprocess_latex(r"$\grave{a}$") == "à"
        assert preprocess_latex(r"$\check{a}$") == "ǎ"
        assert preprocess_latex(r"$\breve{a}$") == "ă"
        assert preprocess_latex(r"$\mathring{a}$") == "å"
        assert preprocess_latex(r"$\dddot{x}$") == "x⃛"
        assert preprocess_latex(r"$\ddddot{x}$") == "x⃜"

    def test_wide_accents(self):
        assert preprocess_latex(r"$\widehat{AB}$") == "AB̂"
        assert preprocess_latex(r"$\widecheck{AB}$") == "AB̌"

    def test_brace_labels(self):
        assert preprocess_latex(r"$\overbrace{a+b}^{n}$") == "a+b^(n)"
        assert preprocess_latex(r"$\underbrace{n}_{k}$") == "n_(k)"


class TestCasesBraceDirection:
    def test_rcases_right_brace(self):
        assert preprocess_latex(r"$\begin{rcases} a & x>0 \\ -a & x<0 \end{rcases}$") == (
            "}a | x>0; -a | x<0"
        )

    def test_lcases_left_brace(self):
        assert preprocess_latex(r"$\begin{lcases} a & b \end{lcases}$") == "{a | b"

    def test_dcases_and_scases(self):
        assert preprocess_latex(r"$\begin{dcases} a & b \end{dcases}$") == "a | b"
        assert preprocess_latex(r"$\begin{scases} a & b \end{scases}$") == "a | b"


class TestGenfrac:
    def test_genfrac_five_arg(self):
        assert preprocess_latex(r"$\genfrac{(}{)}{0pt}{}{a}{b}$") == "(a/b)"

    def test_genfrac_six_arg(self):
        assert preprocess_latex(r"$\genfrac{[}{]}{1pt}{0}{n}{k}$") == "[n/k]"
        assert preprocess_latex(r"$\genfrac{(}{)}{0pt}{}{n}{k}$") == "(n/k)"


class TestSqrtIndex:
    def test_sqrt_cube(self):
        assert preprocess_latex(r"$\sqrt[3]{x}$") == "³√(x)"

    def test_sqrt_symbolic_index(self):
        assert preprocess_latex(r"$\sqrt[n]{x}$") == "ⁿ√(x)"

    def test_sqrt_nested_frac(self):
        assert preprocess_latex(r"$\sqrt{\frac{a}{b}}$") == "√(a/b)"


class TestInfixChoose:
    def test_choose_braced(self):
        assert preprocess_latex(r"${n \choose k}$") == "C(n, k)"
        assert preprocess_latex(r"$n {k \choose r}$") == "n C(k, r)"

    def test_choose_bare(self):
        assert preprocess_latex(r"$x \choose k$") == "C(x, k)"

    def test_atop_and_over(self):
        assert preprocess_latex(r"$a \atop b$") == "a/b"
        assert preprocess_latex(r"$x \over y$") == "x/y"
        assert preprocess_latex(r"$a\over b$") == "a/b"


class TestFracFamily:
    def test_dfrac_tfrac_cfrac(self):
        assert preprocess_latex(r"$\dfrac{a}{b} \tfrac{a}{b} \cfrac{a}{b}$") == ("a/b a/b a/b")

    def test_nicefrac_sfrac(self):
        assert preprocess_latex(r"$\nicefrac{a}{b}$") == "a/b"
        assert preprocess_latex(r"$\sfrac{a}{b}$") == "a/b"

    def test_binom_variants(self):
        assert preprocess_latex(r"$\dbinom{n}{k} \tbinom{n}{k}$") == "C(n, k) C(n, k)"

    def test_frac_unbraced_args(self):
        assert preprocess_latex(r"$\frac12$") == "1/2"


class TestNotMap:
    def test_not_relations(self):
        assert preprocess_latex(r"$\not=$") == "≠"
        assert preprocess_latex(r"$\not\leq$") == "≰"
        assert preprocess_latex(r"$\not\Rightarrow$") == "⇏"
        assert preprocess_latex(r"$\not\in$") == "∉"

    def test_dedicated_negated_symbols(self):
        assert preprocess_latex(r"$a \nprec b \nsucc c \nmodels d$") == "a ⊀ b ⊁ c ⊭ d"

    def test_not_prec(self):
        assert preprocess_latex(r"$\not\prec$") == "⊀"


class TestSubstack:
    def test_substack_rows(self):
        assert preprocess_latex(r"$\substack{a\\b\\c}$") == "a; b; c"
        assert preprocess_latex(r"$\substack{a+b\\c+d}$") == "a+b; c+d"


class TestOperatorname:
    def test_operatorname_star(self):
        assert preprocess_latex(r"$\operatorname*{arg\,min}$") == "arg min"
        assert preprocess_latex(r"$\operatorname*{min}$") == "min"

    def test_operatorname_limits(self):
        assert preprocess_latex(r"$\operatorname*{arg\,min}_{x}$") == "arg minₓ"
        assert preprocess_latex(r"$\operatorname*{lim}_{x\to0}$") == "lim_(x→0)"

    def test_operatorname_plain(self):
        assert preprocess_latex(r"$\operatorname{sgn}(x)$") == "sgn(x)"
        assert preprocess_latex(r"$\operatorname{arg\,min}$") == "arg min"


class TestTextRecursion:
    def test_text_processes_commands(self):
        assert preprocess_latex(r"$\text{the \alpha cost}$") == "the α cost"
        assert preprocess_latex(r"$\textbf{bold}$") == "bold"

    @pytest.mark.xfail(reason="nested $ inside \\text{} corrupts output")
    def test_text_nested_dollar(self):
        assert preprocess_latex(r"$\text{if $x>0$}$") == "if x>0"


class TestSymbolTables:
    def test_delimiter_symbols(self):
        assert preprocess_latex(r"$\|x\|$") == "‖x‖"
        assert preprocess_latex(r"$\Vert x \Vert$") == "‖ x ‖"
        assert preprocess_latex(r"$\lVert x \rVert$") == "‖ x ‖"
        assert preprocess_latex(r"$\vert x \lvert$") == "| x |"
        assert preprocess_latex(r"$\vert x \rvert$") == "| x |"
        assert preprocess_latex(r"$\lbrack x \rbrack$") == "[ x ]"
        assert preprocess_latex(r"$\Uparrow \Downarrow$") == "⇑ ⇓"

    def test_lbrace_rbrace(self):
        assert preprocess_latex(r"$\lbrace x \rbrace$") == "{ x }"

    def test_arrows(self):
        assert preprocess_latex(r"$a \longleftrightarrow b$") == "a ⟷ b"
        assert preprocess_latex(r"$a \impliedby b$") == "a ⇐ b"
        assert preprocess_latex(r"$a \mapsfrom b$") == "a ↤ b"
        assert (
            preprocess_latex(
                r"$\upuparrows \downdownarrows \leftrightarrows "
                r"\rightleftarrows \leftleftarrows \rightrightarrows$"
            )
            == "⇈ ⇊ ⇆ ⇄ ⇇ ⇉"
        )
        assert preprocess_latex(r"$\Lleftarrow \Rrightarrow$") == "⇚ ⇛"

    def test_relations(self):
        assert preprocess_latex(r"$a \prec b \succ c$") == "a ≺ b ≻ c"
        assert preprocess_latex(r"$a \uplus b \amalg c \minus d$") == "a ⊎ b ⨿ c − d"
        assert preprocess_latex(r"$a \lhd b \rhd c \unlhd d \unrhd e \owns f$") == (
            "a ⊲ b ⊳ c ⊴ d ⊵ e ∋ f"
        )
        assert preprocess_latex(r"$a \eqsim b \eqapprox c \nmodels d \Join e \coloneqq f$") == (
            "a ≃ b ≊ c ⊭ d ⋈ e := f"
        )

    def test_misc_symbols(self):
        assert preprocess_latex(r"$\colon \coloneqq \eqcolon \asymp$") == "∶ := ≕ ≍"
        assert preprocess_latex(
            r"$\sqcap \sqcup \intercal \diamond \centerdot \bowtie \bigcirc$"
        ) == ("⊓ ⊔ ⊺ ⋄ ⋅ ⋈ ○")
        assert preprocess_latex(r"$\bigodot \bigoplus \bigotimes \doublebarwedge$") == ("⨀ ⨁ ⨂ ⩞")
        assert preprocess_latex(r"$\therefore \because \angle \measuredangle$") == "∴ ∵ ∠ ∡"
        assert preprocess_latex(r"$\leqslant \geqslant \preceq \succeq$") == "⩽ ⩾ ⪯ ⪰"
        assert preprocess_latex(r"$\imath \jmath \eth \digamma \backepsilon$") == "ı ȷ ð ϝ ϶"


class TestPassthroughCommands:
    def test_mathnormal(self):
        assert preprocess_latex(r"$\mathnormal{x} + \mathcal{L}$") == "x + ℒ"

    def test_math_clap_family(self):
        assert preprocess_latex(r"$\mathclap{x} \mathllap{y} \mathrlap{z}$") == "x y z"

    def test_text_alphabets(self):
        assert preprocess_latex(r"$\mathrm{max} x$") == "max x"
        assert preprocess_latex(r"$\mathit{abc} \mathsf{A} \mathtt{1}$") == "abc A 1"
        assert preprocess_latex(r"$\mathfrak{g}$") == "𝔤"
        assert preprocess_latex(r"$\mathbb{R}^n$") == "ℝⁿ"


class TestCiteKetSpacing:
    def test_cite_dropped(self):
        assert preprocess_latex(r"$see \cite{foo} and \citet{bar} done$") == "see and done"

    def test_citep_optional_args(self):
        assert preprocess_latex(r"$\citep[see][p.1]{x}$") == ""

    def test_ket_bra_braket(self):
        assert preprocess_latex(r"$\ket{\psi}$") == "|ψ⟩"
        assert preprocess_latex(r"$\bra{\phi}$") == "⟨φ|"
        assert preprocess_latex(r"$\braket{a}{b}$") == "⟨a|b⟩"
        assert preprocess_latex(r"$\Braket{a}{b}$") == "⟨a|b⟩"
        assert preprocess_latex(r"$\ket{\alpha}$") == "|α⟩"
        assert preprocess_latex(r"$\braket{\psi}{\phi}$") == "⟨ψ|φ⟩"

    def test_ket_with_superscript(self):
        assert preprocess_latex(r"$\ket{\psi}^{\dagger}$") == "|ψ⟩^†"

    def test_spacing_commands(self):
        assert preprocess_latex(r"$\negthinspace x\thickspace y$") == "x y"
        assert preprocess_latex(r"$a\,b\;c\:d\ e$") == "a b c d e"
        assert preprocess_latex(r"$x\!y$") == "xy"
        assert preprocess_latex(r"$x\quad y$") == "x y"
        assert preprocess_latex(r"$x\qquad y$") == "x y"

    def test_mspace(self):
        assert preprocess_latex(r"$a\mspace{2mu}b$") == "a b"
        assert preprocess_latex(r"$\mspace{1em}$") == ""

    def test_neg_space_commands(self):
        assert preprocess_latex(r"$\negmedspace\negthickspace x$") == "x"
        assert preprocess_latex(r"$\negthinspace\negmedspace\negthickspace$") == ""
