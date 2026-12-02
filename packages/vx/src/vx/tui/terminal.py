"""Raw terminal access: bracketed keys, window size, alternate screen.

Stdlib only (termios/tty/select/ioctl). No third-party imports.
"""

from __future__ import annotations

import atexit
import contextlib
import errno
import os
import re
import select
import signal
import sys
import time
from typing import Any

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
    for sig in (signal.SIGTERM, signal.SIGHUP):
        with contextlib.suppress(ValueError, OSError):
            _OLD_SIGNAL_HANDLERS[sig] = signal.signal(sig, _handle_signal)


class TerminalError(RuntimeError):
    """The TUI cannot take over this terminal; the caller prints it."""


class Terminal:
    """Owns the tty in raw mode while the app runs."""

    def __init__(self, stdin: Any = None, stdout: Any = None) -> None:
        self.stdin = stdin or sys.stdin
        self.stdout = stdout or sys.stdout
        self._fd = self.stdin.fileno()
        self._saved_attrs: Any = None
        self._running = False
        self._eof = False
        #: Keys that arrived during a startup probe, for the app's decoder.
        self.early_input: bytes = b""

    @property
    def eof(self) -> bool:
        """Stdin hit EOF/hangup; the app should quit instead of polling."""
        return self._eof

    # -- lifecycle ---------------------------------------------------------

    def enter(self) -> None:
        if termios is None or tty is None or not hasattr(termios, "tcgetattr"):
            raise TerminalError(
                f"{os.name} has no POSIX terminal support; "
                "use -p/--prompt for non-interactive runs"
            )
        if not os.isatty(self._fd):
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

    def exit(self) -> None:
        if not self._running:
            return
        self._running = False
        _ACTIVE_TERMINALS.discard(self)
        self.write(_ALTERNATE_SCREEN_OFF)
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
            try:
                ready, _, _ = select.select([self._fd], [], [], remaining)
            except (OSError, ValueError):
                return None, buf
            if not ready:
                return None, buf
            try:
                chunk = os.read(self._fd, 64)
            except (BlockingIOError, InterruptedError):
                continue
            except OSError:
                return None, buf
            if not chunk:
                self._eof = True
                return None, buf
            buf += chunk

    # -- size ---------------------------------------------------------------

    def size(self) -> tuple[int, int]:
        """(rows, cols) of the terminal."""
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
        return int(os.environ.get("LINES", 24)), int(os.environ.get("COLUMNS", 80))
