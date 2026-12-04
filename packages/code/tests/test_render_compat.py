"""Rendering compat: NO_COLOR/TERM=dumb fallback, reduced motion, resize."""

import asyncio
import time
from typing import cast

import pytest
from ctx.code.app import VxApp, _fit_size
from ctx.code.tui import ansi, theme
from ctx.code.tui.terminal import Terminal


def _clean_env(monkeypatch):
    for var in (
        "NO_COLOR",
        "TERM",
        "VX_THEME",
        "FX_THEME",
        "COLORFGBG",
        "VX_REDUCED_MOTION",
        "FX_REDUCED_MOTION",
    ):
        monkeypatch.delenv(var, raising=False)


class TestColorFallback:
    def test_no_color_empties_every_style_slot(self, monkeypatch):
        _clean_env(monkeypatch)
        monkeypatch.setenv("NO_COLOR", "1")
        theme.apply_theme(theme.FX_DARK)
        try:
            t = theme.current()
            assert t.divider_style == ""
            assert t.tag_style == ""
            assert t.syntax.keyword_style == ""
            assert t.inline_code_open == ""
            # Identity fields survive: the pick is still fx-dark, just plain.
            assert t.name == "fx-dark"
        finally:
            theme.apply_theme(theme.FX_DARK)

    def test_term_dumb_also_disables_color(self, monkeypatch):
        _clean_env(monkeypatch)
        monkeypatch.setenv("TERM", "dumb")
        theme.apply_theme(theme.FX_LIGHT)
        try:
            assert theme.current().green_style == ""
            assert theme.current().syntax.string_style == ""
        finally:
            theme.apply_theme(theme.FX_DARK)

    def test_markup_tags_are_consumed_not_printed(self, monkeypatch):
        _clean_env(monkeypatch)
        monkeypatch.setenv("NO_COLOR", "")
        theme.apply_theme(theme.FX_DARK)
        try:
            out = ansi.markup_to_ansi("[dim]quiet[/dim] text")
            assert "[dim]" not in out
            assert "quiet" in out
            assert "\x1b[" in out  # colors on: dim still emits SGR
        finally:
            theme.apply_theme(theme.FX_DARK)

    def test_colors_enabled_reports_the_env(self, monkeypatch):
        _clean_env(monkeypatch)
        assert theme.colors_enabled()
        monkeypatch.setenv("NO_COLOR", "")
        assert not theme.colors_enabled()
        monkeypatch.delenv("NO_COLOR")
        monkeypatch.setenv("TERM", "DUMB")
        assert not theme.colors_enabled()


class TestReducedMotion:
    def test_env_values(self, monkeypatch):
        _clean_env(monkeypatch)
        assert not theme.motion_reduced()
        monkeypatch.setenv("VX_REDUCED_MOTION", "1")
        assert theme.motion_reduced()
        monkeypatch.setenv("VX_REDUCED_MOTION", "0")
        monkeypatch.setenv("FX_REDUCED_MOTION", "true")
        # The first var set wins, and an explicit "0" is an opt-out, not a
        # request to fall through to the second name.
        assert not theme.motion_reduced()
        monkeypatch.delenv("VX_REDUCED_MOTION")
        assert theme.motion_reduced()

    def test_activity_note_holds_the_spinner_still(self, monkeypatch):
        _clean_env(monkeypatch)
        monkeypatch.setenv("VX_REDUCED_MOTION", "1")
        from ctx.code.tui import footer

        still = footer.activity_note("working", 1000.0, 1000.0)
        assert still.startswith(footer.SPINNER[0])
        # The clock no longer turns the frame: every call shows frame 0.
        assert footer.activity_note("working", 1000.0, 1005.0).startswith(footer.SPINNER[0])


class TestResize:
    def test_fit_size_clamps_to_one_cell(self):
        assert _fit_size((0, 0)) == (1, 1)
        assert _fit_size((-3, 40)) == (1, 40)
        assert _fit_size((24, 80)) == (24, 80)

    def test_same_size_does_not_reset_the_painter(self):
        class Stub:
            _fd = -1

            def __init__(self):
                self.cols, self.rows = 100, 26

            def size(self):
                return self.rows, self.cols

            def write(self, data):
                pass

            def enter(self):
                pass

            def exit(self):
                pass

        term = Stub()
        app = VxApp(cwd="/tmp", terminal=cast(Terminal, term))
        app._ready = asyncio.Event()
        app._ready.set()
        resets = 0
        real_reset = app.painter.reset

        def counting():
            nonlocal resets
            resets += 1
            real_reset()

        app.painter.reset = counting
        app._draw(force=True)
        first = resets
        app._draw(force=True)  # same size: painter state is still valid
        assert resets == first
        term.cols, term.rows = 90, 20
        app._on_resize()
        assert resets == first + 1  # a real resize repaints from scratch
        assert app._last_size == (20, 90)


class TestAmbiguousWidthTerminals:
    """A frame drawn for a terminal that renders ambiguous glyphs double-width.

    Every rule, separator and box glyph is East-Asian-Ambiguous, so the frame has
    to be measured with the same table the terminal uses. Before this, an 80-cell
    rule became a 160-cell line and the whole pane wrapped on two rows.
    """

    @staticmethod
    def _app():
        class Stub:
            _fd = -1

            def size(self):
                return 34, 80

            def write(self, data):
                pass

            def enter(self):
                pass

            def exit(self):
                pass

        app = VxApp(cwd="/tmp", terminal=cast(Terminal, Stub()))
        app._ready = asyncio.Event()
        app._ready.set()
        return app

    def _frame(self, monkeypatch, policy: str, cols: int = 80):
        monkeypatch.setenv("VX_AMBIGUOUS_WIDTH", policy)
        for name in ("LC_ALL", "LC_CTYPE", "LANG"):
            monkeypatch.delenv(name, raising=False)
        ansi.char_width.cache_clear()
        try:
            app = self._app()
            rows, _ = app._footer(cols=cols, height=34)
            return rows
        finally:
            ansi.char_width.cache_clear()

    def test_the_rule_fills_the_pane_in_both_policies(self, monkeypatch):
        for policy in ("narrow", "wide"):
            rows = self._frame(monkeypatch, policy)
            rule = next(r for r in rows if "─" in ansi.strip_ansi(r))
            assert ansi.width(rule) == 80, (policy, ansi.width(rule))
            # Under "wide" the same rule is half as many glyphs.
            assert len(ansi.strip_ansi(rule)) == (80 if policy == "narrow" else 40)

    def test_no_row_can_wrap_the_terminal(self, monkeypatch):
        for policy in ("narrow", "wide"):
            for row in self._frame(monkeypatch, policy):
                assert ansi.width(row) <= 80, (policy, ansi.strip_ansi(row))

    def test_narrow_output_is_unchanged(self, monkeypatch):
        # The default policy must keep the bytes every existing terminal gets.
        monkeypatch.setenv("NO_COLOR", "1")
        rows = self._frame(monkeypatch, "narrow")
        assert any(ansi.strip_ansi(r) == "─" * 80 for r in rows)


class TestWidthProbe:
    """The startup measurement: ask the terminal, do not guess its width.

    Runs against a real pty, because that is the only place ``isatty`` is true
    and the answers come back on a descriptor, the way they do in a session.
    """

    @staticmethod
    def _probe(answers, timeout=0.3):
        import io
        import os
        import threading
        import tty

        from ctx.code.tui.terminal import Terminal

        master, slave = os.openpty()
        # Raw mode is what the app runs in: canonical mode would hold the reply
        # until a newline, and echo would send our own glyph back at us.
        tty.setraw(slave)
        term = Terminal(stdin=os.fdopen(slave, "rb", buffering=0), stdout=io.StringIO())
        term._running = True
        pending = list(answers)
        errors: list[Exception] = []

        def serve():
            # A terminal answers as soon as it is asked; here the "terminal" is
            # this thread, so it answers the two reports in order.
            try:
                for reply in pending:
                    time.sleep(0.01)
                    os.write(master, reply)
            except (OSError, ValueError) as exc:  # pragma: no cover - teardown race
                errors.append(exc)

        thread = threading.Thread(target=serve, daemon=True)
        thread.start()
        try:
            result = term.probe_ambiguous_width(timeout=timeout)
            out = cast("io.StringIO", term.stdout).getvalue()
            return result, out
        finally:
            thread.join(timeout=1)
            os.close(master)
            with __import__("contextlib").suppress(Exception):
                term.stdin.close()

    def test_a_double_width_terminal_measures_two(self):
        (width, leftover), written = self._probe([b"\x1b[1;1R", b"\x1b[1;3R"])
        assert width == 2
        assert leftover == b""
        # One glyph printed and taken back off the screen, and the cursor
        # position asked for twice: before the glyph and after it.
        assert written.count("\u2502") == 1
        assert written.count("\x1b[6n") == 2
        assert written.startswith("\r\x1b[6n")

    def test_a_narrow_terminal_measures_one(self):
        (width, _leftover, _written) = (
            self._probe([b"\x1b[1;1R", b"\x1b[1;2R"])[0][0],
            None,
            None,
        )
        assert width == 1

    def test_keys_pressed_during_the_probe_are_returned(self):
        (width, leftover), _written = self._probe([b"x\x1b[1;1R", b"\x1b[1;3Rz"])
        assert width == 2
        assert leftover == b"xz"  # not swallowed: they belong to the key decoder

    def test_a_silent_terminal_answers_none(self):
        (width, leftover), _written = self._probe([], timeout=0.1)
        assert width is None and leftover == b""


class TestMeasuredPolicyWiring:
    def test_a_measurement_pins_the_policy_and_can_be_released(self, monkeypatch):
        monkeypatch.delenv("VX_AMBIGUOUS_WIDTH", raising=False)
        try:
            ansi.set_ambiguous_wide(None)
            assert not ansi.ambiguous_is_pinned()
            assert ansi.width("─") == 1
            ansi.set_ambiguous_wide(True)
            assert ansi.ambiguous_is_pinned()
            assert ansi.width("─") == 2
            ansi.set_ambiguous_wide(False)
            assert ansi.width("─") == 1
        finally:
            ansi.set_ambiguous_wide(None)
            ansi.char_width.cache_clear()

    def test_the_env_override_needs_no_probe(self, monkeypatch):
        monkeypatch.setenv("VX_AMBIGUOUS_WIDTH", "wide")
        try:
            ansi.set_ambiguous_wide(None)
            assert ansi.ambiguous_is_pinned()
        finally:
            ansi.char_width.cache_clear()

    def test_early_keys_survive_the_probe(self, monkeypatch):
        class Stub:
            _fd = -1
            early_input = b"hi"
            size = staticmethod(lambda: (24, 80))

            def write(self, data):
                pass

            def enter(self):
                pass

            def exit(self):
                pass

            def probe_ambiguous_width(self, timeout=0.25):  # pragma: no cover - must not run
                msg = "probe must not run when the policy is pinned"
                raise AssertionError(msg)

        monkeypatch.setenv("VX_AMBIGUOUS_WIDTH", "narrow")
        try:
            app = VxApp(cwd="/tmp", terminal=cast(Terminal, Stub()))
            app._ready = asyncio.Event()
            app._ready.set()
            assert app._probe_terminal() == ["h", "i"]
            assert app.term.early_input == b""
        finally:
            ansi.char_width.cache_clear()


class TestWidthPolicyResolution:
    """One decision function, so the CLI and the app cannot drift apart."""

    class Stub:
        def __init__(self, answer):
            self.answer = answer
            self.calls = 0

        def probe_ambiguous_width(self, timeout=0.15):
            self.calls += 1
            if self.answer is None:
                return None, b""
            return self.answer, b"q"

    @pytest.fixture(autouse=True)
    def clean(self, tmp_path, monkeypatch):
        from ctx.code import prefs

        monkeypatch.setattr(prefs, "prefs_path", lambda: tmp_path / "vx-prefs.json")
        monkeypatch.delenv("VX_AMBIGUOUS_WIDTH", raising=False)
        for name in ("LC_ALL", "LC_CTYPE", "LANG"):
            monkeypatch.delenv(name, raising=False)
        ansi.set_ambiguous_wide(None)
        ansi.char_width.cache_clear()
        yield
        ansi.set_ambiguous_wide(None)
        ansi.char_width.cache_clear()

    def test_a_fresh_terminal_is_measured_and_remembered(self):
        from ctx.code import prefs
        from ctx.code.tui import width_policy

        stub = self.Stub(2)
        assert width_policy.resolve(stub) == b"q"  # the key, not the trash
        assert stub.calls == 1
        assert ansi.width("─") == 2
        assert prefs.ambiguous_width(prefs.terminal_identity()) == 2

    def test_the_second_start_does_not_ask_again(self):
        from ctx.code import prefs
        from ctx.code.tui import width_policy

        width_policy.resolve(self.Stub(2))
        ansi.set_ambiguous_wide(None)
        ansi.char_width.cache_clear()

        stub = self.Stub(1)  # would disagree, and must never be consulted
        assert width_policy.resolve(stub) == b""
        assert stub.calls == 0
        assert ansi.width("─") == 2
        assert prefs.ambiguous_width(prefs.terminal_identity()) == 2

    def test_a_silent_terminal_is_remembered_so_it_is_not_waited_for_again(self):
        from ctx.code import prefs
        from ctx.code.tui import width_policy

        assert width_policy.resolve(self.Stub(None)) == b""
        assert prefs.ambiguous_width(prefs.terminal_identity()) == 0
        ansi.set_ambiguous_wide(None)
        ansi.char_width.cache_clear()

        stub = self.Stub(1)
        width_policy.resolve(stub)
        assert stub.calls == 0
        assert ansi.width("─") == 1  # the locale heuristic still stands

    def test_an_explicit_override_skips_the_cache_and_the_probe(self, monkeypatch):
        from ctx.code import prefs
        from ctx.code.tui import width_policy

        monkeypatch.setenv("VX_AMBIGUOUS_WIDTH", "wide")
        stub = self.Stub(1)
        assert width_policy.resolve(stub) == b""
        assert stub.calls == 0
        assert ansi.width("─") == 2
        assert prefs.ambiguous_width(prefs.terminal_identity()) is None
