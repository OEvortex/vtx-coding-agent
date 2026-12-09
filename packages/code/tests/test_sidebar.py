"""The sidebar: the plan and the terminals, real data, and the frame around it."""

import asyncio
import time
from typing import cast

import pytest
from ctx.code import prefs
from ctx.code.app import (
    _MIN_TRANSCRIPT_COLS,
    _RULE_GAP,
    _TERMINAL_LINGER_SECONDS,
    VxApp,
    _job_rows,
)
from ctx.code.jobs import REGISTRY, Job
from ctx.code.tui import blocks
from ctx.code.tui.sidebar import JobRow, Sidebar, Stats, Todo, sidebar_cols
from ctx.core.events import ToolResultEvent
from ctx.protocol.types import TextContent, ToolResultMessage
from ctx.term import ansi
from ctx.term.terminal import Terminal


class StubTerminal:
    _fd = -1

    def __init__(self, cols: int = 100, rows: int = 26) -> None:
        self.cols, self.rows = cols, rows

    def size(self) -> tuple[int, int]:
        return self.rows, self.cols

    def write(self, data: str) -> None:
        pass

    def enter(self) -> None:
        pass

    def exit(self) -> None:
        pass


@pytest.fixture(autouse=True)
def _own_prefs(tmp_path, monkeypatch):
    """Every test here gets its own prefs file; the real one is not ours."""
    monkeypatch.setattr(prefs, "prefs_path", lambda: tmp_path / "vx-prefs.json")


@pytest.fixture(autouse=True)
def _quiet_registry():
    """A job another test started must not appear in this one's panel."""
    REGISTRY.jobs.clear()
    REGISTRY._next = 0
    yield
    REGISTRY.jobs.clear()
    REGISTRY._next = 0


def plain(rows: list[str]) -> list[str]:
    return [ansi.strip_ansi(row).rstrip() for row in rows]


def make_app(cols: int = 100, rows: int = 26) -> VxApp:
    app = VxApp(cwd="/tmp", terminal=cast(Terminal, StubTerminal(cols, rows)))
    app._ready = asyncio.Event()
    app._ready.set()
    return app


def give_plan(app: VxApp, *todos: Todo) -> VxApp:
    """Put work in the panel and let it follow, the way a tool result does."""
    app._sidebar.todos = list(todos)
    app._sync_sidebar()
    return app


def give_jobs(app: VxApp, *rows: JobRow) -> VxApp:
    app._sidebar.jobs = list(rows)
    app._sync_sidebar()
    return app


def has_panel(app: VxApp) -> bool:
    app._draw(force=True)
    return any(("PLAN" in row or "TERMINALS" in row) for row in plain(app._frame))


# -- layout ----------------------------------------------------------------


def test_the_panel_never_takes_more_than_a_quarter_of_the_width():
    assert sidebar_cols(132, 34) == 30
    assert sidebar_cols(100, 26) == 25
    assert sidebar_cols(240, 40) == 30


def test_a_small_terminal_gets_no_panel_at_all():
    # A canvas narrower than a diff hunk, or shorter than both sections.
    assert sidebar_cols(90, 26) == 0
    assert sidebar_cols(100, 16) == 0
    assert sidebar_cols(92, 20) == sidebar_cols(92, 20) > 0


def test_the_panel_fills_exactly_the_height_it_is_given():
    panel = Sidebar([Todo("read it", "done")], [JobRow("j1", "npm run dev", label="3s")])
    for height in (3, 4, 7, 12, 30):
        assert len(panel.rows(30, height)) == height
    assert len(Sidebar().rows(30, 5)) == 5


def test_no_row_is_wider_than_the_panel():
    todos = [Todo("a step " * 12, "active"), Todo("another step", "done")]
    jobs = [JobRow("j1", "npm run dev --host 0.0.0.0 " * 2, "running", "12s")]
    for width in (12, 18, 24, 30, 61):
        for height in range(3, 40):
            for todos_open in (True, False):
                for jobs_open in (True, False):
                    panel = Sidebar(todos, jobs, todos_open, jobs_open)
                    for row in panel.rows(width, height):
                        assert ansi.width(row) <= max(width, 0), (width, height, row)


# -- the plan --------------------------------------------------------------


def test_the_plan_shows_status_glyphs_and_a_count():
    panel = Sidebar([Todo("read", "done"), Todo("write", "active"), Todo("test")])
    text = "\n".join(plain(panel.rows(30, 12)))
    assert "1/3" in text
    assert "✓ read" in text
    assert "▸ write" in text
    assert "○ test" in text


def test_the_header_is_one_line_with_a_progress_meter():
    panel = Sidebar([Todo("read", "done"), Todo("write", "active")])
    rows = plain(panel.rows(30, 12))
    assert rows[0].startswith("▾ PLAN")
    assert rows[0].endswith("1/2")
    assert "━" in rows[0]  # filled progress sits in the header, not a separate rule
    assert rows[0].count("━") < 30


def test_a_folded_plan_keeps_the_active_step():
    # Folded, the section still answers "what is it doing now".
    panel = Sidebar([Todo("read", "done"), Todo("write the panel", "active")], todos_open=False)
    rows = plain(panel.rows(30, 8))
    assert "▸ PLAN" in rows[0]
    assert "write the panel" in rows[1]
    assert "read" not in "\n".join(rows)


def test_a_long_plan_says_how_much_is_cut_not_that_it_ended():
    panel = Sidebar([Todo(f"step {i}") for i in range(12)])
    text = "\n".join(plain(panel.rows(30, 12)))
    assert "more…" in text
    assert "12" not in text.split("more…")[0].splitlines()[-1]


# -- the terminals ---------------------------------------------------------


def test_the_terminals_header_counts_running_out_of_total():
    panel = Sidebar(
        [Todo("read", "active")],
        [
            JobRow("j1", "npm run dev", "running", "12s"),
            JobRow("j2", "uv run pytest -q", "done", "4s"),
            JobRow("j3", "make release", "failed", "2 · 11s"),
        ],
    )
    rows = plain(panel.rows(30, 20))
    assert "1/3" in "\n".join(rows)
    assert "TERMINALS" in "\n".join(rows)


def test_every_terminal_row_is_openable():
    panel = Sidebar(
        [], [JobRow("j1", "npm run dev", "running", "12s"), JobRow("j2", "pytest", "done", "4s")]
    )
    panel.rows(30, 20)
    assert sorted(panel.job_hits.values()) == ["j1", "j2"]
    for row in plain(panel.rows(30, 20)):
        if "npm run dev" in row or "pytest" in row:
            assert row.rstrip().endswith("›")


def test_a_folded_section_keeps_its_header_only():
    panel = Sidebar([], [JobRow("j1", "npm run dev", "running", "12s")], jobs_open=False)
    rows = plain(panel.rows(30, 20))
    assert any("▸ TERMINALS" in row for row in rows)
    assert "npm run dev" not in "\n".join(rows)


def test_finished_jobs_show_how_they_ended():
    panel = Sidebar(
        [],
        [JobRow("j3", "make release", "failed", "2 · 11s"), JobRow("j1", "dev", "running", "9s")],
    )
    text = "\n".join(plain(panel.rows(30, 16)))
    assert "2 · 11s" in text
    assert "✕" in text
    assert "●" in text


def test_the_registry_is_what_the_panel_draws():
    REGISTRY.jobs["j1"] = Job(id="j1", command="npm run dev", proc=None, group=None)
    REGISTRY._next = 1
    assert [row.id for row in _job_rows()] == ["j1"]
    assert _job_rows()[0].status == "running"


def test_the_panel_lists_only_running_tasks():
    # An old finished task is not drawn beside the running ones.
    REGISTRY.jobs["j1"] = Job(id="j1", command="npm run dev", proc=None, group=None)
    REGISTRY.jobs["j2"] = Job(id="j2", command="uv run pytest -q", proc=None, group=None)
    REGISTRY.jobs["j2"].status = "done"
    REGISTRY.jobs["j2"].ended = time.monotonic() - 100
    REGISTRY._next = 2
    assert [row.id for row in _job_rows()] == ["j1"]


def test_a_finished_task_lingers_then_drops():
    app = make_app(100, 26)
    REGISTRY.jobs["j1"] = Job(id="j1", command="npm run dev", proc=None, group=None)
    REGISTRY._next = 1
    assert has_panel(app)  # running: it shows in Terminals
    # Finished just now: it lingers so its final state is readable.
    REGISTRY.jobs["j1"].status = "done"
    REGISTRY.jobs["j1"].ended = time.monotonic()
    app._draw(force=True)
    assert "TERMINALS" in "\n".join(plain(app._frame))
    # Past the linger window it drops, and the section hides -- the panel stays.
    REGISTRY.jobs["j1"].ended = time.monotonic() - _TERMINAL_LINGER_SECONDS - 1
    app._draw(force=True)
    assert app._show_sidebar is True
    assert "TERMINALS" not in "\n".join(plain(app._frame))


def test_a_user_closed_panel_stays_closed_through_new_work():
    app = give_plan(make_app(100, 26), Todo("read", "active"))
    assert app._show_sidebar
    app._handle_key("alt+t")  # the user closes it
    assert not app._show_sidebar
    give_plan(app, Todo("read", "active"), Todo("write it", "active"))  # new work arrives
    assert not app._show_sidebar  # still closed: the user's choice is respected


# -- the frame -------------------------------------------------------------


def test_the_panel_sits_beside_the_transcript_and_the_composer_stops_at_the_rule():
    app = make_app(100, 26)
    app.viewport.add(blocks.Assistant(text="hello"))
    give_plan(app, Todo("read", "active"))
    app._draw(force=True)
    frame = app._frame
    assert len(frame) == 26
    assert all(ansi.width(row) <= 100 for row in frame)
    assert "PLAN" in frame[0]
    # The rule sits _RULE_GAP columns past the transcript, on every body row.
    rule_col = app._side_main + _RULE_GAP
    for row in frame[: app._body_rows]:
        assert ansi.strip_ansi(row)[rule_col] == "│"
    # The composer no longer runs under the panel: it stops at the transcript.
    assert all(ansi.width(row) <= app._side_main for row in frame[app._body_rows :])


def test_ctrl_t_is_not_a_panel_toggle():
    app = give_plan(make_app(100, 26), Todo("read", "active"))
    assert has_panel(app)
    app._handle_key("ctrl+t")
    assert has_panel(app)


def test_ctrl_g_closes_both_sections():
    app = make_app(100, 26)
    app._sidebar.todos = [Todo("read", "active")]
    app._sidebar.jobs = [JobRow("j1", "dev", "running", "2s")]
    app._handle_key("ctrl+g")
    assert not app._sidebar.todos_open and not app._sidebar.jobs_open
    app._handle_key("ctrl+g")
    assert app._sidebar.todos_open and app._sidebar.jobs_open


def test_alt_t_hides_and_restores_the_whole_panel():
    app = give_plan(make_app(100, 26), Todo("read", "active"))
    assert has_panel(app)
    app._handle_key("alt+t")
    assert not has_panel(app)
    # While hidden, new work does not force the panel back open.
    give_plan(app, Todo("read", "active"), Todo("write", "active"))
    assert not has_panel(app)
    app._handle_key("alt+t")
    assert has_panel(app)


def test_alt_t_is_session_scoped():
    app = give_plan(make_app(100, 26), Todo("read", "active"))
    app._handle_key("alt+t")
    assert not has_panel(app)
    # A fresh session is not born hidden.
    fresh = give_plan(make_app(100, 26), Todo("read", "active"))
    assert has_panel(fresh)


def test_a_small_terminal_hides_the_panel_without_losing_it():
    app = give_plan(make_app(90, 26), Todo("read", "active"))
    assert not has_panel(app)
    app.term = cast(Terminal, StubTerminal(120, 30))
    assert has_panel(app)


def test_a_fresh_session_draws_no_panel():
    app = make_app(100, 26)
    app.viewport.add(blocks.Assistant(text="hello"))
    assert not has_panel(app)
    # and the transcript gets the whole width back
    assert "│" not in ansi.strip_ansi(app._frame[1])


# -- clicks ----------------------------------------------------------------


def sidebar_x(app: VxApp) -> int:
    # First column of the panel's content: past the gap and the rule.
    return app._side_main + _RULE_GAP + 3


def test_clicking_a_terminal_row_opens_its_drawer():
    app = make_app(100, 26)
    REGISTRY.jobs["j1"] = Job(id="j1", command="npm run dev", proc=None, group=None)
    REGISTRY._next = 1
    give_jobs(app, JobRow("j1", "npm run dev", "running", "2s"))
    app._draw(force=True)
    row = next(iter(app._sidebar.job_hits))
    app._mouse_key(f"mouse:left:{sidebar_x(app)}:{row + 1}")
    assert app._terminal is not None
    assert app._terminal.job is REGISTRY.jobs["j1"]


def test_clicking_a_terminal_row_is_not_swallowed_by_the_menu(monkeypatch):
    app = make_app(100, 26)
    REGISTRY.jobs["j1"] = Job(id="j1", command="npm run dev", proc=None, group=None)
    REGISTRY._next = 1
    give_jobs(app, JobRow("j1", "npm run dev", "running", "2s"))
    app._draw(force=True)
    row = next(iter(app._sidebar.job_hits))
    app._menu = {"kind": "test"}
    monkeypatch.setattr(app, "_menu_key", lambda _key: None)

    app._handle_key(f"mouse:left:{sidebar_x(app)}:{row + 1}")

    assert app._terminal is not None
    assert app._terminal.job is REGISTRY.jobs["j1"]


def test_clicking_the_section_header_folds_it():
    app = make_app(100, 26)
    give_plan(app, Todo("read", "active"))
    app._draw(force=True)
    app._mouse_key(f"mouse:left:{sidebar_x(app)}:{cast(int, app._sidebar.tasks_header_row) + 1}")
    assert not app._sidebar.todos_open
    app._mouse_key(f"mouse:left:{sidebar_x(app)}:{cast(int, app._sidebar.tasks_header_row) + 1}")
    assert app._sidebar.todos_open


def test_a_click_in_the_transcript_is_not_a_panel_click():
    app = make_app(100, 26)
    give_plan(app, Todo("read", "active"))
    app._draw(force=True)
    app._mouse_key(f"mouse:left:10:{cast(int, app._sidebar.tasks_header_row) + 1}")
    assert app._sidebar.todos_open


def test_dragging_the_divider_widens_the_panel():
    app = give_plan(make_app(100, 26), Todo("read", "active"))
    app._draw(force=True)
    start = app._side_main
    app._mouse_key(f"mouse:left:{start + _RULE_GAP + 1}:5")
    app._mouse_key(f"mouse:move:{start - 10}:5")
    app._mouse_key("mouse:release:1:5")
    app._draw(force=True)
    assert app._side_main < start  # divider moved left => wider panel


def test_dragging_the_divider_narrows_the_panel():
    app = give_plan(make_app(100, 26), Todo("read", "active"))
    app._draw(force=True)
    start = app._side_main
    app._mouse_key(f"mouse:left:{start + _RULE_GAP + 1}:5")
    app._mouse_key(f"mouse:move:{start + 15}:5")
    app._mouse_key("mouse:release:1:5")
    app._draw(force=True)
    assert app._side_main > start  # divider moved right => narrower panel


def test_the_divider_drag_leaves_the_transcript_a_floor():
    app = give_plan(make_app(100, 26), Todo("read", "active"))
    app._draw(force=True)
    app._mouse_key(f"mouse:left:{app._side_main + _RULE_GAP + 1}:5")
    app._mouse_key("mouse:move:1:5")
    app._mouse_key("mouse:release:1:5")
    app._draw(force=True)
    assert app._side_main == _MIN_TRANSCRIPT_COLS


# -- real events -----------------------------------------------------------


def test_the_plan_comes_from_the_todo_tool():
    app = make_app()
    app._handle_event(
        ToolResultEvent(
            tool_call_id="t1",
            tool_name="todo",
            result=ToolResultMessage(
                tool_call_id="t1",
                tool_name="todo",
                content=[TextContent(text="Plan")],
                ui_data={
                    "todos": [
                        {"text": "read the code", "status": "done"},
                        {"text": "write it", "status": "active"},
                    ]
                },
            ),
        )
    )
    assert [(t.text, t.status) for t in app._sidebar.todos] == [
        ("read the code", "done"),
        ("write it", "active"),
    ]


def test_a_started_job_opens_the_panel_by_itself():
    app = make_app(100, 26)
    REGISTRY.jobs["j1"] = Job(id="j1", command="npm run dev", proc=None, group=None)
    REGISTRY._next = 1
    assert has_panel(app)


def test_a_replayed_session_gets_its_plan_back():
    app = make_app()
    app._render_history_messages(
        [
            ToolResultMessage(
                tool_call_id="t1",
                tool_name="todo",
                content=[TextContent(text="Plan")],
                ui_data={"todos": [{"text": "read", "status": "done"}]},
            )
        ]
    )
    assert [t.text for t in app._sidebar.todos] == ["read"]


# -- the panel follows the work --------------------------------------------


def test_the_panel_follows_the_work_by_default():
    assert make_app(100, 26)._show_sidebar is False


def test_stale_pin_preferences_are_ignored():
    prefs.prefs_path().write_text(
        '{"sidebar_pinned": true, "sidebar_shown": true}', encoding="utf-8"
    )
    app = make_app(100, 26)
    assert app._show_sidebar is False
    assert not has_panel(app)


def test_folded_sections_come_back_folded():
    give_plan(make_app(100, 26), Todo("read", "active"))._handle_key("ctrl+g")
    fresh = make_app(100, 26)
    assert not fresh._sidebar.todos_open
    assert not fresh._sidebar.jobs_open
    fresh._sidebar.todos = [Todo("read", "active")]
    assert fresh._sidebar.rows(30, 10)[0].find("PLAN") >= 0


def test_a_prefs_file_from_before_the_terminals_keeps_its_fold():
    prefs.prefs_path().write_text('{"sidebar_files_open": false}', encoding="utf-8")
    _plan, jobs_open, _stats = prefs.sidebar_folds()
    assert jobs_open is False


def test_fold_preferences_survive_a_corrupt_file():
    prefs.prefs_path().write_text("{not json", encoding="utf-8")
    assert prefs.sidebar_folds() == (True, True, True)
    assert make_app(100, 26)._show_sidebar is False


def test_a_non_boolean_fold_pref_falls_back_to_the_default():
    prefs.prefs_path().write_text('{"sidebar_plan_open": "yes"}', encoding="utf-8")
    assert prefs.sidebar_folds() == (True, True, True)


# -- scrolling beside the panel ---------------------------------------------


def tall_app(cols: int = 140, rows: int = 30) -> VxApp:
    """A transcript long enough to scroll, with the plan open."""
    app = give_plan(make_app(cols, rows), Todo("wire the fix", "active"))
    for index in range(40):
        app.viewport.add(blocks.Assistant(text=f"row {index} " + "word " * 30))
    app._draw(force=True)
    return app


def test_scrolling_uses_the_transcript_column_not_the_terminal_width():
    """The scroll width must be the width the frame was painted at.

    Scrolling at the terminal width rebuilt every block at a width no frame
    used, and the rewrap delta landed in the scroll position: one wheel notch
    moved the window dozens of rows and the whole transcript was re-rendered
    twice per event.
    """
    app = tall_app()
    assert 0 < app._side_main < 140
    assert app._size()[0] == app._side_main


def test_one_wheel_notch_moves_three_rows():
    app = tall_app()
    app.viewport.scroll.bottom()
    app._mouse_key("mouse:wheelup:10:3")
    assert app.viewport.scroll == 3
    app._mouse_key("mouse:wheeldown:10:3")
    assert app.viewport.scroll == 0


def test_an_arrow_scrolls_a_few_lines_rather_than_a_screen():
    app = tall_app()
    app.viewport.scroll.bottom()
    app._handle_key("up")
    assert app.viewport.scroll == 3
    app._handle_key("down")
    assert app.viewport.scroll == 0
    app._handle_key("pageup")
    assert app.viewport.scroll > 3


def test_streaming_while_scrolled_back_holds_the_readers_row():
    """A reply streaming in must not drag the window out from under a reader."""
    app = tall_app()
    live = blocks.Assistant(text="first line\n\n")
    app.viewport.add(live)
    app._draw(force=True)
    app.viewport.scroll.by(6, *app._size())
    app._draw()
    top = app._frame[2]
    for _ in range(30):
        live.text += "another sentence that streams in while you read.\n\n"
        app.viewport.touch()
        app._draw()
    assert app._frame[2] == top
    assert app.viewport.unseen > 0


# -- live stats ------------------------------------------------------------


def _stats_plain(panel: Sidebar, width: int = 30, height: int = 12) -> list[str]:
    return [ansi.strip_ansi(row) for row in panel.rows(width, height)]


def test_stats_footer_shows_numbers_only():
    panel = Sidebar(
        todos=[Todo("a", "active")],
        stats=Stats(tps=182.0, cache=0.912, live=True, tps_series=[1, 2]),
    )
    rows = "\n".join(_stats_plain(panel))
    assert "182 tok/s" in rows
    assert "91.2%" in rows
    assert "STATS" not in rows  # no header
    assert "cache" not in rows  # no label or bar


def test_stats_footer_sits_at_the_bottom():
    panel = Sidebar(
        todos=[Todo("a", "active")], stats=Stats(tps=100.0, cache=0.5, live=False, tps_series=[1])
    )
    bottom = ansi.strip_ansi(panel.rows(30, 12)[-1])
    assert "100 tok/s" in bottom
    assert "50%" in bottom


def test_stats_footer_is_absent_without_data():
    panel = Sidebar(todos=[Todo("a", "active")], stats=Stats())
    rows = "\n".join(_stats_plain(panel))
    assert "tok/s" not in rows


def test_the_panel_opens_for_live_stats_without_a_plan():
    app = make_app(100, 26)
    app._is_running = True
    app._tel_tps_now = 150.0
    app._draw(force=True)
    assert app._show_sidebar
    assert any("tok/s" in ansi.strip_ansi(row) for row in app._frame)


def test_stats_fold_preference_round_trips():
    prefs.set_sidebar_folds(True, False, False)
    assert prefs.sidebar_folds() == (True, False, False)


# -- queued prompts and steering -------------------------------------------


def test_queued_prompts_show_a_folded_summary():
    app = make_app(100, 26)
    app._is_running = True
    app._pending_queue.extend(["switch to JWT", "then add the tests"])
    rows = "\n".join(ansi.strip_ansi(row) for row in app._queue_rows(60))
    assert "2 queued" in rows
    assert "alt+q to view" in rows
    assert "switch to JWT" not in rows  # folded: items hidden


def test_alt_q_expands_the_queued_prompts():
    app = make_app(100, 26)
    app._pending_queue.extend(["switch to JWT", "then add the tests"])
    app._handle_key("alt+q")
    assert app._queue_open
    rows = "\n".join(ansi.strip_ansi(row) for row in app._queue_rows(60))
    assert "1  switch to JWT" in rows
    assert "2  then add the tests" in rows
    app._handle_key("alt+q")
    assert not app._queue_open


def test_alt_enter_steers_the_running_turn():
    class FakeAgent:
        def __init__(self):
            self.steered: list[str] = []

        def steer(self, text):
            self.steered.append(text)

    app = make_app(100, 26)
    agent = FakeAgent()
    app._live_agent = agent
    app._is_running = True
    app._input = "reuse the existing helper"
    app._cursor = len(app._input)
    app._handle_key("alt+enter")
    assert agent.steered == ["reuse the existing helper"]
    assert app._input == ""


def test_alt_enter_is_a_newline_when_idle():
    app = make_app(100, 26)
    app._is_running = False
    app._input = "a"
    app._cursor = 1
    app._handle_key("alt+enter")
    assert app._input == "a\n"


def test_an_interrupt_is_reported_once():
    from ctx.core import InterruptedEvent

    app = make_app(100, 26)
    app._is_running = True
    for _ in range(3):
        app._handle_event(InterruptedEvent())
    notes = [
        b for b in app.viewport.blocks if isinstance(b, blocks.Notice) and "interrupted" in b.body
    ]
    assert len(notes) == 1


def _todo_result(*items: tuple[str, str]):
    from ctx.protocol.types import ToolResult

    todos = [{"text": text, "status": status} for text, status in items]
    return ToolResult(success=True, result="", ui_data={"todos": todos})


def test_a_finished_plan_lingers_then_hides():
    app = make_app(100, 26)
    app._note_result(_todo_result(("a", "done")))
    app._draw(force=True)
    assert any("PLAN" in ansi.strip_ansi(row) for row in app._frame)
    # The linger runs out -> the plan section hides, the panel stays open.
    app._plan_hide_at = time.monotonic() - 1
    app._draw(force=True)
    assert app._sidebar.tasks_hidden
    assert not any("PLAN" in ansi.strip_ansi(row) for row in app._frame)
    assert app._show_sidebar


def test_an_open_plan_cancels_a_pending_hide():
    app = make_app(100, 26)
    app._sidebar.tasks_hidden = True
    app._plan_hide_at = time.monotonic() + 60
    app._note_result(_todo_result(("b", "active")))
    assert not app._sidebar.tasks_hidden
    assert app._plan_hide_at is None


def test_cache_skips_a_missing_denominator():
    from ctx.protocol.types import Usage

    app = make_app(100, 26)
    app._cache_history.clear()
    # Cache reads but no uncached prompt count is a missing denominator, not 100%.
    app._tel_finish_turn(Usage(output_tokens=5, cache_read_tokens=900))
    assert not app._cache_history
    app._tel_finish_turn(Usage(input_tokens=100, output_tokens=5, cache_read_tokens=900))
    assert app._cache_history and abs(app._cache_history[-1] - 0.9) < 1e-9
