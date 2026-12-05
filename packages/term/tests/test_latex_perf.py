"""Benchmark/regression tests for preprocess_latex performance."""

import timeit

from ctx.term.latex import preprocess_latex

# A realistic ~450 char chunk of markdown with mixed inline/display math.
CORPUS = r"""# Markov Chains

Let $\pi$ be a stationary distribution. Then $\sum_i \pi_i P_{ij} = \pi_j$
for each state $j$.

$$E = mc^2$$

The matrix
$$\begin{pmatrix} a & b \\ c & d \end{pmatrix}$$
is invertible when $\alpha \neq \beta$ and $\det A = \frac{a+d}{bc}$.

$$\begin{cases}
    x^2 & \text{if } x \geq 0 \\
    -x  & \text{otherwise}
\end{cases}$$

We have $\sqrt{x^2 + y^2} \leq \frac{1}{\gamma}(\alpha + \beta)$ and
$e^{i\pi} + 1 = 0$.

\begin{theorem}
Every finite group has a Sylow $p$-subgroup.
\begin{proof}
Count the subsets of size $p^n$.
\end{proof}
\end{theorem}

More prose: the integral $\int_0^1 x^2\,dx = \frac{1}{3}$ and
$\lim_{n \to \infty} (1 + \tfrac{1}{n})^n = e$.
"""


def test_preprocess_latex_performance() -> None:
    """Corpus of ~450 chars should preprocess quickly; threshold is loose."""
    elapsed = timeit.timeit(lambda: preprocess_latex(CORPUS), number=200)
    per_call_ms = elapsed / 200 * 1000
    print(
        f"\npreprocess_latex corpus: {elapsed:.3f}s for 200 calls "
        f"({per_call_ms:.2f} ms/call, {len(CORPUS)} chars)"
    )
    # Baseline pre-optimization: ~68 ms/call (13.6s/200 calls). Loose bound.
    assert elapsed < 20.0, f"200 calls took {elapsed:.2f}s"


def test_preprocess_latex_pathological() -> None:
    """Many inline maths / deep nesting must complete without hanging."""
    many_inline = " ".join(r"$\alpha_i \neq \beta_j$" for i in range(500))
    out = preprocess_latex(many_inline)
    assert isinstance(out, str) and len(out) > 0

    deeply_nested = "{" * 200 + "x" + "}" * 200
    out = preprocess_latex(deeply_nested)
    assert isinstance(out, str) and len(out) > 0


def test_preprocess_latex_unmatched_dollars() -> None:
    """Thousands of unmatched ``$`` must not rescan the line per opener.

    The regex form cost ~600 ms for 2,000 ``$1 $2 ...`` tokens (quadratic in
    the line) and re-ran on the whole reply every streamed frame -- the TUI
    froze while the SDK streamed on. The linear scan takes milliseconds.
    """
    text = " ".join(f"${i}" for i in range(6000))
    started = timeit.default_timer()
    out = preprocess_latex(text)
    elapsed = timeit.default_timer() - started
    assert isinstance(out, str) and len(out) > 0
    assert elapsed < 2.0, f"unmatched-$ preprocess took {elapsed:.2f}s"


def test_preprocess_latex_scaling() -> None:
    """10x input should not blow up super-linearly (catches quadratic scans)."""
    small = CORPUS
    large = CORPUS * 10

    t_small = timeit.timeit(lambda: preprocess_latex(small), number=50)
    t_large = timeit.timeit(lambda: preprocess_latex(large), number=50)

    # Per-unit work for 10x input may be up to ~3x the 1x work (generous).
    ratio = (t_large / 50) / (t_small / 50)
    print(
        f"\nscaling: 1x={t_small / 50 * 1000:.2f}ms 10x={t_large / 50 * 1000:.2f}ms "
        f"ratio={ratio:.2f}"
    )
    assert ratio < 30.0, f"10x input took {ratio:.1f}x the per-call time"
