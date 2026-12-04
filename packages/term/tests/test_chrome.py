"""Generic chrome: rules, status lines, chips, pills, composer blocks, frames."""

from __future__ import annotations

from ctx.term import ansi, chrome


def plain(text: str) -> str:
    return ansi.strip_ansi(text)


class TestRule:
    def test_fills_the_width(self):
        assert plain(chrome.rule(20)) == "─" * 20

    def test_never_zero_cells(self):
        assert ansi.width(chrome.rule(0)) == 1

    def test_styled_with_the_divider_slot(self):
        assert chrome.rule(10).startswith("\x1b[38;5;240m")


class TestStatusLine:
    def test_left_only_pads_to_width(self):
        row = chrome.status_line(cols=20, left="hi")
        assert ansi.width(row) == 20
        assert plain(row).startswith("hi")

    def test_right_is_pinned_to_the_edge(self):
        row = chrome.status_line(cols=20, left="left", right="right")
        assert plain(row).endswith("right")
        assert plain(row).index("right") == 15
        assert ansi.width(row) == 20

    def test_long_left_is_clipped(self):
        row = chrome.status_line(cols=10, left="x" * 40)
        assert ansi.width(row) == 10
        assert "…" in plain(row)

    def test_too_wide_right_drops_the_left(self):
        row = chrome.status_line(cols=6, left="left", right="averylongnote")
        assert ansi.width(row) <= 6


class TestCenteredPill:
    def test_is_centered(self):
        row = chrome.centered_pill("hello", cols=20)
        text = plain(row)
        start = text.index("hello")
        end = start + len("hello")
        assert abs((start + end) / 2 - 10) <= 1

    def test_is_clickable_when_a_uri_is_given(self):
        row = chrome.centered_pill("go", cols=20, uri="vx://go")
        assert ansi.link_at(row, ansi.width(row) // 2) == "vx://go"

    def test_plain_without_a_uri(self):
        row = chrome.centered_pill("go", cols=20)
        assert ansi.link_at(row, ansi.width(row) // 2) is None

    def test_narrow_terminal_clips(self):
        row = chrome.centered_pill("a very long label", cols=10)
        assert ansi.width(row) == 10


class TestChipRow:
    def test_chips_and_hint(self):
        row = chrome.chip_row(["one", "two"], cols=60, hint="ctrl+x to drop")
        text = plain(row)
        assert "⧉ one" in text and "⧉ two" in text
        assert "ctrl+x to drop" in text

    def test_hint_alone_without_chips(self):
        row = chrome.chip_row([], cols=40, hint="nothing yet")
        assert plain(row).strip() == "nothing yet"

    def test_clips_to_the_width(self):
        row = chrome.chip_row(["a" * 50], cols=20, hint="hint")
        assert ansi.width(row) == 20

    def test_custom_marker(self):
        row = chrome.chip_row(["x"], cols=40, marker="• ")
        assert "• x" in plain(row)


class TestComposerBlock:
    def test_rule_and_text(self):
        rows, caret = chrome.composer_block("hi", 2, cols=20, max_rows=1)
        assert plain(rows[0]) == "─" * 20
        assert rows[1] == "❯ hi"
        assert caret == (1, 4)

    def test_prompt_label_sits_above_the_text(self):
        rows, caret = chrome.composer_block("hi", 2, cols=20, max_rows=1, prompt="Ask")
        assert plain(rows[0]) == "─" * 20
        assert plain(rows[1]).strip() == "Ask"
        assert rows[2] == "❯ hi"
        assert caret == (2, 4)

    def test_above_rows_sit_between_the_prompt_and_the_text(self):
        rows, caret = chrome.composer_block(
            "hi", 2, cols=20, max_rows=1, prompt="Ask", above=["⧉ chip"]
        )
        assert plain(rows[2]).strip() == "⧉ chip"
        assert rows[3] == "❯ hi"
        assert caret == (3, 4)

    def test_secret_masks(self):
        rows, _caret = chrome.composer_block("secret", 6, cols=20, max_rows=1, secret=True)
        assert "•" * 6 in rows[1]
        assert "secret" not in rows[1]

    def test_scrolled_away_caret_is_none(self):
        text = "\n".join("x" for _ in range(10))
        _rows, caret = chrome.composer_block(text, 0, cols=20, max_rows=3, scroll=7)
        assert caret is None


class TestFrame:
    def test_pads_to_the_height(self):
        out = chrome.frame(["a", "b"], ["f"], rows=5)
        assert out == ["a", "b", "", "", "f"]

    def test_clips_the_head_to_make_room_for_the_foot(self):
        out = chrome.frame(["a"] * 10, ["f1", "f2"], rows=4)
        assert out == ["a", "a", "f1", "f2"]

    def test_clips_the_foot_when_it_overflows(self):
        out = chrome.frame(["a"], ["f1", "f2", "f3", "f4"], rows=2)
        assert out == ["a", "f1"]

    def test_head_is_top_aligned(self):
        out = chrome.frame(["top"], ["foot"], rows=4)
        assert out[0] == "top"
        assert out[-1] == "foot"
