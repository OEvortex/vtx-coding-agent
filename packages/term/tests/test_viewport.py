"""The neutral viewport: caching, spacing, pinned blocks, scrolling, search."""

from __future__ import annotations

from dataclasses import dataclass, field

from ctx.term import ansi, cache
from ctx.term.viewport import Viewport


@dataclass
class StubBlock(cache.Revisioned):
    lines: list[str] = field(default_factory=lambda: ["x"])
    kind: str = "notice"

    def rows(self, width: int) -> list[str]:
        return list(self.lines)

    def parts(self) -> tuple:
        return ()

    def cacheable(self) -> bool:
        return True


@dataclass
class ClockBlock(StubBlock):
    """A block whose rows follow a clock, so its rows are never cached."""

    kind: str = "clock"

    def cacheable(self) -> bool:
        return False


@dataclass
class _Fold:
    dropped: int = 0
    kind: str = "fold"

    def rows(self, width: int) -> list[str]:
        return [f"dropped {self.dropped}"]

    def parts(self) -> tuple:
        return ()

    def cacheable(self) -> bool:
        return True

    def signature(self) -> tuple:
        return (self.dropped,)


class TestBasics:
    def test_empty_viewport(self):
        v = Viewport()
        assert v.lines(80) == []
        assert v.total(80) == 0
        assert v.tail() is None

    def test_add_and_tail(self):
        v = Viewport()
        b = StubBlock(lines=["hello"])
        v.add(b)
        assert v.tail() is b
        assert v.lines(80) == ["hello"]

    def test_remove_by_identity(self):
        v = Viewport()
        first, second = StubBlock(lines=["a"]), StubBlock(lines=["a"])
        v.add(first)
        v.add(second)
        assert v.remove(first) is True
        assert v.remove(first) is False
        assert v.blocks == [second]
        assert v.lines(80) == ["a"]

    def test_clear(self):
        v = Viewport()
        v.add(StubBlock())
        v.clear()
        assert v.lines(80) == []
        assert v.tail() is None


class TestCache:
    def test_rows_change_when_the_block_mutates(self):
        v = Viewport()
        b = StubBlock(lines=["one"])
        v.add(b)
        assert v.lines(80) == ["one"]
        b.lines = ["two"]
        v.touch()
        assert v.lines(80) == ["two"]

    def test_uncached_blocks_rerender_every_frame(self):
        v = Viewport()
        b = ClockBlock(lines=["tick"])
        v.add(b)
        first = v.lines(80)
        b.lines = ["tock"]
        v.touch()
        assert v.lines(80) == ["tock"]
        assert first == ["tick"]

    def test_invalidate_forces_a_rebuild(self):
        v = Viewport()
        v.add(StubBlock(lines=["a"]))
        assert v.lines(80) == ["a"]
        before = cache.generation()
        v.invalidate()
        assert cache.generation() == before + 1


class TestSpacing:
    def test_default_has_no_gap(self):
        v = Viewport()
        v.add(StubBlock(lines=["a"]))
        v.add(StubBlock(lines=["b"]))
        assert v.lines(80) == ["a", "b"]

    def test_host_spacing_is_applied(self):
        v = Viewport(spacing=lambda previous, kind: 2 if previous else 0)
        v.add(StubBlock(lines=["a"]))
        v.add(StubBlock(lines=["b"]))
        assert v.lines(80) == ["a", "", "", "b"]


class TestVisible:
    def test_short_content_padded(self):
        v = Viewport()
        v.add(StubBlock(lines=["a", "b"]))
        rows = v.visible(80, 6)
        assert len(rows) == 6
        assert rows[0] == "a" and rows[1] == "b"
        assert rows[-1] == ""

    def test_overflow_keeps_pinned_head(self):
        v = Viewport(pinned=lambda block: block.kind == "banner")
        v.add(StubBlock(kind="banner", lines=["banner"]))
        for i in range(30):
            v.add(StubBlock(lines=[f"row{i}"]))
        rows = v.visible(80, 8)
        assert len(rows) == 8
        assert rows[0] == "banner"


class TestHistoryLimit:
    def test_limit_prunes_and_inserts_a_fold(self):
        v = Viewport(fold=_Fold)
        v.limit_history(5)
        for i in range(20):
            v.add(StubBlock(lines=[f"row{i}"]))
        rows = v.lines(80)
        assert len(rows) <= 6
        assert v.dropped_rows > 0
        assert isinstance(v.blocks[0], _Fold)

    def test_zero_keeps_everything(self):
        v = Viewport(fold=_Fold)
        v.limit_history(0)
        for i in range(20):
            v.add(StubBlock(lines=[f"row{i}"]))
        assert v.total(80) >= 20

    def test_pinned_block_is_never_pruned(self):
        v = Viewport(pinned=lambda block: block.kind == "banner", fold=_Fold)
        v.limit_history(3)
        v.add(StubBlock(kind="banner", lines=["banner"]))
        for i in range(20):
            v.add(StubBlock(lines=[f"row{i}"]))
        assert v.blocks[0].kind == "banner"

    def test_without_a_factory_nothing_is_inserted(self):
        v = Viewport()
        v.limit_history(5)
        for i in range(20):
            v.add(StubBlock(lines=[f"row{i}"]))
        v.lines(80)
        assert v.fold is None
        assert v.dropped_rows > 0


class TestScroll:
    def test_scroll_moves_window(self):
        v = Viewport()
        for i in range(30):
            v.add(StubBlock(lines=[f"row{i}"]))
        before = v.visible(80, 8)
        v.scroll.by(5, 80, 8)
        assert v.visible(80, 8) != before

    def test_scroll_clamped(self):
        v = Viewport()
        for i in range(10):
            v.add(StubBlock(lines=[f"r{i}"]))
        v.scroll.by(-999, 80, 6)
        assert v.scroll >= 0
        v.scroll.by(999, 80, 6)
        assert v.scroll <= v._max_scroll(80, 6)

    def test_page_steps_a_screen_at_a_time(self):
        v = Viewport()
        for i in range(60):
            v.add(StubBlock(lines=[f"row{i}"]))
        v.visible(80, 10)
        v.scroll.page.up(80, 10)
        assert v.scroll == 8

    def test_new_rows_do_not_yank_the_reader(self):
        v = Viewport()
        for i in range(40):
            v.add(StubBlock(lines=[f"row{i}"]))
        v.scroll.page.up(80, 10)
        v.visible(80, 10)
        seen = v.visible(80, 10)
        v.add(StubBlock(lines=["late1", "late2", "late3"]))
        assert v.visible(80, 10) == seen

    def test_follows_at_the_bottom(self):
        v = Viewport()
        for i in range(40):
            v.add(StubBlock(lines=[f"row{i}"]))
        v.visible(80, 10)
        v.add(StubBlock(lines=["late"]))
        v.visible(80, 10)
        assert v.follow and v.scroll == 0 and v.unseen == 0

    def test_bottom_resets_follow_and_unseen(self):
        v = Viewport()
        for i in range(40):
            v.add(StubBlock(lines=[f"row{i}"]))
        v.visible(80, 10)
        v.scroll.page.up(80, 10)
        v.add(StubBlock(lines=["late"]))
        v.visible(80, 10)
        v.scroll.bottom()
        assert v.follow and v.scroll == 0 and v.unseen == 0


class TestSearch:
    def test_matches_are_case_insensitive_plain_spans(self):
        v = Viewport()
        v.add(StubBlock(lines=["Hello world"]))
        v.set_search("WORLD", 80)
        assert v.search_matches == [(0, 6, 11)]

    def test_highlight_marks_without_changing_text(self):
        v = Viewport()
        v.add(StubBlock(lines=["\x1b[31mHello world\x1b[0m"]))
        v.set_search("world", 80)
        out = v.highlight(v.visible(80, 6))
        assert "\x1b[7m" in out[0] and "\x1b[27m" in out[0]
        assert ansi.strip_ansi(out[0]) == "Hello world"

    def test_next_cycles_matches(self):
        v = Viewport()
        v.add(StubBlock(lines=["alpha", "alpha"]))
        v.set_search("alpha", 80)
        assert len(v.search_matches) == 2
        v.search_next(1, 80, 10)
        assert v.search_index == 1
        v.search_next(1, 80, 10)
        assert v.search_index == 0

    def test_empty_query_clears_matches(self):
        v = Viewport()
        v.add(StubBlock(lines=["alpha"]))
        v.set_search("alpha", 80)
        v.set_search("", 80)
        assert v.search_matches == []
