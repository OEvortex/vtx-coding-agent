"""Thinking block geometry, and the width contract every block keeps."""

from typing import ClassVar

from ctx.code.tui import blocks
from ctx.term import ansi


def rows(block: blocks.Block, width: int = 80) -> list[str]:
    return [ansi.strip_ansi(row) for row in block.rows(width)]


def pin_budget(monkeypatch, value: int | None) -> None:
    monkeypatch.setattr(blocks, "thinking_line_budget", lambda: value)


class TestThinking:
    def test_live_thought_streams_under_a_spine(self, monkeypatch):
        pin_budget(monkeypatch, 2)
        block = blocks.Thinking(text="one\ntwo\nthree", streaming=True)
        out = rows(block)
        assert out[0] == "● Thinking"  # no duration until it finishes
        assert all(row.startswith("│ ") for row in out[1:])
        assert len(out) == 4  # every row, folding is for finished thoughts only

    def test_finished_thought_reports_its_duration(self, monkeypatch):
        pin_budget(monkeypatch, 5)
        out = rows(blocks.Thinking(text="short", streaming=False, elapsed=4.0))
        assert out[0] == "● Thinking · 4.0s"

    def test_folded_rows_use_the_tree_and_count_the_rest(self, monkeypatch):
        pin_budget(monkeypatch, 1)
        out = rows(blocks.Thinking(text="one\ntwo\nthree", streaming=False, elapsed=1.0))
        assert out[0] == "● Thinking · 1.0s"
        assert out[1].startswith("├ ")
        assert out[2] == "└ ... (2 more rows)"

    def test_everything_shown_uses_fork_then_last(self, monkeypatch):
        pin_budget(monkeypatch, 50)
        out = rows(blocks.Thinking(text="one\ntwo\nthree", streaming=False, elapsed=1.0))
        assert out[1].startswith("├ ")
        assert out[2].startswith("├ ")
        assert out[3].startswith("└ ")
        assert not any("more row" in row for row in out)

    def test_empty_thought_is_only_the_header(self, monkeypatch):
        pin_budget(monkeypatch, 2)
        assert rows(blocks.Thinking(text="", streaming=False, elapsed=0.5)) == [
            "● Thinking · 0.5s"
        ]


class TestWidthContract:
    """No block may draw a row wider than the width it was given.

    One extra cell wraps the terminal, shifts every row below it and leaves the
    composer sitting on the divider, so this is a hard rule rather than taste.
    """

    DIFF: ClassVar[list[tuple[str, str, str]]] = [
        (" ", "83", "    def _rebuild(self, width: int) -> None:"),
        ("-", "85", "        self._rows = rows"),
        ("+", "85", "        if self.scroll > 0:"),
        ("+", "87", "            self.scroll = max(0, self.scroll + len(rows) - len(self._rows))"),
        (" ", "89", "        self._width = width"),
    ]

    def test_diff_rows_fit_every_width(self):
        for width in range(40, 160):
            block = blocks.DiffOutput(lines=self.DIFF, path="a/b/viewport.py")
            for row in block.rows(width):
                assert ansi.width(row) <= width, (width, ansi.strip_ansi(row))

    def test_diff_wraps_instead_of_clipping_the_line(self):
        rows = [ansi.strip_ansi(r) for r in blocks.DiffOutput(lines=self.DIFF).rows(80)]
        joined = "".join(rows)
        assert "self.scroll + len(rows) - len(self._rows)" not in joined  # it wrapped
        assert "self._max_scroll" not in joined
        assert any("len(self._rows))" in row for row in rows)

    def test_a_long_command_elides_to_one_row(self):
        command = "rg -n 'self.scroll' packages/code/src/ctx/code | head -40"
        rows = blocks.ShellRun(command=command, output="", done=False).rows(40)
        assert len(rows) == 1
        assert ansi.width(rows[0]) <= 40

    def test_narrow_notice_does_not_take_the_whole_word_as_a_char(self):
        # A word holding an escape sequence used to be measured as characters.
        note = blocks.Notice(topic="provider", body="invalid key in **~/.ctx/config.yml**")
        for width in range(20, 60):
            for row in note.rows(width):
                assert ansi.width(row) <= width, (width, ansi.strip_ansi(row))


class TestSpacing:
    """Blocks are separated by one blank row, tool groups included.

    A tool group welded to the reply above it reads as part of that sentence,
    and two groups in a row read as one; a blank row is what keeps each block
    its own thought.
    """

    def test_every_kind_gets_a_gap_after_the_first(self):
        kinds = ("welcome", "user", "thinking", "assistant", "tool", "notice", "usage")
        for kind in kinds:
            assert blocks.spacing("assistant", kind) == 1
            assert blocks.spacing("tool", kind) == 1

    def test_nothing_precedes_the_first_block(self):
        assert blocks.spacing(None, "tool") == 0

    def test_a_tool_group_is_flanked_by_blank_rows(self):
        from ctx.code.tui.viewport import Viewport

        class Stub(blocks.Block):
            kind = "tool"

            def __init__(self, kind: str, lines: list[str]) -> None:
                self.kind = kind
                self._lines = lines

            def rows(self, width: int) -> list[str]:
                return self._lines

        viewport = Viewport()
        viewport.add(Stub("assistant", ["reply"]))
        viewport.add(Stub("tool", ["● Ran ls"]))
        viewport.add(Stub("notice", ["done"]))
        rows = [ansi.strip_ansi(row) for row in viewport.lines(40)]
        assert rows == ["reply", "", "● Ran ls", "", "done"]

    def test_a_patch_diff_stays_welded_under_its_row(self):
        from ctx.code.tui.viewport import Viewport

        viewport = Viewport()
        viewport.add(blocks.ApplyPatchToolStatus(path="a.py", added=1, status="ok"))
        viewport.add(blocks.DiffOutput(lines=[("+", "1", "x = 1")], path="a.py"))
        rows = [ansi.strip_ansi(row) for row in viewport.lines(80)]
        assert rows[0].startswith("● Edited a.py")
        assert rows[1].startswith("  ± a.py")  # no blank row between them


class TestTurnSummary:
    def test_the_recap_carries_no_usage(self):
        block = blocks.TurnSummary(recap="Ran 1 command · edited 1 file", seconds=10.0)
        assert rows(block) == ["  Ran 1 command · edited 1 file · 10s"]

    def test_a_recap_with_no_measured_duration_still_reads(self):
        assert rows(blocks.TurnSummary(recap="Explored 2 files")) == ["  Explored 2 files · 0s"]


class TestRecapCard:
    def test_the_note_rides_in_the_top_rule_and_the_facts_in_the_bottom(self):
        block = blocks.RecapCard(
            text="You were migrating auth to JWT.",
            note="you asked",
            files=4,
            added=126,
            removed=19,
        )
        out = rows(block)
        assert out[0].startswith("╭─ ✦ recap ")
        assert out[0].endswith(" you asked ─╮")
        assert out[1] == "│ " + "You were migrating auth to JWT.".ljust(74) + " │"
        assert "edited 4 files · +126 -19" in out[-1]
        assert out[-1].endswith("╯")

    def test_a_recap_without_a_change_has_a_plain_foot(self):
        out = rows(blocks.RecapCard(text="Read two files.", note="8s quiet"))
        assert out[-1].startswith("╰─")
        assert "edited" not in out[-1]

    def test_the_body_is_markdown_so_code_spans_read_like_a_reply(self):
        raw = blocks.RecapCard(text="Watch `jobs.py` here.", note="you asked").rows(80)[1]
        assert "jobs.py" in ansi.strip_ansi(raw)
        assert "\x1b[38;5;255m" in raw  # inline code keeps the reply's colour

    def test_drafting_draws_the_same_box_with_a_spinner(self):
        out = rows(blocks.RecapCard(drafting=True, note="drafting", started=0.0))
        assert out[0].startswith("╭─ ") and " recap " in out[0]
        assert out[0].endswith(" drafting ─╮")
        assert out[1].startswith("│ reading the session…")
        assert len(out) == 3

    def test_every_row_is_exactly_the_box_width(self):
        for width in (80, 44, 30):
            for row in blocks.RecapCard(text="One long line. " * 8, note="x", files=1).rows(width):
                assert ansi.width(row) == width - 2


class TestAssistantStreaming:
    """A live reply renders its settled prefix once, its tail fresh.

    The streaming rows must match a whole render at every point the stream
    can be sampled: the prefix cache may only ever serve rows the finished
    reply would have produced anyway.
    """

    DOC = (
        "First paragraph with **bold** and a [link](https://example.com).\n\n"
        "Second paragraph, still arriving\nacross a soft line break.\n\n"
        "```python\nx = 1\n\ny = 2\n```\n\n"
        "| A | B |\n|---|---|\n| 1 | 2 |\n\n"
        "Costs $5, uses $HOME, and $$x + y$$ math.\n\n"
        "- a list item\n- another\n\n"
        "Closing paragraph."
    )

    def test_streaming_rows_match_a_whole_render_at_every_prefix(self):
        block = blocks.Assistant(text="", streaming=True)
        for end in range(0, len(self.DOC) + 1, 3):
            prefix = self.DOC[:end]
            block.text = prefix
            whole = blocks.Assistant(text=prefix, streaming=False)
            assert block.rows(60) == whole.rows(60), f"prefix of {end} chars diverged"

    def test_a_finished_block_does_not_stream(self):
        block = blocks.Assistant(text=self.DOC, streaming=True)
        block.streaming = False
        assert block.rows(60) == blocks.Assistant(text=self.DOC).rows(60)


def test_notice_has_a_gutter_and_a_fold_chip():
    note = blocks.Notice(body="rate limited", tone="warning", detail="429 Too Many Requests")
    blocks.set_expanded(False)
    try:
        folded = "\n".join(ansi.strip_ansi(row) for row in note.rows(60))
        assert folded.splitlines()[0].startswith("│")
        assert "▸ detail" in folded
        assert "429" not in folded  # detail stays folded
        blocks.set_expanded(True)
        expanded = "\n".join(ansi.strip_ansi(row) for row in note.rows(60))
        assert "▾ detail" in expanded
        assert "429 Too Many Requests" in expanded
    finally:
        blocks.set_expanded(False)
