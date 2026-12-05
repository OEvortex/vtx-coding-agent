"""Raw terminal access: bracketed keys, window size, alternate screen.

Stdlib only. POSIX uses termios/tty/select/ioctl; Windows uses the Win32
console API through ``ctypes`` (``kernel32``): VT input so the console
delivers the same escape sequences a POSIX terminal does, VT output so SGR
and the alternate screen work, and raw input mode (no echo, no line editing,
no Ctrl+C processing) equivalent to ``tty.setraw``. That needs a modern
console — Windows Terminal, or conhost on Windows 10+ with VT support —
because the input-translation layer is what VT input provides. No third-party
imports on either platform.
"""

from __future__ import annotations

import atexit
import contextlib
import errno
import os
import re
import select
import shutil
import signal
import sys
import time
from typing import Any, Protocol

try:
    import termios
    import tty
except ImportError:  # non-POSIX (e.g. Windows): the TUI cannot run
    termios = None  # type: ignore[assignment]
    tty = None  # type: ignore[assignment]

#: Button events (clicks and the wheel) plus SGR coordinates. Always on:
#: reporting the pointer is what lets the wheel scroll the transcript, and
#: shift+drag remains the terminal's own drag-select escape hatch.
_MOUSE_ON = "\x1b[?1000h\x1b[?1006h"
_MOUSE_OFF = "\x1b[?1006l\x1b[?1000l"

#: Autowrap off for the session: every frame writes rows padded to the full
#: width, and on a terminal with wrapping still on, the last cell of such a row
#: leaves the cursor in the pending-wrap state. A GPU-rendered terminal that
#: resolves that state by scrolling turns a repaint into a scroll.
_NO_WRAP_OFF = "\x1b[?7l"
_NO_WRAP_ON = "\x1b[?7h"

_ALTERNATE_SCREEN_ON = "\x1b[?1049h\x1b[?25l\x1b[?2004h" + _MOUSE_ON + _NO_WRAP_OFF
_ALTERNATE_SCREEN_OFF = _MOUSE_OFF + "\x1b[?2004l" + "\x1b[?25h" + _NO_WRAP_ON + "\x1b[?1049l"

#: Device Status Report: the terminal answers with its cursor position.
_CPR_QUERY = "\x1b[6n"
#: ``ESC [ row ; col R`` (DECXCPR may repeat the ``?`` prefix).
_CPR_RE = re.compile(rb"\x1b\[\??(\d+);(\d+)R")
#: The glyph the probe measures. Ambiguous-width is exactly what makes it 1 or 2.
_PROBE_GLYPH = "\u2502"

_ACTIVE_TERMINALS: set[Terminal] = set()
_SIGNALS_HOOKED = False
_OLD_SIGNAL_HANDLERS: dict[int, Any] = {}

# -- Windows console (Win32) ---------------------------------------------------
#
# Console mode bitflags (wincon.h). Input modes clear the cooked-mode bits
# tty.setraw clears; output gains VT processing so the ANSI this toolkit emits
# is interpreted instead of printed, and loses wrap-at-EOL to match the
# autowrap-off the POSIX path enables with DEC 7.

_WIN_ENABLE_PROCESSED_INPUT = 0x0001
_WIN_ENABLE_LINE_INPUT = 0x0002
_WIN_ENABLE_ECHO_INPUT = 0x0004
_WIN_ENABLE_WINDOW_INPUT = 0x0008
_WIN_ENABLE_QUICK_EDIT_MODE = 0x0040
_WIN_ENABLE_VIRTUAL_TERMINAL_INPUT = 0x0200

_WIN_ENABLE_WRAP_AT_EOL_OUTPUT = 0x0002
_WIN_ENABLE_VIRTUAL_TERMINAL_PROCESSING = 0x0004

_WIN_STD_INPUT_HANDLE = -10
_WIN_STD_OUTPUT_HANDLE = -11


def _platform_is_windows() -> bool:
    return os.name == "nt"


def _windows_raw_input_mode(mode: int) -> int:
    """Console input mode equivalent to ``tty.setraw`` for stdin."""
    cooked = (
        _WIN_ENABLE_PROCESSED_INPUT
        | _WIN_ENABLE_LINE_INPUT
        | _WIN_ENABLE_ECHO_INPUT
        | _WIN_ENABLE_QUICK_EDIT_MODE
    )
    return (mode & ~cooked) | _WIN_ENABLE_VIRTUAL_TERMINAL_INPUT | _WIN_ENABLE_WINDOW_INPUT


def _windows_raw_output_mode(mode: int) -> int:
    """Console output mode: interpret VT escapes, no wrap-at-EOL."""
    return (mode | _WIN_ENABLE_VIRTUAL_TERMINAL_PROCESSING) & ~_WIN_ENABLE_WRAP_AT_EOL_OUTPUT


class _WindowsConsoleApi(Protocol):
    """The slice of ``kernel32`` the Windows backend needs (injectable)."""

    def get_std_handle(self, which: int) -> int: ...
    def get_console_mode(self, handle: int) -> int | None: ...
    def set_console_mode(self, handle: int, mode: int) -> bool: ...
    def wait_readable(self, handle: int, timeout_ms: int) -> bool: ...
    def read(self, handle: int, max_bytes: int) -> bytes: ...
    def console_size(self, handle: int) -> tuple[int, int] | None: ...


class _Kernel32ConsoleApi:
    """``_WindowsConsoleApi`` over ``ctypes``/``kernel32``. Windows only."""

    def __init__(self) -> None:
        import ctypes

        self._ctypes = ctypes
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)  # ty: ignore[missing-attribute]
        kernel32.GetStdHandle.argtypes = [ctypes.c_int]
        kernel32.GetStdHandle.restype = ctypes.c_void_p
        kernel32.GetConsoleMode.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint)]
        kernel32.GetConsoleMode.restype = ctypes.c_int
        kernel32.SetConsoleMode.argtypes = [ctypes.c_void_p, ctypes.c_uint]
        kernel32.SetConsoleMode.restype = ctypes.c_int
        kernel32.ReadFile.argtypes = [
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_uint,
            ctypes.POINTER(ctypes.c_uint),
            ctypes.c_void_p,
        ]
        kernel32.ReadFile.restype = ctypes.c_int
        kernel32.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint]
        kernel32.WaitForSingleObject.restype = ctypes.c_uint

        class _SmallRect(ctypes.Structure):
            _fields_ = [
                ("Left", ctypes.c_short),
                ("Top", ctypes.c_short),
                ("Right", ctypes.c_short),
                ("Bottom", ctypes.c_short),
            ]

        class _Coord(ctypes.Structure):
            _fields_ = [("X", ctypes.c_short), ("Y", ctypes.c_short)]

        class _ScreenBufferInfo(ctypes.Structure):
            _fields_ = [
                ("dwSize", _Coord),
                ("dwCursorPosition", _Coord),
                ("wAttributes", ctypes.c_uint16),
                ("srWindow", _SmallRect),
                ("dwMaximumWindowSize", _Coord),
            ]

        self._SmallRect = _SmallRect
        self._ScreenBufferInfo = _ScreenBufferInfo
        kernel32.GetConsoleScreenBufferInfo.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(_ScreenBufferInfo),
        ]
        kernel32.GetConsoleScreenBufferInfo.restype = ctypes.c_int
        self._kernel32 = kernel32

    def get_std_handle(self, which: int) -> int:
        return int(self._kernel32.GetStdHandle(which) or 0)

    def get_console_mode(self, handle: int) -> int | None:
        mode = self._ctypes.c_uint(0)
        if not self._kernel32.GetConsoleMode(handle, self._ctypes.byref(mode)):
            return None
        return int(mode.value)

    def set_console_mode(self, handle: int, mode: int) -> bool:
        return bool(self._kernel32.SetConsoleMode(handle, self._ctypes.c_uint(mode)))

    def wait_readable(self, handle: int, timeout_ms: int) -> bool:
        # WAIT_OBJECT_0 (0): input is pending. A console handle signals when
        # an input record is available, which is how the POSIX select() path
        # learns a read will not block.
        return self._kernel32.WaitForSingleObject(handle, max(0, int(timeout_ms))) == 0

    def read(self, handle: int, max_bytes: int) -> bytes:
        buffer = self._ctypes.create_string_buffer(max(1, int(max_bytes)))
        read_count = self._ctypes.c_uint(0)
        ok = self._kernel32.ReadFile(
            handle, buffer, len(buffer), self._ctypes.byref(read_count), None
        )
        if not ok:
            return b""
        return buffer.raw[: read_count.value]

    def console_size(self, handle: int) -> tuple[int, int] | None:
        info = self._ScreenBufferInfo()
        if not self._kernel32.GetConsoleScreenBufferInfo(handle, self._ctypes.byref(info)):
            return None
        cols = int(info.srWindow.Right) - int(info.srWindow.Left) + 1
        rows = int(info.srWindow.Bottom) - int(info.srWindow.Top) + 1
        if rows <= 0 or cols <= 0:
            return None
        return rows, cols


class _WindowsConsole:
    """Raw-mode console for Windows: the ``termios``/``tty`` analogue.

    Duck-typed at the Terminal level (``enter``/``exit``/``readable``/
    ``read``/``size``) so tests can substitute a fake without a console.
    """

    def __init__(self, api: _WindowsConsoleApi | None = None) -> None:
        self._api = api

    def _backend(self) -> _WindowsConsoleApi:
        if self._api is None:
            self._api = _Kernel32ConsoleApi()
        return self._api

    def enter(self) -> tuple[Any, ...]:
        api = self._backend()
        handle_in = api.get_std_handle(_WIN_STD_INPUT_HANDLE)
        handle_out = api.get_std_handle(_WIN_STD_OUTPUT_HANDLE)
        saved_in = api.get_console_mode(handle_in)
        saved_out = api.get_console_mode(handle_out)
        if saved_in is None and saved_out is None:
            raise OSError("stdin/stdout is not a Windows console")
        if saved_in is not None:
            api.set_console_mode(handle_in, _windows_raw_input_mode(saved_in))
        if saved_out is not None:
            api.set_console_mode(handle_out, _windows_raw_output_mode(saved_out))
        return (handle_in, saved_in, handle_out, saved_out)

    def exit(self, saved: tuple[Any, ...] | None) -> None:
        if not saved:
            return
        api = self._backend()
        handle_in, mode_in, handle_out, mode_out = saved
        if mode_in is not None:
            api.set_console_mode(handle_in, mode_in)
        if mode_out is not None:
            api.set_console_mode(handle_out, mode_out)

    def readable(self, timeout: float) -> bool:
        api = self._backend()
        handle = api.get_std_handle(_WIN_STD_INPUT_HANDLE)
        return api.wait_readable(handle, int(max(0.0, timeout) * 1000))

    def read(self, max_bytes: int) -> bytes:
        api = self._backend()
        handle = api.get_std_handle(_WIN_STD_INPUT_HANDLE)
        return api.read(handle, max_bytes)

    def size(self) -> tuple[int, int] | None:
        api = self._backend()
        return api.console_size(api.get_std_handle(_WIN_STD_OUTPUT_HANDLE)) or api.console_size(
            api.get_std_handle(_WIN_STD_INPUT_HANDLE)
        )


def _cleanup_terminals() -> None:
    for term in list(_ACTIVE_TERMINALS):
        term.exit()


def _handle_signal(sig: int, frame: Any) -> None:
    _cleanup_terminals()
    old_handler = _OLD_SIGNAL_HANDLERS.get(sig)
    if callable(old_handler):
        old_handler(sig, frame)
    else:
        # Re-raise or default terminate with proper signal exit code
        signal.signal(sig, signal.SIG_DFL)
        os.kill(os.getpid(), sig)


def _is_tty(fd: int) -> bool:
    try:
        return os.isatty(fd)
    except OSError:
        return False


def _stdin_is_tty(stdin: Any, fd: int) -> bool:
    try:
        return bool(stdin.isatty())
    except (AttributeError, OSError, ValueError):
        pass
    try:
        return bool(os.isatty(fd))
    except (OSError, ValueError):
        return False


def _stdout_is_tty(out: Any) -> bool:
    """Whether the probe queries can reach a screen, not a redirected file."""
    try:
        return bool(os.isatty(out.fileno()))
    except (AttributeError, OSError, ValueError):
        return True  # unknown stream (a buffer in tests): let the timeout decide


def _hook_signals() -> None:
    global _SIGNALS_HOOKED
    if _SIGNALS_HOOKED:
        return
    _SIGNALS_HOOKED = True
    atexit.register(_cleanup_terminals)
    # SIGHUP/SIGBREAK do not exist on every platform (Windows has no SIGHUP);
    # hook whichever this platform offers.
    for name in ("SIGTERM", "SIGHUP", "SIGBREAK"):
        sig = getattr(signal, name, None)
        if sig is None:
            continue
        with contextlib.suppress(ValueError, OSError):
            _OLD_SIGNAL_HANDLERS[sig] = signal.signal(sig, _handle_signal)


class TerminalError(RuntimeError):
    """The TUI cannot take over this terminal; the caller prints it."""


class Terminal:
    """Owns the tty in raw mode while the app runs."""

    def __init__(self, stdin: Any = None, stdout: Any = None) -> None:
        self.stdin = stdin or sys.stdin
        self.stdout = stdout or sys.stdout
        try:
            self._fd = self.stdin.fileno()
        except (AttributeError, OSError, ValueError):
            self._fd = -1
        self._saved_attrs: Any = None
        self._win_saved: tuple[Any, ...] | None = None
        #: The Windows console backend; lazily the real one, injectable in tests.
        self._console_backend: Any = None
        self._running = False
        self._eof = False
        #: Keys that arrived during a startup probe, for the app's decoder.
        self.early_input: bytes = b""

    def _is_windows(self) -> bool:
        return _platform_is_windows()

    def _windows_console(self) -> Any:
        if self._console_backend is None:
            self._console_backend = _WindowsConsole()
        return self._console_backend

    @staticmethod
    def _reconfigure_utf8(stream: Any) -> None:
        """Paint UTF-8 on a Windows text stream (a cp1252 console drops glyphs)."""
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            with contextlib.suppress(ValueError, OSError, AttributeError):
                reconfigure(encoding="utf-8", errors="replace")

    @property
    def eof(self) -> bool:
        """Stdin hit EOF/hangup; the app should quit instead of polling."""
        return self._eof

    # -- lifecycle ---------------------------------------------------------

    def enter(self) -> None:
        if self._is_windows():
            self._enter_windows()
            return
        if termios is None or tty is None or not hasattr(termios, "tcgetattr"):
            raise TerminalError(
                f"{os.name} has no POSIX terminal support; "
                "use -p/--prompt for non-interactive runs"
            )
        if not _stdin_is_tty(self.stdin, self._fd):
            raise TerminalError(
                "stdin is not a terminal; use -p/--prompt for piped or redirected input"
            )
        _hook_signals()
        self._saved_attrs = termios.tcgetattr(self._fd)
        tty.setraw(self._fd)
        # Keep IUTF8-ish decoding simple: raw mode still delivers UTF-8 bytes.
        self._running = True
        _ACTIVE_TERMINALS.add(self)
        # Do NOT make the fd non-blocking: in an interactive shell stdin and
        # stdout share one terminal file description, so O_NONBLOCK would also
        # apply to stdout. A full output buffer then makes flush() raise and
        # the whole frame is silently dropped, leaving torn, half-painted
        # screens. select() below already guarantees a read cannot block.
        self.write(_ALTERNATE_SCREEN_ON)
        self.write("\x1b[2J\x1b[H")

    def _enter_windows(self) -> None:
        if not _stdin_is_tty(self.stdin, self._fd):
            raise TerminalError(
                "stdin is not a terminal; use -p/--prompt for piped or redirected input"
            )
        console = self._windows_console()
        try:
            _hook_signals()
            self._win_saved = console.enter()
        except TerminalError:
            raise
        except Exception as exc:
            raise TerminalError(
                f"Windows console unavailable ({exc}); "
                "use -p/--prompt for non-interactive runs, or a VT-capable "
                "terminal (Windows Terminal / conhost on Windows 10+)"
            ) from exc
        self._reconfigure_utf8(self.stdin)
        self._reconfigure_utf8(self.stdout)
        self._running = True
        _ACTIVE_TERMINALS.add(self)
        self.write(_ALTERNATE_SCREEN_ON)
        self.write("\x1b[2J\x1b[H")

    def exit(self) -> None:
        if not self._running:
            return
        self._running = False
        _ACTIVE_TERMINALS.discard(self)
        self.write(_ALTERNATE_SCREEN_OFF)
        if self._is_windows():
            if self._win_saved is not None:
                with contextlib.suppress(Exception):
                    self._windows_console().exit(self._win_saved)
                self._win_saved = None
            return
        if self._saved_attrs is not None and termios is not None:
            termios.tcsetattr(self._fd, termios.TCSADRAIN, self._saved_attrs)
            self._saved_attrs = None

    def __enter__(self) -> Terminal:
        self.enter()
        return self

    def __exit__(self, *exc: Any) -> None:
        self.exit()

    # -- io ----------------------------------------------------------------

    def write(self, data: str) -> None:
        try:
            self.stdout.write(data)
            self.stdout.flush()
        except (BrokenPipeError, OSError):
            pass

    def read_available(self, max_bytes: int = 65536) -> bytes:
        """Non-blocking read of whatever is pending on stdin.

        Returns ``b""`` both when nothing is pending and at EOF; once EOF (or a
        pty hangup, which surfaces as EIO) is seen, ``self.eof`` latches so the
        caller can stop polling a descriptor that will never produce data.
        """
        if self._eof:
            return b""
        if self._is_windows():
            # VT console input: WaitForSingleObject replaces select(), and a
            # read with nothing complete yet returns b"" rather than EOF —
            # a console byte stream has no EOF to latch (closing the window
            # kills the process itself), so never latch from an empty read.
            try:
                if not self._windows_console().readable(0):
                    return b""
                return self._windows_console().read(max_bytes)
            except OSError:
                return b""
        try:
            r, _, _ = select.select([self._fd], [], [], 0)
            if not r:
                return b""
            data = os.read(self._fd, max_bytes)
        except (BlockingIOError, InterruptedError):
            return b""
        except OSError as exc:
            if exc.errno == errno.EIO:
                # pty/tty hangup: the fd stays "readable" forever after this.
                self._eof = True
            return b""
        if not data:
            self._eof = True
        return data

    def _wait_readable(self, timeout: float) -> bool:
        """Platform polling wait: ``select`` on POSIX, console wait on Windows."""
        if self._is_windows():
            try:
                return bool(self._windows_console().readable(timeout))
            except OSError:
                return False
        try:
            ready, _, _ = select.select([self._fd], [], [], max(0.0, timeout))
        except (OSError, ValueError):
            return False
        return bool(ready)

    def _read_fd(self, max_bytes: int) -> bytes:
        if self._is_windows():
            return self._windows_console().read(max_bytes)
        return os.read(self._fd, max_bytes)

    # -- capability probe --------------------------------------------------

    def probe_ambiguous_width(self, *, timeout: float = 0.15) -> tuple[int | None, bytes]:
        """How many cells this terminal gives an East-Asian-Ambiguous glyph.

        Every rule, separator and box glyph vx draws is ambiguous-width, so a
        terminal set to draw them double tears the whole frame. No environment
        variable says whether this one does, so ask it: write one glyph and read
        the cursor column before and after it with a Device Status Report.

        Returns ``(width, leftover)``: ``width`` is 1, 2, or None when the
        terminal does not answer (many do not), and ``leftover`` holds any bytes
        that arrived meanwhile, which belong to the key decoder.
        """
        if not self._running or not _is_tty(self._fd) or not _stdout_is_tty(self.stdout):
            return None, b""
        deadline = time.monotonic() + timeout
        self.write("\r" + _CPR_QUERY)
        start, leftover = self._read_cpr(deadline)
        if start is None:
            return None, leftover
        self.write(_PROBE_GLYPH + _CPR_QUERY)
        end, more = self._read_cpr(deadline)
        leftover += more
        # Take the glyph back off the screen; the first frame paints over it.
        self.write("\r  \r")
        if end is None or end <= start:
            return None, leftover
        width = end - start
        return (width if width in (1, 2) else None), leftover

    def _read_cpr(self, deadline: float) -> tuple[int | None, bytes]:
        """Read until a cursor-position report lands, or the deadline passes."""
        buf = b""
        while True:
            match = _CPR_RE.search(buf)
            if match is not None:
                column = int(match.group(2))
                return column, buf[: match.start()] + buf[match.end() :]
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None, buf
            if not self._wait_readable(remaining):
                return None, buf
            try:
                chunk = self._read_fd(64)
            except (BlockingIOError, InterruptedError):
                continue
            except OSError:
                return None, buf
            if not chunk:
                if self._is_windows():
                    continue  # no complete VT sequence yet; keep waiting
                self._eof = True
                return None, buf
            buf += chunk

    # -- size ---------------------------------------------------------------

    def size(self) -> tuple[int, int]:
        """(rows, cols) of the terminal."""
        if self._is_windows():
            try:
                size = self._windows_console().size()
            except Exception:
                size = None
            if size and size[0] and size[1]:
                return int(size[0]), int(size[1])
            return self._fallback_size()
        try:
            import fcntl
            import struct
            import termios as _t

            data = fcntl.ioctl(self._fd, _t.TIOCGWINSZ, b"\x00" * 8)
            rows, cols = struct.unpack("HH", data[:4])
            if rows and cols:
                return rows, cols
        except (ImportError, OSError):
            pass
        return self._fallback_size()

    @staticmethod
    def _fallback_size() -> tuple[int, int]:
        try:
            shutil_size = shutil.get_terminal_size()
            if shutil_size.lines and shutil_size.columns:
                return int(shutil_size.lines), int(shutil_size.columns)
        except OSError:
            pass
        return int(os.environ.get("LINES", 24)), int(os.environ.get("COLUMNS", 80))
