"""The neutral picker menu: window scrolling, headers, rows and filtering."""

from __future__ import annotations

from ctx.term import ansi
from ctx.term.menu import Menu, MenuItem, header, hint, rows, window


def plain(text: str) -> str:
    return ansi.strip_ansi(text)


def _items(count: int = 3) -> list[MenuItem]:
    return [MenuItem(f"item-{i}", f"detail {i}", f"meta-{i}", f"v{i}") for i in range(count)]


class TestWindow:
    def test_small_list_no_scroll(self):
        assert window(3, 0, 6) == (0, 3)

    def test_selected_scrolls(self):
        start, end = window(20, 15, 6)
        assert start <= 15 < end
        assert end - start == 6

    def test_end_clamped(self):
        _start, end = window(20, 19, 6)
        assert end == 20


class TestHeader:
    def test_count_and_type_hint(self):
        text = plain(header(noun="Commands", count=3, start=0, end=3, cols=40, type_hint=True))
        assert text.startswith("Commands 3")
        assert "type to filter" in text

    def test_range_when_scrolled(self):
        text = plain(header(noun="Commands", count=20, start=6, end=12, cols=40))
        assert text.rstrip().endswith("7\u201312")

    def test_no_type_hint_when_not_requested(self):
        text = plain(header(noun="Commands", count=3, start=0, end=3, cols=40))
        assert "type to filter" not in text


class TestRows:
    def test_header_blank_then_items(self):
        out = rows(cols=60, items=_items(2), selected=0)
        assert len(out) == 2 + 2
        assert plain(out[1]) == ""
        assert any("item-0" in plain(row) for row in out[2:])

    def test_empty_list(self):
        assert rows(cols=60, items=[], selected=0) == []

    def test_rows_clip_to_width(self):
        out = rows(cols=20, items=_items(2), selected=0)
        assert all(ansi.width(row) <= 20 for row in out)

    def test_window_keeps_the_row_budget(self):
        out = rows(cols=80, items=_items(20), selected=10, max_rows=6)
        assert len(out) == 2 + 6

    def test_noun_renders(self):
        out = rows(cols=60, items=_items(2), selected=0, noun="Models")
        assert plain(out[0]).startswith("Models 2")


class TestHint:
    def test_widest_that_fits(self):
        variants = ("↑↓ navigate     enter use     esc close", "↑↓ move  enter  esc")
        assert "navigate" in plain(hint(cols=80, variants=variants))
        narrow = plain(hint(cols=12, variants=variants))
        assert narrow.startswith("↑↓ move")
        assert ansi.width(narrow) <= 12

    def test_empty_variants(self):
        assert plain(hint(cols=20, variants=())) == ""


class TestMenuState:
    def test_move_clamps(self):
        m = Menu(items=_items(3))
        assert m.move(-1) is False
        assert m.down() is True and m.selected == 1
        m.selected = 2
        assert m.down() is False

    def test_current_selected(self):
        m = Menu(items=_items(3))
        current = m.current()
        assert current is not None and current.value == "v0"

    def test_filter_narrows_and_resets_selection(self):
        m = Menu(items=_items(10), selected=5)
        m.set_query("item-7")
        visible = m.filtered()
        assert len(visible) == 1 and visible[0].value == "v7"
        assert m.selected == 0
        assert m.current() is visible[0]

    def test_filter_not_applied_when_not_filterable(self):
        m = Menu(items=_items(10), filterable=False)
        m.set_query("item-7")
        assert len(m.filtered()) == 10

    def test_render_empty(self):
        assert Menu(items=[]).render(60) == []

    def test_render_uses_query_in_noun(self):
        m = Menu(items=_items(3))
        m.set_query("item-1")
        out = m.render(60)
        assert out and "item-1" in plain(out[0])
