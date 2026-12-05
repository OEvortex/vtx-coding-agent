"""The neutral composer: wrapping, caret placement, paging and editing."""

from __future__ import annotations

from ctx.term.composer import (
    Composer,
    clamp_scroll,
    composer_rows,
    composer_window,
    cursor_visual,
    wrap_input,
)


class TestWrapInput:
    def test_short_text_one_row(self):
        assert wrap_input("hello", 20) == [(0, 5)]

    def test_newline_splits(self):
        assert wrap_input("ab\ncd", 20) == [(0, 2), (3, 5)]

    def test_wraps_at_width(self):
        # usable = cols - indent = 4
        assert wrap_input("aaaabbbb", 6) == [(0, 4), (4, 8)]

    def test_custom_indent_widens_the_usable_area(self):
        assert wrap_input("aaaabbbb", 10, indent=0) == [(0, 8)]


class TestCursorVisual:
    def test_start_of_text(self):
        assert cursor_visual("hi", 0, 20) == (0, 2)

    def test_after_chars(self):
        assert cursor_visual("hi", 2, 20) == (0, 4)

    def test_second_row(self):
        row, _col = cursor_visual("ab\ncd", 4, 20)
        assert row == 1


class TestComposerWindow:
    def test_fits_returns_zero_scroll(self):
        total, _caret, first = composer_window("hi", 1, 20, 3)
        assert (total, _caret, first) == (1, 0, 0)

    def test_overflow_scrolls_to_caret(self):
        text = "\n".join("x" for _ in range(10))
        total, _caret, first = composer_window(text, len(text) - 1, 20, 3)
        assert total == 10
        assert first > 0


class TestComposerRows:
    def test_single_row(self):
        rows, caret_row, caret_col = composer_rows("hi", 2, 20, 1)
        assert rows == ["❯ hi"]
        assert (caret_row, caret_col) == (0, 4)

    def test_custom_prompt(self):
        rows, caret_row, caret_col = composer_rows("hi", 2, 20, 1, prompt="⌕ ")
        assert rows[0].startswith("⌕ ")
        assert (caret_row, caret_col) == (0, 4)

    def test_secret_masks_but_keeps_the_caret(self):
        rows, _caret_row, caret_col = composer_rows("hunter2", 7, 20, 1, secret=True)
        assert "•" * 7 in rows[0]
        assert "hunter2" not in rows[0]
        assert caret_col == 9

    def test_scroll_pins_the_window_and_hides_a_far_caret(self):
        text = "\n".join("x" for _ in range(10))
        rows, caret_row, _caret_col = composer_rows(text, 0, 20, 3, scroll=7)
        assert len(rows) == 3
        assert caret_row < 0  # the caret is above the pinned window

    def test_fills_the_row_budget(self):
        rows, _row, _col = composer_rows("hi", 2, 20, 3)
        assert len(rows) == 3
        assert rows[1] == "" and rows[2] == ""


class TestComposerEditing:
    def test_insert_moves_the_caret(self):
        c = Composer()
        c.insert("abc")
        assert (c.text, c.cursor) == ("abc", 3)
        c.move(-3)
        c.insert("X")
        assert (c.text, c.cursor) == ("Xabc", 1)

    def test_backspace_and_delete(self):
        c = Composer("abc", 1)
        assert c.backspace() is True
        assert (c.text, c.cursor) == ("bc", 0)
        assert c.backspace() is False
        assert c.delete() is True
        assert c.text == "c"

    def test_line_movement(self):
        c = Composer("ab\ncd", 4)
        assert c.line_start() is True
        assert c.cursor == 3
        assert c.line_end() is True
        assert c.cursor == 5

    def test_word_movement(self):
        c = Composer("hello world", 11)
        assert c.word_left() is True
        assert c.cursor == 6
        assert c.word_right() is True
        assert c.cursor == 11

    def test_submit_records_history_and_clears(self):
        c = Composer()
        c.insert("first")
        assert c.submit() == "first"
        assert (c.text, c.cursor) == ("", 0)
        assert c.history == ["first"]

    def test_blank_submit_is_not_history(self):
        c = Composer("   ")
        c.submit()
        assert c.history == []

    def test_no_duplicate_consecutive_history(self):
        c = Composer()
        for _ in range(2):
            c.set("same")
            c.submit()
        assert c.history == ["same"]

    def test_history_walk_restores_the_draft(self):
        c = Composer()
        for prompt in ("one", "two"):
            c.set(prompt)
            c.submit()
        c.insert("draft")
        assert c.history_prev() is True
        assert c.text == "two"
        assert c.history_prev() is True
        assert c.text == "one"
        assert c.history_prev() is False
        assert c.history_next() is True
        assert c.text == "two"
        assert c.history_next() is True
        assert c.text == "draft"


def _ten_lines() -> Composer:
    composer = Composer()
    composer.set("\n".join(f"line{i}" for i in range(10)))
    return composer


class TestComposerScrolling:
    def test_rows_follow_the_caret_by_default(self):
        c = _ten_lines()
        rows, caret_row, _col = c.rows(20, 3)
        assert rows == ["  line7", "  line8", "  line9"]
        assert caret_row == 2
        assert c.scroll == 7
        assert c.scroll_pinned is False

    def test_scroll_up_pins_the_window(self):
        c = _ten_lines()
        c.rows(20, 3)
        assert c.scroll_up(2) == 5  # dims remembered from rows()
        rows, caret_row, _col = c.rows(20, 3)
        assert rows[0] == "  line5"
        assert caret_row >= 3  # caret is below the pinned window
        assert c.scroll_pinned is True

    def test_edit_unpins_and_refollows(self):
        c = _ten_lines()
        c.rows(20, 3)
        c.scroll_to_top(20, 3)
        assert c.scroll_pinned is True
        c.move(-1)
        assert c.scroll_pinned is False
        rows, _caret, _col = c.rows(20, 3)
        assert rows[-1] == "  line9"

    def test_assigning_scroll_pins(self):
        c = _ten_lines()
        c.scroll = 2
        assert c.scroll_pinned is True
        assert c.scroll_offset == 2
        c.scroll_offset = 0
        assert c.scroll == 0
        rows, caret_row, _col = c.rows(20, 3)
        assert rows[0] == "❯ line0"
        assert caret_row > 2

    def test_page_and_bounds(self):
        c = _ten_lines()
        c.rows(20, 3)
        assert c.page_up() == 4
        assert c.page_down() == 7
        assert c.scroll_down(99) == 7  # clamped to the last window
        assert c.scroll_up(99) == 0
        assert c.scroll_to_bottom() == 7

    def test_scroll_methods_take_explicit_dimensions(self):
        c = _ten_lines()
        assert c.scroll_down(3, 20, 3) == 3
        assert c.follow_caret(20, 3) == 7
        assert c.scroll_pinned is False

    def test_ensure_caret_visible_respects_pin(self):
        c = _ten_lines()
        c.scroll_to_top(20, 3)
        assert c.ensure_caret_visible(20, 3) == 0
        c.follow_caret(20, 3)
        assert c.ensure_caret_visible(20, 3) == 7

    def test_clamp_scroll_function(self):
        text = "\n".join("x" for _ in range(4))
        assert clamp_scroll(text, 20, 2, 99) == 2
        assert clamp_scroll(text, 20, 2, -1) == 0

    def test_scrollbar_marks_hidden_rows(self):
        c = _ten_lines()
        c.cursor = 0
        rows, _caret, _col = c.rows(10, 2, scrollbar=True)
        assert rows[0].startswith("❯ line0")
        assert rows[-1].endswith("▼")
        c.scroll_to_bottom(10, 2)
        rows, _caret, _col = c.rows(10, 2, scrollbar=True)
        assert rows[0].endswith("▲")

    def test_move_visual_row_keeps_column(self):
        c = Composer("ab\ncdef\ngh", 1)
        assert c.move_visual_row(1, 20) is True
        assert c.cursor == 4  # one cell into "cdef"
        assert c.move_visual_row(1, 20) is True
        assert c.cursor == 9  # after the first cell of "gh"
        assert c.move_visual_row(1, 20) is False
        assert c.move_visual_row(-2, 20) is True
        assert c.cursor == 1

    def test_clear_resets_scroll(self):
        c = _ten_lines()
        c.scroll_to_bottom(20, 3)
        c.clear()
        assert (c.scroll, c.scroll_pinned) == (0, False)
