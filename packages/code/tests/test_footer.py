"""Footer helpers: composer wrapping, model labels, elapsed time, menus."""

import re
from typing import ClassVar

from ctx.code.tui import footer
from ctx.term.composer import composer_rows, composer_window, cursor_visual, wrap_input

_STRIP = re.compile(r"\x1b\[[0-9;]*m")


def plain(text: str) -> str:
    return _STRIP.sub("", text)


class TestWrapInput:
    def test_short_text_one_row(self):
        rows = wrap_input("hello", 20)
        assert rows == [(0, 5)]

    def test_newline_splits(self):
        rows = wrap_input("ab\ncd", 20)
        assert rows == [(0, 2), (3, 5)]

    def test_wraps_at_width(self):
        rows = wrap_input("aaaabbbb", 6)  # usable = cols - 2 = 4
        assert len(rows) == 2
        assert rows == [(0, 4), (4, 8)]


class TestCursorVisual:
    def test_start_of_text(self):
        row, col = cursor_visual("hi", 0, 20)
        assert (row, col) == (0, 2)

    def test_after_chars(self):
        row, col = cursor_visual("hi", 2, 20)
        assert (row, col) == (0, 4)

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


class TestCompactModel:
    def test_strips_provider_prefix(self):
        assert footer.compact_model("anthropic/claude-opus-4") == "opus 4"

    def test_sonnet_and_haiku(self):
        assert footer.compact_model("openai/claude-sonnet-4") == "sonnet 4"
        assert footer.compact_model("x/claude-haiku-3") == "haiku 3"

    def test_unknown_passthrough(self):
        assert footer.compact_model("openai/gpt-5") == "gpt-5"


class TestElapsedNote:
    def test_seconds(self):
        assert footer.elapsed_note(7) == "7s"

    def test_minutes(self):
        assert footer.elapsed_note(80) == "1m 20s"

    def test_hours(self):
        assert footer.elapsed_note(7500) == "2h 5m"


class TestMenuWindow:
    def test_small_list_no_scroll(self):
        assert footer.menu_window(3, 0, 6) == (0, 3)

    def test_selected_scrolls(self):
        start, end = footer.menu_window(20, 15, 6)
        assert start <= 15 < end
        assert end - start == 6

    def test_end_clamped(self):
        _start, end = footer.menu_window(20, 19, 6)
        assert end == 20


class TestModelPanel:
    """The `/model` picker: vx's generic frame plus the effort cluster."""

    @staticmethod
    def _items():
        return [
            footer.MenuItem(
                "↻ gpt-5 ✓",
                "openai · vision · thinking · 400k ctx",
                "openai · ◉ · 400k",
                "openai::gpt-5",
            ),
            footer.MenuItem(
                "claude-opus-4-5",
                "anthropic · vision · thinking · 200k ctx",
                "anthropic · ◉ · 200k",
                "anthropic::claude-opus-4-5",
            ),
        ]

    def test_header_and_rows_match_the_generic_picker(self):
        rows = footer.model_panel(cols=80, items=self._items(), selected=0, max_rows=6)
        text = [plain(row) for row in rows]
        # The same header the other pickers draw: noun, count, "type to filter".
        assert text[0].startswith("Models 2")
        assert "type to filter" in text[0]
        assert text[1] == ""
        assert any("gpt-5" in row for row in text[2:])
        assert any("openai · ◉ · 400k" in row for row in text[2:])
        # One row per model: the facts are not repeated on a second line.
        assert len(rows) == 2 + len(self._items())

    def test_query_replaces_the_type_hint(self):
        rows = footer.model_panel(
            cols=80, items=self._items(), selected=0, query="gpt", max_rows=6
        )
        assert plain(rows[0]).startswith("Models · gpt 2")
        assert "type to filter" not in plain(rows[0])

    def test_window_keeps_the_row_budget(self):
        items = [footer.MenuItem(f"m{i}", "", "", f"p::m{i}") for i in range(20)]
        rows = footer.model_panel(cols=80, items=items, selected=10, max_rows=6)
        assert len(rows) == 2 + 6
        # The window range rides the header, right-aligned, as menu_rows does.
        assert plain(rows[0]).endswith("6\u201311")

    def test_empty_state(self):
        rows = footer.model_panel(cols=80, items=[], selected=0, query="zzz", max_rows=6)
        text = [plain(row) for row in rows]
        assert "zzz" in text[0]
        assert any("No matching models" in row for row in text)

    def test_selection_marker(self):
        rows = footer.model_panel(cols=80, items=self._items(), selected=1, max_rows=6)
        marked = [plain(row) for row in rows if "claude-opus" in row]
        assert marked and marked[0].startswith("\u203a")
        # Every other row keeps the marker column empty, so labels line up.
        other = next(plain(row) for row in rows if "gpt-5" in row)
        assert other.startswith("  ")


class TestEffortCluster:
    LEVELS: ClassVar[list[str]] = ["none", "minimal", "low", "medium", "high"]

    def test_squares_fill_up_to_current(self):
        row = plain(footer.effort_cluster(self.LEVELS, "medium"))
        # The arrows flank the squares, as prime-agent draws them in the row.
        assert row.startswith("\u2190 ") and "\u2192 medium" in row
        assert row.count("\u25a0") == 3  # minimal, low, medium
        assert row.count("\u25a1") == 1
        assert "medium" in row

    def test_none_fills_nothing(self):
        row = plain(footer.effort_cluster(self.LEVELS, "none"))
        assert "\u25a0" not in row
        assert "none" in row

    def test_no_cluster_without_a_real_choice(self):
        assert footer.effort_cluster(["default"], "default") == ""
        assert footer.effort_cluster(["none"], "none") == ""

    def test_panel_puts_the_cluster_on_the_selected_row_only(self):
        items = [footer.MenuItem("m", "", "prov · 200k", "prov::m")]
        rows = footer.model_panel(
            cols=80,
            items=items,
            selected=0,
            max_rows=6,
            effort_levels=self.LEVELS,
            effort_level="low",
        )
        text = plain("\n".join(rows))
        assert "\u2192 low" in text
        assert "prov · 200k" in text
        assert "\u203a m" in text

    @staticmethod
    def _cluster_rows(items, cols=78, selected=0):
        return footer.model_panel(
            cols=cols,
            items=items,
            selected=selected,
            max_rows=6,
            effort_levels=TestEffortCluster.LEVELS,
            effort_level="medium",
        )

    def test_cluster_does_not_depend_on_its_neighbours(self):
        # A long id or a long provider scrolling into view must not squeeze the
        # cluster out: the columns are measured over the whole list.
        selected = footer.MenuItem("claude-sonnet-4-5", "", "anthropic · ◉ · 200k", "a::y")
        long_id = footer.MenuItem(
            "claude-opus-4-5-thinking-preview-2026", "", "anthropic · ◉ · 200k", "a::long"
        )
        long_provider = footer.MenuItem("x", "", "provider-with-a-long-name · ◉ · 1000k", "p::x")
        for extra in ([], [long_id], [long_provider]):
            rows = self._cluster_rows([selected, *extra])
            assert any("\u25a0" in plain(row) for row in rows), extra

    def test_columns_do_not_shift_while_scrolling(self):
        items = [
            footer.MenuItem(f"model-{i:02d}", "", f"prov · ◉ · {100 + i}k", f"p::m{i}")
            for i in range(20)
        ]
        items[7] = footer.MenuItem(
            "claude-opus-4-5-thinking-preview-2026", "", "prov · ◉ · 200k", "a::long"
        )
        edges = set()
        for selected in (0, 7, 12):
            rows = self._cluster_rows(items, selected=selected)
            # One facts edge for the whole picker, at any scroll position.
            edges.add(next(plain(r).index("prov") for r in rows[2:] if "prov" in plain(r)))
            assert any("\u25a0" in plain(r) for r in rows)
        assert len(edges) == 1

    def test_a_thinking_model_without_a_ladder_says_so(self):
        # deepai's own models: the provider says they think, nothing publishes a
        # ladder. An empty cell reads as a broken arrow, so the row says which.
        items = [footer.MenuItem("deepai-cyber", "", "deepai · 320k", "deepai::deepai-cyber")]
        rows = footer.model_panel(
            cols=78, items=items, selected=0, max_rows=6, effort_note="fixed"
        )
        text = plain("\n".join(rows))
        assert "effort fixed" in text
        assert "\u25a0" not in text

    def test_the_note_gives_way_like_the_cluster(self):
        items = [footer.MenuItem("deepai-cyber", "", "provider · 320k", "deepai::deepai-cyber")]
        rows = footer.model_panel(
            cols=44, items=items, selected=0, max_rows=6, effort_note="fixed"
        )
        assert "effort" not in plain("\n".join(rows))

    def test_the_note_never_replaces_a_real_ladder(self):
        items = [footer.MenuItem("kimi-k3", "", "deepai · 320k", "deepai::kimi-k3")]
        rows = footer.model_panel(
            cols=78,
            items=items,
            selected=0,
            max_rows=6,
            effort_levels=self.LEVELS,
            effort_level="low",
            effort_note="fixed",
        )
        text = plain("\n".join(rows))
        assert "\u25a0" in text and "effort fixed" not in text

    def test_a_narrow_pane_keeps_the_name_and_drops_the_cluster(self):
        items = [footer.MenuItem("claude-sonnet-4-5", "", "anthropic · ◉ · 200k", "a::y")]
        rows = self._cluster_rows(items, cols=40)
        text = plain("\n".join(rows))
        assert "claude-sonnet-4-5" in text  # the name is what a narrow pane owes you
        assert "\u25a0" not in text
        assert all(len(plain(row)) <= 40 for row in rows)


class TestHintRow:
    def test_contains_segments(self):
        row = footer.hint_row(
            cols=80,
            permission="auto",
            model="anthropic/claude-opus-4",
            effort="high",
            context_used=12000,
            context_total=200000,
            workspace="/tmp/proj",
            branch="main",
        )
        text = plain(row)
        assert "auto" in text
        assert "opus 4" in text
        assert "high" in text
        assert "main" in text

    def test_context_is_a_meter(self):
        row = footer.hint_row(
            cols=100,
            permission="",
            model="",
            effort="",
            context_used=56_000,
            context_total=320_000,
            workspace="",
        )
        assert footer.context_meter(56_000, 320_000) == "██░░░░░░░░ 18%"
        assert "██░░░░░░░░ 18%" in plain(row)

    def test_meter_shows_as_soon_as_context_is_spent(self):
        # An empty bar at 0.01% and at 0 answers nothing.
        assert footer.context_meter(1, 320_000) == "█░░░░░░░░░ 0.01%"

    def test_a_million_token_window_does_not_read_zero(self):
        # A whole short session sits under 1% of a million-token window, and
        # `0%` there reads as a meter that stopped working.
        million = 1_048_576
        assert footer.context_meter(900, million) == "█░░░░░░░░░ 0.09%"
        assert footer.context_meter(5_800, million) == "█░░░░░░░░░ 0.55%"

    def test_the_reading_moves_between_turns(self):
        # The digits have to be fine enough that one more turn changes them.
        million = 1_048_576
        assert footer.context_meter(5_800, million) != footer.context_meter(5_900, million)
        assert footer.context_meter(10_731, million) == "█░░░░░░░░░ 1.0%"

    def test_meter_widens_the_bar_with_use(self):
        million = 1_048_576
        assert footer.context_meter(200_000, million).startswith("██░")
        assert footer.context_meter(500_000, million).startswith("█████░")
        assert footer.context_meter(million, million).startswith("██████████")

    def test_meter_over_the_window_is_honest(self):
        # Past the window the reading is real, not clamped to a tidy 100%.
        assert footer.context_meter(1_200_000, 1_048_576) == "██████████ 114%"

    def test_meter_without_a_total_is_a_count(self):
        assert footer.context_meter(56_000, None) == "56k"

    def test_meter_with_nothing_used_is_absent(self):
        row = footer.hint_row(
            cols=100,
            permission="",
            model="",
            effort="",
            context_used=0,
            context_total=320_000,
            workspace="",
        )
        assert footer.context_meter(0, 320_000) == ""
        assert "░" not in plain(row)

    def test_hint_has_no_unseen_text(self):
        row = footer.hint_row(
            cols=100,
            permission="auto",
            model="",
            effort="",
            context_used=0,
            context_total=None,
            workspace="",
        )
        assert "new lines" not in plain(row)

    def test_custom_composer_prompt(self):
        rows, caret_row, caret_col = composer_rows("hi", 2, 20, 1, prompt="⌕ ")
        assert rows[0].startswith("⌕ ")
        assert (caret_row, caret_col) == (0, 4)


class TestJumpToLatestPill:
    def test_label_and_fill(self):
        row = footer.jump_to_latest_pill(80)
        assert "↓ Jump to latest message Ctrl+End" in plain(row)
        assert "\x1b[48;" in row

    def test_is_centred(self):
        from ctx.term import ansi

        row = footer.jump_to_latest_pill(60)
        visible = ansi.strip_ansi(row)
        start = visible.index("↓")
        end = start + len("↓ Jump to latest message Ctrl+End")
        assert abs(start - (60 - end)) <= 1

    def test_is_clickable(self):
        from ctx.term import ansi

        row = footer.jump_to_latest_pill(80)
        assert ansi.link_at(row, ansi.width(row) // 2) == footer.JUMP_TO_LATEST_URI

    def test_narrow_terminal_clips(self):
        from ctx.term import ansi

        row = footer.jump_to_latest_pill(20)
        assert ansi.width(row) == 20
