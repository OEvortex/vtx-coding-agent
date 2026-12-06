"""The search row and its detail block: what they say, and that they fit."""

import asyncio
from typing import cast

import pytest
from ctx.code import app
from ctx.code.app import VxApp
from ctx.code.tui import blocks
from ctx.term import ansi
from ctx.term.terminal import Terminal


def plain(row: str) -> str:
    return ansi.strip_ansi(row).rstrip()


def row(
    *,
    pattern: str = "needle",
    mode: str = "content",
    status: str = "ok",
    scope: str = "",
    glob: str = "",
    backend: str = "",
    matches: int = 0,
    files: int = 0,
    total: int = 0,
    scanned: int = 0,
    error: str = "",
    elapsed: float | None = 0.025,
) -> blocks.SearchToolStatus:
    return blocks.SearchToolStatus(
        pattern=pattern,
        mode=mode,
        status=status,
        scope=scope,
        glob=glob,
        backend=backend,
        matches=matches,
        files=files,
        total=total,
        scanned=scanned,
        error=error,
        elapsed=elapsed,
    )


class TestRow:
    def test_a_content_search_reads_like_a_sentence(self):
        found = row(matches=3, files=2)
        assert plain(found.rows(100)[0]) == "● Searched needle · 3 matches in 2 files · 25ms ✓"

    def test_one_match_is_singular(self):
        assert "1 match in 1 file" in plain(row(matches=1, files=1).rows(100)[0])

    def test_running_says_searching(self):
        line = plain(row(status="running", elapsed=None).rows(100)[0])
        assert line.startswith("● Searching needle")
        assert "✓" not in line

    def test_files_mode_reads_found(self):
        found = row(mode="files", pattern="*.py", files=6)
        assert plain(found.rows(100)[0]) == "● Found *.py · 6 files · 25ms ✓"

    def test_files_mode_counts_what_it_showed(self):
        found = row(mode="files", pattern="*.py", files=4, total=32)
        assert "4 of 32 files" in plain(found.rows(100)[0])

    def test_nothing_found_says_what_it_looked_at(self):
        found = row(matches=0, files=0, scanned=537)
        assert plain(found.rows(100)[0]) == "● Searched needle · no matches in 537 files · 25ms ✓"

    def test_a_fallback_backend_names_itself(self):
        found = row(matches=3, files=2, backend="git grep")
        assert "· git grep" in plain(found.rows(100)[0])

    def test_the_first_choice_backend_stays_quiet(self):
        assert "rg" not in plain(row(matches=3, files=2, backend="rg").rows(100)[0])
        assert "fd" not in plain(row(mode="files", files=2, backend="fd").rows(100)[0])

    def test_a_scope_is_shown_when_it_is_not_the_cwd(self):
        found = row(matches=1, files=1, scope="packages/code/src")
        assert "· packages/code/src" in plain(found.rows(100)[0])

    def test_a_refusal_is_a_sentence_not_a_count(self):
        found = row(status="error", error="refusing to search / · give a path or a glob")
        line = plain(found.rows(100)[0])
        assert line.startswith("● Couldn't search · refusing to search /")
        assert "✓" not in line

    def test_milliseconds_not_tenths(self):
        assert "25ms" in plain(row(elapsed=0.025).rows(100)[0])
        assert "1.5s" in plain(row(elapsed=1.5).rows(100)[0])

    def test_a_long_pattern_is_clipped_not_wrapped(self):
        long = row(pattern="x" * 200, matches=1, files=1)
        assert len(long.rows(100)) == 1
        assert ansi.width(long.rows(100)[0]) <= 100

    def test_category_follows_the_mode(self):
        assert row().category == "read"
        assert row(mode="files").category == "list"

    def test_files_mode_joins_a_group_as_a_listing(self):
        group = blocks.ToolGroup(calls=[row(mode="files", files=2), row(matches=2, files=1)])
        header = plain(group.rows(100)[0])
        assert "listed" in header.lower()


class TestResults:
    """Under a collapsed search row: nothing. Expanded: which patterns hit."""

    def detail(self, counts: tuple[tuple[str, int], ...]) -> blocks.SearchResults:
        return blocks.SearchResults(counts=counts)

    def expanded_detail(self, block: blocks.SearchResults, width: int = 100) -> list[str]:
        blocks.set_expanded(True)
        try:
            return [plain(r) for r in block.rows(width)]
        finally:
            blocks.set_expanded(False)

    def test_a_search_draws_no_hits(self):
        # A preview is a pager; the row already says how many were found.
        assert self.detail(()).rows(100) == []
        assert self.detail((("needle", 3),)).rows(100) == []

    def test_the_summary_row_is_all_a_collapsed_search_draws(self):
        # The per-alternative breakdown is detail, not summary: collapsed, a
        # search is its one line -- "Searched x · 40 of 67 matches ..." -- and
        # the counts stay behind ctrl+o instead of leaking under the row.
        block = self.detail(
            (("deepai", 50), ("load_deepai_credentials", 2), ("is_deepai_model", 0))
        )
        assert block.rows(100) == []
        assert self.expanded_detail(block) == [
            "  deepai 50 · load_deepai_credent… 2 · is_deepai_model 0"
        ]

    def test_the_zero_is_kept_when_expanded(self):
        rows = self.expanded_detail(self.detail((("needle", 3), ("absent", 0))))
        assert rows == ["  needle 3 · absent 0"]

    @pytest.mark.parametrize("width", [20, 40, 60, 80, 100, 140, 200])
    def test_every_row_fits_every_width(self, width: int):
        detail = self.detail((("needle", 3), ("a-very-long-alternative-name", 0)))
        blocks.set_expanded(True)
        try:
            rows = detail.rows(width)
        finally:
            blocks.set_expanded(False)
        for line in rows:
            assert ansi.width(line) <= width

    def test_a_single_pattern_draws_nothing_until_asked(self):
        block = app._search_results(
            {"counts": [["needle", 3]], "rows": [{"path": "a.py", "line": 1, "text": "x"}]}
        )
        assert block is not None  # placed, so ctrl+o has something to open
        assert block.rows(80) == []

    def test_counts_are_drawn_below_the_search_row_only_when_expanded(self):
        block = app._search_results({"counts": [["needle", 3], ["absent", 0]]})
        assert block is not None
        assert block.rows(80) == []
        assert self.expanded_detail(block, 80) == ["  needle 3 · absent 0"]

    def test_hits_come_back_only_when_expanded(self):
        ui = {
            "rows": [
                {"path": "a.py", "line": 3, "text": "needle = 1"},
                {"path": "a.py", "line": 12, "text": "needle = 2"},
            ],
            "total": 2,
        }
        block = app._search_results(ui)
        assert block is not None
        assert block.rows(80) == []
        blocks.set_expanded(True)
        try:
            assert [plain(r) for r in block.rows(80)] == [
                "  a.py",
                "   3 │ needle = 1",
                "  12 │ needle = 2",
            ]
        finally:
            blocks.set_expanded(False)


class TestGrouping:
    def test_a_search_joins_the_reads_the_group_already_names(self):
        group = blocks.ToolGroup(calls=[row(matches=2, files=1), blocks.ToolStatus(name="read")])
        assert "read files" in plain(group.rows(100)[0]).lower()

    def test_several_calls_keep_one_row_each(self):
        group = blocks.ToolGroup(
            calls=[row(pattern="a", matches=1, files=1), row(pattern="b", matches=0, scanned=10)]
        )
        rows = [plain(r) for r in group.rows(100)]
        assert len(rows) == 3
        assert rows[1].startswith("├ Searched a")
        assert rows[2].startswith("└ Searched b")

    def test_grouped_searches_show_counts_under_their_own_row_only_when_expanded(self):
        class StubTerminal:
            _fd = -1

            def size(self):
                return 24, 80

            def write(self, data):
                pass

            def enter(self):
                pass

            def exit(self):
                pass

        app = VxApp(cwd="/tmp", terminal=cast(Terminal, StubTerminal()))
        app._ready = asyncio.Event()
        app._ready.set()
        first = row(pattern="alpha", status="ok")
        second = row(pattern="beta", status="ok")
        group = blocks.ToolGroup(calls=[first, second])
        app._tool_blocks.update({"alpha": first, "beta": second})
        app._tool_groups.update({"alpha": group, "beta": group})

        app._place_detail("beta", blocks.SearchResults(counts=(("beta", 1), ("absent", 0))))
        app._place_detail("alpha", blocks.SearchResults(counts=(("alpha", 2), ("absent", 0))))

        # Collapsed, the group is header + one row per search and nothing leaks.
        rows = [plain(line) for line in group.rows(100)]
        assert len(rows) == 3
        assert rows[1].startswith("├ Searched alpha")
        assert rows[2].startswith("└ Searched beta")

        blocks.set_expanded(True)
        try:
            rows = [plain(line) for line in group.rows(100)]
        finally:
            blocks.set_expanded(False)
        assert len(rows) == 5
        assert rows[1].startswith("├ Searched alpha")
        assert "alpha 2 · absent 0" in rows[2]
        assert rows[3].startswith("└ Searched beta")
        assert "beta 1 · absent 0" in rows[4]


class TestFailedRow:
    """A failure has to say what failed; `no results` is not a reason."""

    class _Text:
        def __init__(self, text: str) -> None:
            self.text = text

    class _Result:
        is_error = True
        ui_data = None

        def __init__(self, text: str) -> None:
            self.content = [TestFailedRow._Text(text)]

    def test_a_harness_error_is_not_called_no_results(self):
        block = blocks.SearchToolStatus(name="search", pattern="needle")
        block.status = "error"
        assert "no results" in blocks._tool_row(block, 120, "")

        app._apply_search(block, self._Result("Expecting ',' delimiter: line 1 column 108"))
        drawn = blocks._tool_row(block, 120, "")
        assert "no results" not in drawn
        assert "delimiter" in drawn


class TestNoMatchRow:
    def test_a_file_scope_says_no_matches_plainly(self):
        drawn = plain(blocks._tool_row(row(matches=0, files=0, scanned=0), 100, ""))
        assert "no matches" in drawn
        assert "0 files" not in drawn

    def test_a_tree_scope_says_how_many_files_it_looked_in(self):
        drawn = plain(blocks._tool_row(row(matches=0, files=0, scanned=44), 100, ""))
        assert "no matches in 44 files" in drawn
