"""The torch-style public surface: `import ctx.term as term`, then
`term.markdown.render(...)`, `term.latex.render(...)`, and so on."""

import ctx.term as term
import pytest


class TestLazySubmodules:
    def test_lazy_access_after_plain_import(self):
        assert term.markdown.render("# Hi", 40)
        assert term.html.render("<p>hi</p>", 40)
        assert term.ansi.width("hi") == 2
        assert term.canvas.Painter() is not None

    def test_unknown_attribute_raises(self):
        with pytest.raises(AttributeError):
            _missing = term.no_such_thing_xyz

    def test_from_import_still_works(self):
        from ctx.term import markdown

        assert markdown.render("# Hi", 40) == term.markdown.render("# Hi", 40)


class TestLatexRender:
    def test_inline_math_rows(self):
        assert term.latex.render(r"$\alpha + \frac{1}{2}$", 40) == ["α + 1/2"]

    def test_display_grid_rows(self):
        rows = term.latex.render(r"$$\begin{pmatrix} a & b \\ c & d \end{pmatrix}$$", 40)
        assert len(rows) == 2
        assert rows[0].startswith("⎛")
        assert rows[1].startswith("⎝")

    def test_plain_text_wraps_at_cols(self):
        assert term.latex.render("hello brave new world", 10) == ["hello", "brave new", "world"]

    def test_no_cols_no_wrap(self):
        assert term.latex.render(r"$\sqrt{x}$") == ["√(x)"]
