# Terminal, keys, clipboard

Source: `terminal.py`, `keys.py`, `clipboard.py` in
`packages/term/src/ctx/term/`. This layer owns the tty. Painting frames is
[painting.md](painting.md)'s job.

```python
from ctx.term import terminal, keys, clipboard
```

| Module | Symbols |
|---|---|
| `ctx.term.terminal` | `TerminalError`, `Terminal` |
| `ctx.term.keys` | `KeyDecoder` |
| `ctx.term.clipboard` | `copy_to_clipboard`, `read_clipboard_image` |

## `terminal.Terminal`

```python
term = terminal.Terminal()                  # stdin/stdout default to sys streams
with term:
    rows, cols = term.size()
    data = term.read_available()            # b"" when nothing's pending (or EOF)
    term.write(frame_string)
```

### `class Terminal(stdin=None, stdout=None)` (`terminal.py:324`)

Context manager: `__enter__` calls `enter()`, `__exit__` calls `exit()`.

| Parameter | Default | Description |
|---|---|---|
| `stdin` | `None` → `sys.stdin` | Injected in tests. |
| `stdout` | `None` → `sys.stdout` | |

| Attribute | Description |
|---|---|
| `early_input: bytes` | Starts `b""`. The toolkit never writes it. Hosts stash bytes read during a startup probe here; the Ctx CLI appends probe leftovers and its app consumes and clears them before the first decode. |
| `eof: bool` (property) | Latched once stdin hits EOF or a pty hangup (`EIO`). Check it instead of guessing from empty reads. |

#### `enter() -> None` (`terminal.py:366`)

POSIX path: save `termios` attrs, `tty.setraw(fd)`, write the alternate
screen sequence (1049, hide cursor, bracketed paste 2004, mouse 1000+1006,
autowrap off, clear+home).

The fd is **not** made non-blocking. Stdin and stdout usually share one
terminal file description, so `O_NONBLOCK` would also apply to stdout and
`flush()` would start failing mid-frame. `select()` is what stops reads
blocking.

Windows path (`terminal.py:393`): save both console modes, set VT input +
raw input on stdin and VT processing with wrap off on stdout (Win32 via
`ctypes`), reconfigure both streams to UTF-8, then the same escape
sequence as POSIX.

Both paths hook cleanup once: `atexit` plus `SIGTERM`/`SIGHUP`/`SIGBREAK`
where the platform has them. Cleanup restores the terminal, then calls the
previous handler or re-raises with the default handler.

Raises `TerminalError` if there's no POSIX support, stdin isn't a TTY, or
(Windows) there's no usable console. The non-TTY messages say to use
`-p/--prompt`. That's written for the Ctx CLI — catch the exception type
and print something of your own.

#### `exit() -> None`

Teardown sequence (mouse/paste off, cursor shown, autowrap on, leave
alternate screen), restore saved attrs. No-op if not running.

#### `write(data: str) -> None`

Write + flush. `BrokenPipeError`/`OSError` are swallowed; a dead terminal
shouldn't crash the host on the way out.

#### `read_available(max_bytes: int = 65536) -> bytes`

Non-blocking read. `b""` means both "nothing pending" and EOF — use `eof`
to tell them apart. Once EOF latches, this returns `b""` immediately
instead of polling a dead fd. On Windows an empty read never latches EOF:
a VT console read with no complete sequence yet just returns `b""`, and
closing the window kills the process anyway.

#### `size() -> tuple[int, int]`

`(rows, cols)`. Tries the `TIOCGWINSZ` ioctl (POSIX) or the console buffer
(Windows), then `shutil.get_terminal_size()`, then `LINES`/`COLUMNS`, then
24×80. A zero from any source falls through to the next.

#### `probe_ambiguous_width(*, timeout: float = 0.15) -> tuple[int | None, bytes]` (`terminal.py:505`)

How wide this terminal draws `│` — every rule/box glyph in the toolkit is
East-Asian Ambiguous, 1 cell normally and 2 on terminals set to draw them
double. No env var says which, so the probe asks: cursor-position report,
write `│`, report again, diff the columns.

Returns `(width, leftover)`. `width` is `1`, `2`, or `None` (terminal
didn't answer — common — or this isn't a running TTY). `leftover` is any
user bytes read meanwhile; feed them to your decoder. The glyph gets
erased after (`"\r  \r"`). Hosts pass a measured `2` to
`ansi.set_ambiguous_wide(True)`; policy order is in
[text-and-layout.md](text-and-layout.md#ambiguous-width-policy).

## `keys.KeyDecoder` (`keys.py:119`)

Feed bytes, get events out. Two methods, no other public surface.

```python
d = keys.KeyDecoder()
d.feed(b"hi\x1b[A")                  # ['h', 'i', 'up']
d.feed(b"\x03")                      # ['ctrl+c']
d.feed(b"\x1b[200~a\nb\x1b[201~")    # ['paste:a\nb']
d.feed(b"\x1b")                      # []  held — could be a split sequence
d.flush()                            # ['esc'] once 100 ms passes
```

- `feed(data: bytes) -> list[str]` — append bytes, return completed events.
- `flush() -> list[str]` — emit anything still held after the 100 ms grace
  period (lone `ESC`, split UTF-8 prefix). Call it from your event loop
  timer or a bare Escape keypress never surfaces.

What gets held: a lone `ESC` and an incomplete UTF-8 character, for up to
100 ms. An incomplete CSI/SS3 sequence is different — it waits for its
final byte and `flush()` won't expire it.

### Events

| Input | Event |
|---|---|
| Printable char | the char itself, one code point per event (`"é"` is one event; a ZWJ emoji is several) |
| `\r`, `\n` | `"enter"` |
| `\t` | `"tab"` (Ctrl+I is the same byte) |
| `0x7F`, `0x08` | `"backspace"` (Ctrl+H is `0x08`) |
| `0x03` / `0x04` / `0x1A` | `"ctrl+c"` / `"ctrl+d"` / `"ctrl+z"` |
| Other byte `< 0x20` | `"ctrl+" + chr(byte + 96)` — `0x01` → `"ctrl+a"`, `0x00` → ``"ctrl+`" `` |
| Arrows, Home, End (CSI or SS3) | `"up"` `"down"` `"left"` `"right"` `"home"` `"end"` |
| `1~`…`6~` | `"home"` `"insert"` `"delete"` `"end"` `"pageup"` `"pagedown"` |
| `ESC[Z` | `"shift+tab"` |
| Modified CSI/SS3, e.g. `ESC[1;5D` | `"ctrl+left"`. Modifier param: 2 shift, 3 alt, 4 shift+alt, 5 ctrl, 6 shift+ctrl, 7 alt+ctrl, 8 shift+alt+ctrl; `1` means none. |
| `ESC` + key | `"alt+" + sub-event`, recursively. `ESC` + CSI key → `"alt+up"`. |
| Bracketed paste | `"paste:<text>"` |
| SGR mouse `ESC[<b;x;yM/m` | `"mouse:<action>:<x>:<y>"`. Wheel = buttons 64/65 → `wheelup`/`wheeldown`; release reports → `release`; motion bit → `move`; else `left`/`middle`/`right`/`click`. |
| Unknown CSI/SS3 | `"csi:<seq>"` / `"ss3:<seq>"`, raw params preserved |

Modified forms only apply to known base keys, and never stack onto a key
that already has a modifier (`shift+tab` stays `shift+tab`). `feed()` never
returns the internal `""` paste-start marker.

## Clipboard (`clipboard.py`)

### `copy_to_clipboard(text: str) -> None`

Emits OSC 52 to stdout first — that alone works over SSH/tmux when the
outer terminal allows it — then tries a native tool, 5 s timeout each,
failures swallowed. Returns `None` always; there's no success signal.

| Platform | Tools, in order |
|---|---|
| macOS | `pbcopy` |
| Windows | `clip` |
| Termux | `termux-clipboard-set` |
| Wayland | `wl-copy`, `xclip`, `xsel` |
| X11 | `xclip`, `xsel` |

### `read_clipboard_image() -> tuple[bytes, str] | None`

`(bytes, mime)` from the clipboard image, or `None`. macOS dumps PNG via
`osascript` to a temp file (deleted after). Windows reads PNG via
PowerShell `Get-Clipboard` (base64, 10 s). Wayland: `wl-paste --type
image/png`. X11: ask `xclip` for `TARGETS`, take the first `image/*` that
captures. MIME is sniffed from magic bytes — PNG, JPEG, GIF, WebP, BMP.
