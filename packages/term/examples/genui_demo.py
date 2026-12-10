#!/usr/bin/env python3
"""See a genui program stream, then drive every widget by mouse or keys.

A fake model reply (prose + a ```genui retirement calculator) is revealed
character by character, exactly as a token stream would arrive. The demo
splits it with ``genui.extract_segments``, paints prose as markdown and the
program as widgets (the same glue the ctx TUI's Assistant block uses), and
once streaming finishes everything is live, the way it would be on the web:

* **mouse** -- click a button/checkbox/pressable card to press it, click a
  slider track (or drag it) to set it, click a segmented/radio/select
  option to pick it, hover highlights, the wheel steps the widget under
  the pointer or scrolls the page, click a text field and type;
* **keys** -- Tab cycles focus, arrows adjust, Enter activates, PgUp/PgDn
  scroll, ``q`` quits.

The program exercises every interactive widget genui has: sliders,
segmented control, radio group, select, checkbox, text input, pressable
cards, icon buttons, buttons with @Reset/@CopyToClipboard/@ToAssistant,
plus charts and tables that recompute from the same state.

Run it (needs a real TTY):

    uv run python packages/term/examples/genui_demo.py

No TTY? Print the finished frame instead:

    uv run python packages/term/examples/genui_demo.py --static 80

Stream your own reply text instead of the built-in one:

    uv run python packages/term/examples/genui_demo.py --source reply.txt
"""

from __future__ import annotations

import argparse
import os
import select
import sys
import time
from pathlib import Path

try:
    from ctx.term import ansi, canvas, chrome, genui, keys, markdown, terminal, theme
except ImportError:  # running from a source checkout without an install
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
    from ctx.term import ansi, canvas, chrome, genui, keys, markdown, terminal, theme

# Joined lines (not one triple-quoted block) so no source line passes 99
# columns while every genui statement stays on its own program line.
REPLY = (
    "\n".join(
        [
            "Here is a retirement savings calculator you can play with. Drag the",
            "sliders, click the segments, radio, select, checkbox and the card --",
            "every number recomputes locally, no extra model call.",
            "",
            "```genui",
            (
                "root = Col([head, kpis, chart_card, controls, goal_card, compare, "
                "table_card, actions])"
            ),
            "$initial = 10000",
            "$monthly = 500",
            "$years = 30",
            "$rate = 5",
            '$view = "Balance"',
            '$compound = "Monthly"',
            '$currency = "USD"',
            "$goal = 1000000",
            "$show_notes = true",
            "$boosted = false",
            (
                'head = Col([Title("Retirement savings", "lg"), '
                'Text("Everything below is live: **drag sliders**, click segments, '
                'radio, select, the checkbox, the pressable card, buttons.")], 1)'
            ),
            (
                'rows = @Each(@Range(0, $years + 1), "y", {yr: y, year: "Y" + y, '
                "Contributions: $initial + $monthly * 12 * y, Balance: $rate == 0 ? "
                '$initial + $monthly * 12 * y : $compound == "Monthly" ? '
                "$initial * @Pow(1 + $rate / 1200, 12 * y) + $monthly * "
                "((@Pow(1 + $rate / 1200, 12 * y) - 1) / ($rate / 1200)) : "
                "$initial * @Pow(1 + $rate / 100, y) + $monthly * 12 * y})"
            ),
            "final = @Last(rows)",
            "met = final.Balance >= @Default($goal, 0)",
            (
                'kpis = Grid([Card([Caption("Balance in " + @Plural($years, "year")), '
                'Title(@Format(final.Balance, "currency", 0, $currency), "xl")], "soft"), '
                'Card([Caption("You put in"), '
                'Title(@Format(final.Contributions, "currency", 0, $currency), "xl")], "soft"), '
                'Card([Caption("Goal"), '
                'Title(@Format(@Default($goal, 0), "currency", 0, $currency), "xl")], "soft")], '
                "3, 150, 3)"
            ),
            (
                'chart_card = Card([Row([Title("Growth", "md"), Spacer(), '
                'SegmentedControl($view, ["Balance", "Contributions", "Both"])], 3), '
                'Chart("area", rows, "year", $view == "Balance" ? ["Balance"] : '
                '$view == "Contributions" ? ["Contributions"] : ["Balance", "Contributions"]), '
                'Caption("Switch the segment above: the chart redraws instantly.")], null, 2, 4)'
            ),
            (
                'controls = Card([Row([Title("Inputs", "md"), Spacer(), '
                'IconButton("minus", @Set($years, @Clamp($years - 1, 1, 50)), "Fewer years"), '
                'Text($years + " yrs", "md", null, "semibold"), '
                'IconButton("plus", @Set($years, @Clamp($years + 1, 1, 50)), "More years")], 2), '
                'Grid([Slider($initial, 0, 50000, 1000, "Starting balance", "$"), '
                'Slider($monthly, 0, 2000, 50, "Monthly", "$"), '
                'Slider($rate, 0, 12, 0.5, "Annual return", "%")], 3, 220, 4), '
                'RadioGroup($compound, [{value: "Monthly", label: "Monthly compounding", '
                'description: "Contributions also grow monthly"}, '
                '{value: "Annual", label: "Annual compounding", '
                'description: "Growth applied once a year"}], "Compounding"), '
                'Row([Select($currency, ["USD", "EUR", "GBP"], "Currency"), '
                'Checkbox($show_notes, "Show assumptions"), Spacer(), '
                'Badge($compound + " · " + $currency, "info")], 2), '
                "notes], null, 3, 4)"
            ),
            (
                "notes = $show_notes ? "
                'Text("Assumes contributions at each month end and constant returns. '
                '**Not financial advice.**", "sm", "muted") : '
                'Text("Notes hidden. Click the checkbox to show them.", "sm", "muted")'
            ),
            (
                'goal_card = Card([Row([Title("Your goal", "md"), Spacer(), '
                'Icon(met ? "check-circle" : "circle", "sm", met ? "success" : "faint"), '
                'Text(met ? "On track" : "Not yet on track", "sm", null, "semibold")], 2), '
                'Input($goal, "Goal amount", "number", "1000000"), '
                'Text("Click the field and type a goal; the badge above follows. '
                'Current balance " + @Format(final.Balance, "currency", 0, $currency) + ".", '
                '"sm", "muted")], null, 2, 4)'
            ),
            (
                "compare = Pressable([Row([Col([Text("
                '$boosted ? "Boost applied: +$100/mo" : "Try it: add $100/mo", '
                '"sm", null, "semibold"), '
                'Caption("Click this card; monthly contributions rise and every '
                'number recomputes")], 1), Spacer(), '
                'Badge(@Format($monthly, "currency", 0, $currency) + "/mo", "purple")], 3)], '
                "Action([@Set($monthly, @Clamp($monthly + 100, 0, 2000)), @Set($boosted, true)]), "
                "$boosted, 2)"
            ),
            (
                'snapshots = @Each(@Range(0, @Floor($years / 10) + 1), "i", '
                '[rows[i * 10].year, @Format(rows[i * 10].Balance, "currency", 0, $currency), '
                '@Format(rows[i * 10].Contributions, "currency", 0, $currency)])'
            ),
            (
                'table_card = Card([Title("Every 10 years", "md"), '
                'Table(["Year", "Balance", "You put in"], snapshots)], null, 2, 4)'
            ),
            (
                'actions = Row([Button("Reset all", '
                "@Reset($initial, $monthly, $years, $rate, $view, $compound, $currency, "
                '$goal, $show_notes, $boosted), "ghost"), '
                'Button("Copy summary", @CopyToClipboard("After " + $years + " years: " '
                '+ @Format(final.Balance, "currency", 0, $currency)), "outline", null, "sm", '
                '"copy"), Button("Ask about this plan", '
                '@ToAssistant("Explain this savings plan and whether the assumptions '
                'are sensible"))], 2)'
            ),
            "```",
            "",
            "In a host app the widgets keep working after the answer lands, by",
            "mouse or keys. Here they are simply live once streaming ends.",
        ]
    )
    + "\n"
)


class LiveReply:
    """Reply text -> rows, holding one GenUI runtime per fenced segment."""

    def __init__(self) -> None:
        self.uis: dict[int, genui.GenUI] = {}
        # Row where each segment's program starts in the joined reply rows;
        # mouse coordinates need it to translate frame rows to widget rows.
        self.origins: dict[int, int] = {}
        self.last_ui: genui.GenUI | None = None
        self.last_index = -1
        self._text_cache: dict[tuple, list[str]] = {}

    def render(self, text: str, width: int, *, streaming: bool) -> list[str]:
        rows: list[str] = []
        for index, segment in enumerate(genui.extract_segments(text)):
            if segment.kind == "text":
                key = (index, segment.text, width, streaming)
                chunk = self._text_cache.get(key)
                if chunk is None:
                    chunk = markdown.render(segment.text, width, streaming=streaming)
                    self._text_cache[key] = chunk
            else:
                ui = self.uis.get(index)
                if ui is None:
                    ui = genui.GenUI(segment.text)
                    self.uis[index] = ui
                elif segment.text.startswith(ui.source):
                    ui.feed(segment.text[len(ui.source) :])
                else:
                    ui.set_source(segment.text)
                self.last_ui = ui
                self.last_index = index
                chunk = ui.render(
                    width, streaming=streaming or not segment.closed, interactive=True
                )
            if not chunk:
                continue
            if rows:
                rows.append("")
            if segment.kind == "genui":
                self.origins[index] = len(rows)
            rows.extend(chunk)
        return rows


def static_frame(text: str, width: int) -> list[str]:
    return LiveReply().render(text, width, streaming=False)


def _run(term: terminal.Terminal, text: str, speed: float) -> int:
    reply = LiveReply()
    decoder = keys.KeyDecoder()
    painter = canvas.Painter()
    revealed = 0
    scroll = 0
    follow = True
    status = ""
    status_until = 0.0
    chars_per_second = max(20.0, 300.0 * speed)
    # Paint only when something actually changed (stream grew, an event was
    # consumed, the size moved, the status line expired) and at most 60
    # times a second. The previous loop re-rendered the whole reply on
    # every wakeup and again for every mouse-motion batch, which is what
    # made the demo feel hangy: idle cost is now a timer check, and a
    # motion flood coalesces into one paint.
    dirty = True
    last = time.monotonic()
    last_paint = 0.0
    last_size: tuple[int, int] | None = None
    body: list[str] = []
    max_scroll = 0
    area = 1
    head_len = 2  # title + rule

    def drain_status(ui: genui.GenUI) -> None:
        nonlocal status, status_until, dirty
        for action in ui.drain_actions():
            if action["kind"] == "assistant":
                status = f"@ToAssistant: {action['text']}"
            elif action["kind"] == "copy":
                status = "copied to clipboard"
            else:
                status = f"@OpenUrl: {action['text']}"
            status_until = time.monotonic() + 4.0
            dirty = True

    while True:
        now = time.monotonic()
        if status and now >= status_until:
            status = ""
            dirty = True
        if revealed < len(text):
            grown = int((now - last) * chars_per_second)
            if grown > 0:
                revealed = min(len(text), revealed + grown)
                dirty = True
        last = now
        size = term.size()
        if size != last_size:
            last_size = size
            dirty = True
        rows_n, cols = size
        complete = revealed >= len(text)

        if dirty and now - last_paint >= 1 / 60:
            theme_now = theme.current()
            head = [
                f"{theme_now.tag_style}ctx-term genui demo{ansi.RESET} "
                f"{theme_now.dim_style}live streamed program{ansi.RESET}"
            ]
            body = reply.render(text[:revealed], cols, streaming=not complete)
            area = max(1, rows_n - head_len - 2)  # minus the foot rule + status
            max_scroll = max(0, len(body) - area)
            if follow:
                scroll = max_scroll
            scroll = max(0, min(scroll, max_scroll))
            visible = body[scroll : scroll + area]
            if status and now < status_until:
                hint = status
            elif complete:
                hint = "click/drag widgets · wheel scrolls · tab+arrows work too · q quits"
            else:
                hint = "streaming genui… · wheel scrolls · q quits"
            foot = [chrome.rule(cols), chrome.status_line(cols=cols, left=hint)]
            frame = chrome.frame([*head, chrome.rule(cols), *visible], foot, rows=rows_n)
            payload = painter.paint(frame, cols)
            if payload:
                term.write(payload)
            last_paint = now
            dirty = False

        timeout = max(0.0, last_paint + 1 / 60 - now) if dirty else 0.05
        ready, _, _ = select.select([0], [], [], timeout)
        if not ready:
            continue
        data = b""
        for _ in range(16):
            chunk = os.read(0, 16384)
            if not chunk:
                if not data:
                    return 0
                break
            data += chunk
            ready_again, _, _ = select.select([0], [], [], 0)
            if not ready_again:
                break
        for key in decoder.feed(data):
            if key == "ctrl+c":
                return 0
            mouse = genui.parse_mouse_event(key)
            if mouse is not None:
                action, mrow, mcol = mouse
                ui = reply.last_ui
                in_body = head_len <= mrow < head_len + area
                handled = False
                if complete and ui is not None and in_body:
                    origin = reply.origins.get(reply.last_index, 0)
                    handled = ui.handle_mouse(action, scroll + (mrow - head_len) - origin, mcol)
                    if handled:
                        drain_status(ui)
                        dirty = True
                if not handled and action in ("wheelup", "wheeldown"):
                    step = -3 if action == "wheelup" else 3
                    new_scroll = max(0, min(max_scroll, scroll + step))
                    if new_scroll != scroll:
                        scroll = new_scroll
                        follow = scroll >= max_scroll
                        dirty = True
                continue
            if key in ("pageup", "pagedown"):
                step = -10 if key == "pageup" else 10
                new_scroll = max(0, min(max_scroll, scroll + step))
                if new_scroll != scroll:
                    scroll = new_scroll
                    follow = scroll >= max_scroll
                    dirty = True
                continue
            if not complete:
                if key in ("q", "esc"):
                    return 0
                continue
            ui = reply.last_ui
            if ui is not None and ui.handle_key(key):
                drain_status(ui)
                dirty = True
                continue
            if key in ("q", "esc"):
                return 0
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--static",
        type=int,
        nargs="?",
        const=80,
        default=None,
        metavar="COLS",
        help="print the finished frame and exit",
    )
    parser.add_argument(
        "--source",
        type=Path,
        default=None,
        help="stream this reply file instead of the built-in one",
    )
    parser.add_argument(
        "--speed", type=float, default=1.0, help="streaming speed multiplier (default 1.0)"
    )
    args = parser.parse_args(argv)

    text = args.source.read_text(encoding="utf-8") if args.source else REPLY

    if args.static is not None:
        print("\n".join(static_frame(text, args.static)))
        return 0

    try:
        term = terminal.Terminal()
    except terminal.TerminalError as exc:
        print(
            f"{exc}\nUse --static 80 to print the finished frame without a TTY.", file=sys.stderr
        )
        return 2

    with term:
        # Button tracking + any-event motion on top of Terminal's basic
        # 1000/1006: clicks, drags and hover, like a web page.
        term.write("\x1b[?1002h\x1b[?1003h")
        try:
            return _run(term, text, args.speed)
        finally:
            term.write("\x1b[?1003l\x1b[?1002l")


if __name__ == "__main__":
    raise SystemExit(main())
