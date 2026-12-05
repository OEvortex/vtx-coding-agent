"""Terminal: mouse reporting is always on, alt-screen lifecycle constants."""

import os
import pty

import pytest
from ctx.term import terminal
from ctx.term.terminal import Terminal, TerminalError


class TestMouseReporting:
    def test_alternate_screen_enables_mouse(self):
        # enter() writes _ALTERNATE_SCREEN_ON; the wheel must be live from the
        # first frame, with no pref to toggle it.
        assert terminal._MOUSE_ON in terminal._ALTERNATE_SCREEN_ON

    def test_exit_disables_mouse(self):
        assert terminal._MOUSE_OFF in terminal._ALTERNATE_SCREEN_OFF

    def test_sgr_mouse_coordinates(self):
        assert "?1006h" in terminal._MOUSE_ON  # SGR 1006 for x;y coords

    def test_autowrap_is_off_while_the_frame_owns_the_screen(self):
        # Every painted row is padded to the terminal width, and a GPU-rendered
        # terminal that resolves the pending-wrap state by scrolling turns a
        # repaint into a scroll. Off on enter, back on before leaving.
        assert terminal._NO_WRAP_OFF in terminal._ALTERNATE_SCREEN_ON
        assert terminal._NO_WRAP_ON in terminal._ALTERNATE_SCREEN_OFF
        assert terminal._ALTERNATE_SCREEN_OFF.index(
            terminal._NO_WRAP_ON
        ) < terminal._ALTERNATE_SCREEN_OFF.index("?1049l")

    def test_signal_cleanup_restores_terminal(self):
        called = False

        class DummyTerminal(terminal.Terminal):
            def __init__(self):
                pass

            def exit(self):
                nonlocal called
                called = True

        dummy = DummyTerminal()
        terminal._ACTIVE_TERMINALS.add(dummy)
        try:
            terminal._cleanup_terminals()
            assert called is True
        finally:
            terminal._ACTIVE_TERMINALS.discard(dummy)


def test_enter_keeps_the_tty_blocking():
    """stdin and stdout share one fd; O_NONBLOCK would drop whole frames."""
    master, slave = pty.openpty()

    class Stdin:
        def fileno(self):
            return slave

    class Stdout:
        def write(self, data):
            return len(data)

        def flush(self):
            pass

    try:
        term = terminal.Terminal(stdin=Stdin(), stdout=Stdout())
        term.enter()
        try:
            assert os.get_blocking(slave) is True
        finally:
            term.exit()
    finally:
        os.close(master)
        os.close(slave)


def _pipe_stdin():
    """A stdin-like object backed by a pipe (never a tty)."""
    read_fd, write_fd = os.pipe()

    class Stdin:
        def fileno(self):
            return read_fd

    return Stdin(), read_fd, write_fd


def test_enter_rejects_non_tty_stdin():
    stdin, read_fd, write_fd = _pipe_stdin()
    try:
        term = Terminal(stdin=stdin)
        with pytest.raises(TerminalError, match="not a terminal"):
            term.enter()
        assert term._running is False
    finally:
        os.close(read_fd)
        os.close(write_fd)


def test_read_available_latches_eof_instead_of_polling_forever():
    stdin, read_fd, write_fd = _pipe_stdin()
    try:
        term = Terminal(stdin=stdin, stdout=None)
        # Nothing pending: empty, not EOF.
        assert term.read_available() == b""
        assert term.eof is False
        # Writer closes: the read end reports EOF exactly once, then latches.
        os.close(write_fd)
        write_fd = -1
        assert term.read_available() == b""
        assert term.eof is True
        # Subsequent calls short-circuit without touching the fd.
        assert term.read_available() == b""
        assert term.eof is True
    finally:
        os.close(read_fd)
        if write_fd != -1:
            os.close(write_fd)


class TestWindowsConsole:
    """Windows raw mode, exercised through fakes (no console needed)."""

    def test_raw_input_mode_clears_cooked_bits_and_sets_vt(self):
        cooked = 0x0001 | 0x0002 | 0x0004 | 0x0010 | 0x0040  # processed/line/echo/mouse/quick
        mode = terminal._windows_raw_input_mode(cooked)
        assert mode & 0x0001 == 0  # ENABLE_PROCESSED_INPUT off (Ctrl+C arrives as input)
        assert mode & 0x0002 == 0  # ENABLE_LINE_INPUT off
        assert mode & 0x0004 == 0  # ENABLE_ECHO_INPUT off
        assert mode & 0x0040 == 0  # ENABLE_QUICK_EDIT_MODE off
        assert mode & 0x0200  # ENABLE_VIRTUAL_TERMINAL_INPUT on
        assert mode & 0x0008  # ENABLE_WINDOW_INPUT on
        assert mode & 0x0010  # unrelated bits (mouse) preserved

    def test_raw_output_mode_enables_vt_and_disables_wrap(self):
        mode = terminal._windows_raw_output_mode(0x0002)
        assert mode & 0x0004  # ENABLE_VIRTUAL_TERMINAL_PROCESSING
        assert mode & 0x0002 == 0  # ENABLE_WRAP_AT_EOL_OUTPUT off

    def test_backend_sets_raw_then_restores(self):
        class FakeApi:
            def __init__(self):
                self.modes = {-10: 0x0007, -11: 0x0003}
                self.sets = []

            def get_std_handle(self, which):
                return which

            def get_console_mode(self, handle):
                return self.modes[handle]

            def set_console_mode(self, handle, mode):
                self.sets.append((handle, mode))
                self.modes[handle] = mode
                return True

            def wait_readable(self, handle, timeout_ms):
                return True

            def read(self, handle, max_bytes):
                return b"a"

            def console_size(self, handle):
                return (24, 80)

        api = FakeApi()
        console = terminal._WindowsConsole(api=api)
        saved = console.enter()
        assert api.sets[0] == (-10, terminal._windows_raw_input_mode(0x0007))
        assert api.sets[1] == (-11, terminal._windows_raw_output_mode(0x0003))
        console.exit(saved)
        assert api.modes == {-10: 0x0007, -11: 0x0003}

    def test_terminal_drives_the_windows_backend(self, monkeypatch):
        writes = []

        class FakeConsole:
            def __init__(self):
                self.saved = ("handle", 1)
                self.chunks = [b"\x1b[A", b"x"]
                self.exited_with = None

            def enter(self):
                return self.saved

            def exit(self, saved):
                self.exited_with = saved

            def readable(self, timeout):
                return bool(self.chunks)

            def read(self, max_bytes):
                return self.chunks.pop(0) if self.chunks else b""

            def size(self):
                return (40, 120)

        class Stdin:
            def fileno(self):
                return 0

            def isatty(self):
                return True

        class Stdout:
            def write(self, data):
                writes.append(data)
                return len(data)

            def flush(self):
                pass

        monkeypatch.setattr(terminal, "_platform_is_windows", lambda: True)
        fake = FakeConsole()
        term = Terminal(stdin=Stdin(), stdout=Stdout())
        term._console_backend = fake
        term.enter()
        try:
            assert term._win_saved == fake.saved
            assert terminal._ALTERNATE_SCREEN_ON in "".join(writes)
            assert term.read_available() == b"\x1b[A"
            assert term.read_available() == b"x"
            assert term.read_available() == b""
            assert term.eof is False  # an empty console read is not EOF
            assert term.size() == (40, 120)
        finally:
            term.exit()
        assert fake.exited_with == fake.saved

    def test_windows_enter_rejects_non_tty_stdin(self, monkeypatch):
        class Stdin:
            def fileno(self):
                return 0

            def isatty(self):
                return False

        monkeypatch.setattr(terminal, "_platform_is_windows", lambda: True)
        term = Terminal(stdin=Stdin(), stdout=None)
        with pytest.raises(TerminalError, match="not a terminal"):
            term.enter()
        assert term._running is False


def test_eof_on_pty_hangup_via_eio():
    """Closing the pty master makes the slave read fail with EIO on Linux."""
    master, slave = pty.openpty()

    class Stdin:
        def fileno(self):
            return slave

    try:
        term = Terminal(stdin=Stdin(), stdout=None)
        os.close(master)
        # Drain whatever the hangup delivered, then the next read reports EIO.
        for _ in range(3):
            term.read_available()
        assert term.eof is True
    finally:
        os.close(slave)
