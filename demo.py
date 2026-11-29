"""Live LaTeX rendering demo for vx.tui.latex.

Run:
  uv run python demo.py

Shows every major LaTeX capability the renderer supports, streamed live in the
terminal. Press Ctrl-C to stop.
"""

from __future__ import annotations

import shutil
import sys
import time

from vx.tui.latex import preprocess_latex, render_display

# Each section: (title, [latex examples])
SECTIONS: list[tuple[str, list[str]]] = [
    (
        "Greek letters",
        [
            r"$\alpha \beta \gamma \delta \epsilon \varepsilon \zeta \eta$",
            r"$\theta \vartheta \iota \kappa \lambda \mu \nu \xi$",
            r"$\pi \varpi \rho \varrho \sigma \varsigma \tau \upsilon$",
            r"$\phi \varphi \chi \psi \omega$",
            r"$\Gamma \Delta \Theta \Lambda \Xi \Pi \Sigma \Upsilon \Phi \Psi \Omega$",
        ],
    ),
    (
        "Scripts, accents, decorations",
        [
            r"$x^2 + y_i + z^{n+1} + a^{i}_{j}$",
            r"$\hat{x} + \bar{y} + \vec{v} + \dot{z} + \ddot{q} + \tilde{a}$",
            r"$\overline{AB} + \underline{xy} + \widehat{xyz} + \widetilde{abc}$",
            r"$\overbrace{a+b+c}^{n} + \underbrace{x+y}_{k}$",
            r"$\overset{?}{=} + \underset{n}{\min} + \stackrel{def}{=}$",
            r"$\cancel{x} + \bcancel{y} + \xcancel{z} + \sout{old}$",
        ],
    ),
    (
        "Fractions, roots, binomials",
        [
            r"$\frac{a}{b} + \dfrac{1}{2} + \tfrac{x}{y} + \cfrac{1}{1+\frac{1}{2}}$",
            r"$\sqrt{x} + \sqrt[3]{y} + \sqrt[n]{z+1}$",
            r"$\binom{n}{k} = \frac{n!}{k!(n-k)!}$",
            r"${n \choose k}$, $\nicefrac{a}{b}$, $\sfrac{1}{2}$",
        ],
    ),
    (
        "Operators and relations",
        [
            r"$a \leq b \geq c \neq d \approx e \equiv f \sim g$",
            r"$A \subset B \subseteq C \supset D \supseteq E$",
            r"$\alpha \in \mathbb{R},\; x \notin \emptyset,\; A \ni a$",
            r"$A \cup B \cap C \setminus D$",
            r"$a \to b \leftarrow c \Rightarrow d \Leftarrow e \Leftrightarrow f$",
            r"$\mapsto,\; \hookrightarrow,\; \longrightarrow,\; \uparrow,\; \downarrow$",
            r"$\pm x \mp y,\; a \times b \div c,\; a \cdot b \circ c$",
        ],
    ),
    (
        "Big operators and limits",
        [
            r"$\sum_{i=1}^{n} i = \frac{n(n+1)}{2}$",
            r"$\prod_{i=1}^{n} x_i,\quad \coprod_i A_i$",
            r"$\int_0^1 x^2\,dx = \frac{1}{3}$",
            r"$\iint_D f\,dA,\quad \iiint_V g\,dV,\quad \oint_C F\cdot dr$",
            r"$\lim_{x\to 0}\frac{\sin x}{x}=1,\quad \sup S,\quad \inf S$",
            r"$\nabla \cdot F,\quad \partial_x f$",
        ],
    ),
    (
        "Matrices and environments",
        [
            r"$\begin{pmatrix} a & b \\ c & d \end{pmatrix}$",
            r"$\begin{bmatrix} 1 & 0 \\ 0 & 1 \end{bmatrix}$",
            r"$\begin{Bmatrix} x & y \\ z & w \end{Bmatrix}$",
            r"$\begin{vmatrix} a & b \\ c & d \end{vmatrix}$",
            r"$\begin{cases} x^2 & x > 0 \\ -x & x \leq 0 \end{cases}$",
            r"$\begin{aligned} a &= b + c \\ &= d + e \end{aligned}$",
        ],
    ),
    (
        "Math alphabets and text",
        [
            r"$\mathbb{R}, \mathbb{N}, \mathbb{Z}, \mathbb{Q}, \mathbb{C}$",
            r"$\mathcal{L}\{f(t)\},\; \mathcal{H},\; \mathcal{F}$",
            r"$\mathfrak{g},\; \mathfrak{su}(2)$",
            r"$\mathbf{x} + \boldsymbol{\alpha}$",
            r"$\mathrm{d}x,\; \text{if } x > 0$",
        ],
    ),
    (
        "Logic, sets, arrows, misc",
        [
            r"$\forall x \in X,\; \exists y : P(x,y)$",
            r"$\neg p \land q \lor r \implies s$",
            r"$\therefore,\; \because,\; \emptyset,\; \infty,\; \aleph_0$",
            r"$\angle ABC = 90^\circ,\; \triangle,\; \square$",
            r"$\ldots,\; \cdots,\; \vdots,\; \ddots$",
        ],
    ),
    (
        "Delimiters, boxes, spacing",
        [
            r"$\left(\frac{a}{b}\right),\; \left[\sum_i x_i\right],\; \left\{x\right\}$",
            r"$\langle x, y \rangle,\; \lfloor x \rfloor,\; \lceil y \rceil,\; |x|,\; \|v\|$",
            r"$\boxed{E = mc^2}$",
            r"$a\,b\;c\quad d\qquad e$",
        ],
    ),
    (
        "Functions and operators",
        [
            r"$\sin x + \cos y + \tan z$",
            r"$\log_a b,\; \ln x,\; \exp(x),\; \sqrt{x}$",
            r"$\max(a,b),\; \min(a,b),\; \gcd(m,n),\; \det(A)$",
            r"$\limsup_{n\to\infty} a_n,\; \liminf_{n\to\infty} a_n$",
        ],
    ),
]


def _hr(width: int, char: str = "─") -> str:
    return char * max(1, width)


def _clear() -> None:
    sys.stdout.write("\033[2J\033[H")
    sys.stdout.flush()


def _render_block(tex: str, width: int) -> str:
    try:
        out = preprocess_latex(tex, unicode=True)
    except Exception as exc:
        out = f"<error: {exc}>"
    return out


def _show_stream(sections: list[tuple[str, list[str]]], delay: float = 0.9) -> None:
    width = min(shutil.get_terminal_size((100, 30)).columns, 120)
    total = sum(len(items) for _, items in sections)
    seen = 0
    try:
        for sec_idx, (title, items) in enumerate(sections, 1):
            _clear()
            header = f" LaTeX Live Demo  [{sec_idx}/{len(sections)}] {title} "
            pad = max(0, width - len(header))
            print("\033[1;36m" + header + "─" * pad + "\033[0m")
            print("\033[2mCtrl-C to stop · streaming all renderable categories\033[0m\n")
            for tex in items:
                seen += 1
                print(f"\033[33m[{seen}/{total}]\033[0m \033[2m{tex}\033[0m")
                rendered = _render_block(tex, width)
                for line in rendered.splitlines():
                    print("  " + line)
                print()
                time.sleep(delay)
            print("\033[2m— section done, next in 1s —\033[0m")
            time.sleep(1.0)
        _clear()
        print("\033[1;32mAll sections rendered.\033[0m Press Ctrl-C earlier to stop anytime.")
    except KeyboardInterrupt:
        print("\n\033[33mStopped.\033[0m")


def main() -> None:
    _show_stream(SECTIONS, delay=0.8)


if __name__ == "__main__":
    main()
