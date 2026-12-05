# LaTeX math

Source: `packages/term/src/ctx/term/latex/`. Public surface is four names
(`latex/__init__.py:30`): `render`, `preprocess_latex`, `render_display`,
`DISPLAY_BREAK`. The rest of the subpackage is private — underscore names
throughout. Import from `ctx.term.latex`, nowhere else.

```python
import ctx.term as term

term.latex.render(r"$\alpha + \frac{1}{2}$", 40)   # ['α + 1/2']
term.latex.render(r"$\binom{n}{k}$", 40)            # ['C(n, k)']
term.latex.render(r"$\sqrt[3]{x}$", 40)             # ['³√(x)']
term.latex.render(r"$\begin{pmatrix} a & b \\ c & d \end{pmatrix}$", 40)
# ['(a, b; c, d)']  inline, so linear
term.latex.render(r"$$\begin{pmatrix} a & b \\ c & d \end{pmatrix}$$", 40)
# ['⎛a\xa0\xa0b⎞', '⎝c\xa0\xa0d⎠']  display, so a grid (\xa0 = NBSP padding)
```

## `render(text, cols=None, *, unicode=None) -> list[str]`

The entry point, same shape as `markdown.render` / `html.render`: text
in, rows out.

| Parameter | Default | Description |
|---|---|---|
| `text` | — | Text possibly containing math. |
| `cols` | `None` | Wrap plain lines word-wise at this width. Display grids are never wrapped. `None` = no wrapping. |
| `unicode` | `None` | Passed to `preprocess_latex` (auto-detect when `None`). |

Blank rows framing a display block are trimmed, like `markdown.render`.
For string-in/string-out, use `preprocess_latex` below.

## `preprocess_latex(text, unicode=None) -> str` (`latex/__init__.py:156`)

| Parameter | Default | Description |
|---|---|---|
| `text` | — | May contain math. No `$`/`\(`/`\[`/`\begin{` in it → returned unchanged. |
| `unicode` | `None` | `True` Unicode, `False` ASCII, `None` auto-detect (below). |

Delimiters:

| Form | Mode |
|---|---|
| `$…$` | inline, same line only. Opener can't be followed by space, closer can't be preceded by space or `\` or followed by `$`. |
| `\(…\)` | inline |
| `$$…$$`, `\[…\]` | display. Output gets blank lines around it (`\n\n…\n\n`). |
| bare `\begin{…}` outside delimiters | converted too |

Fenced code and inline code spans are left alone (code spans can contain
a single newline, not a blank line). Math inside `\text{…}` groups is
converted first, or the outer span would end at the inner `$`. A `$`
that can't pair on its line — prices, shell vars — is left as text; the
scanner gives up on that line instead of going quadratic.

Unicode detection, in order: `VX_LATEX_UNICODE` (off only for
`0`/`false`/`no`/`ascii`), then `NO_UNICODE`/`ASCII_ONLY` present → off,
then `TERM=dumb` → off. ASCII mode drops the display grid entirely (no
ASCII form for the bracket pieces) and downgrades the result: script
runs regroup (`x^{n+1}` → `x^(n+1)`), ANSI styling comes off, symbols map
to words (`α` → `alpha`), math alphabets fall back through NFKD/Unicode
names, leftovers become `?`.

```python
preprocess_latex(r"$\mathbf{x}$")                    # '𝐱'
preprocess_latex(r"$\frac{a+b}{c}$")                 # '(a+b)/(c)'
preprocess_latex("`$x$` code")                       # '`$x$` code'
preprocess_latex(r"$x^2 + \alpha$", unicode=False)   # 'x^2 + alpha'
```

Styling: `render_display` lines always carry KaTeX-ish ANSI (bold
operators, italic Greek). The linear converter's dim-slash styling runs
only if `VX_LATEX_STYLE` is set to something other than
`0`/`false`/`no`/`off`; unset means "TTY only, and never with
`NO_COLOR`/`TERM=dumb`". One catch: `markdown.render` strips escapes
from display chunks as they pass through its inline parser, so that
styling survives in direct `preprocess_latex` output and is gone in
markdown rows.

## Inline conversion

Stays on one line:

- Symbols/Greek/operators from the tables in `symbols.py`. Alphabets too:
  `\mathbf{x}` → `𝐱`, `\mathbb{R}` → `ℝ`, `\mathcal`, `\mathfrak`,
  `\mathscr`, bold variants.
- Scripts to Unicode super/subscripts when they exist: `x^2` → `x²`,
  `x^{-1}` → `x⁻¹`, `\sum_{i=1}^n` → `∑ᵢ₌₁ⁿ`. No Unicode form → `^(…)`
  / `_(…)`, single char just `^x`.
- Fractions (`\frac \dfrac \tfrac \cfrac \sfrac \nicefrac`, `\genfrac`,
  infix `\over`/`\atop`/`\choose`) → `a/b`, parenthesized if either side
  has operators or spaces. `\binom{n}{k}` → `C(n, k)`.
- Radicals: `\sqrt{x}` → `√(x)`, `\sqrt[3]{x}` → `³√(x)`.
- Accents ride on the base char (`\hat{x}` → `x̂`). `\not` uses a real
  negated symbol where one exists (`∉`), combining slash otherwise.
  `\cancel{x}` keeps the `x` (`x̸`). `\boxed{E}` → `[E]`.
  `\overset`/`\underset`/`\substack` combine. `\phantom` family keeps
  the width, collapsing at group edges.
- Environments are linear inline: matrices become `(a, b; c, d)`.
  `\hline`/`\cline`/`\noalign` and `\\[…]` spacing hints are stripped
  without eating the row break. `\multicolumn{n}{a}{x}` keeps `x`.
  Nested envs convert innermost first.
- `equation`/`align`-family envs unwrap to their body. Text envs
  (`quote`, lists, theorem-ish, `\intertext`, `\shoveleft`…) unwrap too.
  Unknown envs (`figure`, `table`, `verbatim`…) lose the tags, keep the
  body.
- Unknown commands don't raise. Malformed math converts to something
  readable or drops the command.

## `render_display(tex) -> list[str] | None` (`latex/display.py:490`)

One display body (no delimiters) → grid lines, or `None` meaning "render
it inline". Lines are NBSP-padded so markdown's space collapsing can't
wreck the alignment.

Gridded cases:

- **Matrices/arrays.** `matrix`, `pmatrix`, `bmatrix`, `Bmatrix`,
  `vmatrix`, `Vmatrix`, `smallmatrix` (`MATRIX_ENVS`), plus `array`/
  `tabular`/`longtable` with the column spec dropped (`ARRAY_ENVS`).
  One row per matrix row, columns padded to a shared width, `⎛⎜⎝…⎞⎟⎠`
  style brackets (single bracket for one row). A label in front
  (`A = \begin{pmatrix}…`) stays on the first row, rest hangs under it.
- **Cases.** `cases`, `dcases`, `lcases`, `rcases`, `scases`. Left brace
  `⎧⎨⎩`, right brace for `rcases`, `{` for one row.
- **Aligned.** `aligned`, `align*`, `alignedat`, `split`, `eqnarray*`,
  `flalign*`, `gather*`, `gathered`, … Rows line up on the first `&`.
- **Stacked boxes** from `boxes.py`: top-level `\frac`/`\binom` stack
  over a `─` rule, `\sqrt[n]{…}` gets a vinculum over the radicand
  (fractions inside stack inside), and limit operators (`\sum`, `\prod`,
  `\lim`, `\inf`, …) stack their sub/superscripts — only when the
  operator is the last thing in the expression. Mid-expression limits
  stay inline: `∑ᵢ₌₁ⁿ`. Fractions inside scripts stay linear.

A fractionless body comes back `None`. In `preprocess_latex`, grid rows
join with `DISPLAY_BREAK` (`"\x00mathbr\x00"`); `markdown.render` turns
that into hard breaks and emits the rows as-is. Inline `$\sqrt{x}$` never
gets the vinculum — compact `√(x)` only.

```python
render_display(r"\frac{a}{b}")       # ['a', '─', 'b']
render_display("a + b")              # None
```

## Inside the subpackage

All private. For orientation if you're reading the source:

| Module | What it does |
|---|---|
| `symbols.py` | The data tables: symbols, Greek, scripts, alphabets, ASCII replacements. Imports nothing from the rest of the package. |
| `tex.py` | Argument scanning: balanced groups, brackets, token readers. |
| `convert.py` | The one-pass linear converter. |
| `environments.py` | Matrix/cases/array/generic/text env converters for the linear path. |
| `boxes.py` | 2D boxes: `Box`, `hbox`, `vbox`, `frac_box`, `sqrt_box`, `delimited_box`, … |
| `display.py` | `render_display`, the env sets, `DISPLAY_BREAK`. |
| `ascii.py` | Unicode detection, ASCII fallback, the KaTeX-style styling. |
