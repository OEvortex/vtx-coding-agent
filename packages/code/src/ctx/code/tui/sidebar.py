"""The sidebar: the plan the model is following, the terminals it left open, and
the live turn stats.

Three sections, each foldable, each sized to what is left of the panel. A header
is one line -- the name on the left, a progress meter through the middle and the
count on the right -- and a chevron is the whole fold affordance. Rows that open
something end in a chevron, so the interactivity sits on the rows instead of in a
sentence under them.
"""

from dataclasses import dataclass, field

from ctx.code.tui.ext import seam
from ctx.term import ansi, theme

#: Below these the panel costs more than it shows: a canvas narrower than a diff
#: hunk, or a column so short that both sections come out as ``N more…``. Both
#: are floors, not preferences - the panel gives way first.
SIDEBAR_MIN_COLS = 92
SIDEBAR_MIN_ROWS = 18
SIDEBAR_MIN_WIDTH = 24
SIDEBAR_WIDTH = 30

#: A real minus reads as arithmetic; ruff's ambiguity rule wants it escaped.
MINUS = "\u2212"

#: The columns the panel and its rule need: the rule plus one space.
SIDEBAR_CHROME = 2


def _rate(value: float) -> str:
    """A tokens/sec figure, compact past a thousand."""
    return f"{value / 1000:.1f}k" if value >= 1000 else f"{value:.0f}"


#: A sparkline's bars, quietest to loudest, for the idle dashboard.
_BARS = "▁▂▃▄▅▆▇█"


def _spark(values: list[float], width: int) -> str:
    """The last ``width`` samples as bars, scaled to their own peak."""
    tail = values[-width:] if width > 0 else []
    if not tail:
        return ""
    top = max(tail) or 1
    return "".join(_BARS[min(len(_BARS) - 1, int(value / top * len(_BARS)))] for value in tail)


@seam("sidebar.cols")
def sidebar_cols(cols: int, rows: int) -> int:
    """The panel's width, or 0 when the terminal is too small to hold both.

    The panel never takes more than a quarter of the width: a 30-column column
    beside a 60-column transcript is a panel nobody can read either side of.
    """
    if cols < SIDEBAR_MIN_COLS or rows < SIDEBAR_MIN_ROWS:
        return 0
    return max(SIDEBAR_MIN_WIDTH, min(SIDEBAR_WIDTH, cols // 4))


@dataclass
class Todo:
    """One row of the plan: what the model says it is doing."""

    text: str
    status: str = "pending"  # pending | active | done | blocked


@dataclass
class JobRow:
    """A background command as the panel draws it.

    The registry owns the process; this is only the four things a row needs, so
    the sidebar does not have to import the tool layer to draw a list.
    """

    id: str
    command: str
    status: str = "running"
    label: str = ""


@dataclass
class Stats:
    """Live turn telemetry for the STATS section: a snapshot, not a source.

    The app measures these; the panel only draws them. ``tps`` is the current
    (or last) turn's decode speed and ``tps_series`` the per-turn history the
    sparkline draws. ``cache`` is the prompt-cache hit rate of the last request.
    """

    tps: float | None = None
    cache: float | None = None  # 0..1
    live: bool = False
    tps_series: list[float] = field(default_factory=list)

    def has_data(self) -> bool:
        return self.tps is not None or bool(self.tps_series)


@dataclass
class Sidebar:
    """The panel: the plan on top, the terminals, then the live stats at the bottom."""

    todos: list[Todo] = field(default_factory=list)
    jobs: list[JobRow] = field(default_factory=list)
    #: The disclosures: each section's open state, and the row that folds it.
    todos_open: bool = True
    jobs_open: bool = True
    tasks_header_row: int | None = None
    jobs_header_row: int | None = None
    #: Screen row -> job id, so a click opens that terminal.
    job_hits: dict[int, str] = field(default_factory=dict)
    stats: Stats = field(default_factory=Stats)
    stats_open: bool = True
    stats_header_row: int | None = None
    #: Set once a finished plan has lingered long enough: the plan is closed, so
    #: the section hides even though the todos are still held (a click to reopen
    #: is not offered -- a closed plan is done, not folded).
    tasks_hidden: bool = False

    def has_content(self) -> bool:
        """Anything worth a column: a live plan, a command running, or live stats."""
        plan = bool(self.todos) and not self.tasks_hidden
        return bool(plan or self.jobs or self.stats.live or self.stats.has_data())

    @seam("sidebar.rows")
    def rows(self, width: int, height: int) -> list[str]:
        """Exactly ``height`` rows: the plan, the terminals, then the stats line."""
        self.job_hits = {}
        self.stats_header_row = None
        # A folded section keeps its header and one line; an open plan needs a
        # header and one task before the rows are worth spending. No plan at all
        # is no section at all: the terminals get the whole panel.
        show_tasks = bool(self.todos) and not self.tasks_hidden
        if not show_tasks and not self.jobs:
            # Nothing to list: an empty rule column reads as broken. Make it a
            # quiet live dashboard instead, centred in the panel.
            return self._idle(width, height)
        body = max(0, height - 1)
        floor = 0 if not show_tasks else (2 if not self.todos_open else 3)
        jobs_h = min(self._jobs_height(), max(0, body - floor))
        jobs = self._terminals(width, jobs_h)  # size the section
        self.job_hits = {}  # the sizing pass used base 0; the real one sets it
        out: list[str] = []
        if show_tasks:
            out.extend(self._tasks(width, body - len(jobs)))
        else:
            self.tasks_header_row = None
        out.extend(self._terminals(width, jobs_h, base=len(out)))
        while len(out) < height:
            out.append("")
        # The stats are one quiet line at the foot of the panel, not a section.
        footer = self._stats_footer(width)
        if footer and height:
            out[height - 1] = footer
        return out[:height]

    # -- the live stats ----------------------------------------------------

    @staticmethod
    def _center(text: str, width: int) -> str:
        """A line padded to sit in the middle of ``width`` cells."""
        lead = max(0, (width - ansi.width(text)) // 2)
        return ansi.clip(" " * lead + text, width)

    def _idle(self, width: int, height: int) -> list[str]:
        """No plan and no jobs: a centred, dim dashboard instead of a bare column.

        Shows a live/idle dot, the turn's tok/s sparkline, the current rate and
        the cache hit rate -- the same numbers as the footer, given the room to
        look intentional when there is nothing else to draw.
        """
        self.tasks_header_row = None
        self.jobs_header_row = None
        if height <= 0:
            return []
        st = self.stats
        t = theme.current()
        lines: list[str] = []
        if st.live:
            dot = f"{t.tag_style}●{ansi.RESET} {t.dim_style}LIVE{ansi.RESET}"
        else:
            dot = f"{t.dim_style}○ IDLE{ansi.RESET}"
        lines.append(self._center(dot, width))
        series = [value for value in st.tps_series if value]
        if len(series) >= 2:
            bars = _spark(series, min(max(4, width - 4), 12))
            lines.append(self._center(f"{t.hint_style}{bars}{ansi.RESET}", width))
        parts: list[str] = []
        if st.tps is not None:
            parts.append(
                f"{ansi.BOLD}{t.tag_style}{_rate(st.tps)}{ansi.RESET}"
                f"{t.dim_style} tok/s{ansi.RESET}"
            )
        if st.cache is not None:
            pct = f"{st.cache * 100:.1f}".rstrip("0").rstrip(".")
            parts.append(f"{t.green_style}{pct}%{ansi.RESET}{t.dim_style} cache{ansi.RESET}")
        if parts:
            lines.append(self._center(f" {t.dim_style}·{ansi.RESET} ".join(parts), width))
        elif st.live:
            # A turn that has just started: a faint baseline so the column reads
            # as "warming up", not as a bug.
            lines.append(self._center(f"{t.dim_style}▁▁▁▁▁▁{ansi.RESET}", width))
        out = [""] * height
        top = max(0, (height - len(lines)) // 2)
        for index, line in enumerate(lines):
            if top + index < height:
                out[top + index] = line
        return out

    def _stats_footer(self, width: int) -> str:
        """``182 tok/s · 92%`` -- the numbers only, no header, no bars."""
        st = self.stats
        if st.tps is None and st.cache is None:
            return ""
        t = theme.current()
        parts: list[str] = []
        if st.tps is not None:
            parts.append(
                f"{t.tag_style}{_rate(st.tps)}{ansi.RESET}{t.dim_style} tok/s{ansi.RESET}"
            )
        if st.cache is not None:
            pct = f"{st.cache * 100:.1f}".rstrip("0").rstrip(".")
            parts.append(f"{t.green_style}{pct}%{ansi.RESET}")
        sep = f" {t.dim_style}\u00b7{ansi.RESET} "
        return ansi.clip(" " + sep.join(parts), width)

    # -- chrome ------------------------------------------------------------

    def _head(
        self,
        label: str,
        meta: str,
        width: int,
        open_: bool,
        *,
        done: int | None = None,
        total: int | None = None,
        meta_style: str = "",
    ) -> str:
        """``▾ PLAN ━━━━━━━──── 2/5``: name, an inline progress meter, the count.

        The chevron is the whole fold affordance. When the section has a
        progress figure the meter fills the gap between name and count, so a
        section is one tidy line instead of a header plus a full-width rule.
        """
        t = theme.current()
        chevron = "▾" if open_ else "▸"
        text = f"{t.hint_style}{ansi.BOLD}{label.upper()}{ansi.DIM_OFF}{ansi.RESET}"
        left = f"{t.dim_style}{chevron}{ansi.RESET} {text}"
        if not meta:
            return ansi.clip(left, width)
        gap = width - ansi.width(left) - ansi.width(meta)
        if done is not None and total and gap >= 6:
            meter_w = gap - 2
            filled = round(meter_w * done / total)
            meter = (
                f"{t.hint_style}{ansi.repeat('━', filled)}"
                f"{t.dim_style}{ansi.repeat('─', meter_w - filled)}{ansi.RESET}"
            )
            row = f"{left} {meter} {t.dim_style}{meta}{ansi.RESET}"
        else:
            lead = t.dim_style + "." * max(1, gap) + ansi.RESET
            row = f"{left}{lead}{meta_style or t.dim_style}{meta}{ansi.RESET}"
        return ansi.clip(row, width)

    # -- the plan ---------------------------------------------------------

    def _tasks(self, width: int, height: int, base: int = 0) -> list[str]:
        t = theme.current()
        marks = {
            "done": ("✓", t.dim_style),
            "active": ("▸", t.tag_style),
            "pending": ("○", t.dim_style),
            "blocked": ("⊘", t.dim_style),
        }
        total = len(self.todos)
        done = sum(1 for todo in self.todos if todo.status == "done")
        out = [
            self._head("Plan", f"{done}/{total}", width, self.todos_open, done=done, total=total)
        ]
        self.tasks_header_row = base
        if not self.todos_open:
            # Folded, the section keeps the one line that is the point of it:
            # what the run is doing now. The count is already in the header.
            active = next((todo for todo in self.todos if todo.status == "active"), None)
            if active is not None and height >= 2:
                first = ansi.wrap_cached(active.text, max(4, width - 4))[0]
                out.append(
                    ansi.clip(
                        f" {t.tag_style}▸{ansi.RESET} {t.hint_style}{first}{ansi.RESET}", width
                    )
                )
            return out
        # One row is reserved for the hint, and `more…` needs one of its own.
        room = max(0, height - len(out) - 1)

        def chunk_for(todo: Todo) -> list[str]:
            glyph, style = marks.get(todo.status, ("○", t.dim_style))
            active = todo.status == "active"
            label_style = t.hint_style + ansi.BOLD if active else t.dim_style
            lines = ansi.wrap_cached(todo.text, max(4, width - 4))
            rows: list[str] = []
            for index, line in enumerate(lines):
                if index:
                    lead = f" {t.dim_style}│{ansi.RESET} " if active else "   "
                else:
                    lead = f" {style}{glyph}{ansi.RESET} "
                rows.append(ansi.clip(f"{lead}{label_style}{line}{ansi.RESET}", width))
            return rows

        shown = 0
        for index, todo in enumerate(self.todos):
            chunk = chunk_for(todo)
            remaining = len(self.todos) - index
            used = len(out) - 1
            if used + len(chunk) > room or (used + len(chunk) >= room and remaining > 1):
                break
            out.extend(chunk)
            shown += 1
        if shown < len(self.todos):
            # Say how much of the plan is off the bottom instead of pretending
            # the list ended, and never let that line eat the hint's row.
            if len(out) - 1 >= room and len(out) > 1:
                out.pop()
            out.append(f"{t.dim_style}{len(self.todos) - shown} more…{ansi.RESET}")
        return out

    # -- the background terminals -----------------------------------------

    def _jobs_height(self) -> int:
        """Rows the section wants: a header, and one row per job when open."""
        if not self.jobs:
            return 0
        return len(self.jobs) + 2 if self.jobs_open else 2

    def _terminals(self, width: int, height: int, base: int = 0) -> list[str]:
        """One row per job: what is running, and how the rest ended.

        The count on the header is running/total, because the question a person
        asks a job list is "is anything still going".
        """
        if not self.jobs or height < 2:
            return []
        t = theme.current()
        running = sum(1 for job in self.jobs if job.status == "running")
        rows = ["", self._head("Terminals", f"{running}/{len(self.jobs)}", width, self.jobs_open)]
        self.jobs_header_row = base + len(rows) - 1
        if not self.jobs_open:
            return rows
        if height < 3:
            # A header with nothing under it is not a list: show no section.
            self.jobs_header_row = None
            return []
        # The `more…` line only costs a row when something is actually cut.
        room = max(1, height - len(rows))
        if len(self.jobs) > room:
            room -= 1
        shown = 0
        for job in self.jobs:
            if shown >= room:
                break
            self.job_hits[base + len(rows)] = job.id
            rows.append(self._job_row(job, width))
            shown += 1
        if shown < len(self.jobs):
            rows.append(f"{t.dim_style}{len(self.jobs) - shown} more…{ansi.RESET}")
        return rows

    def _job_row(self, job: JobRow, width: int) -> str:
        t = theme.current()
        glyph, style = {
            "running": ("●", t.tag_style),
            "done": ("✓", t.dim_style),
            "failed": ("✕", t.red_style),
            "stopped": ("⊘", t.red_style),
        }.get(job.status, ("·", t.dim_style))
        meta = f"{job.label}  \u203a"
        col = ansi.width(meta) + 1
        name = ansi.clip_ellipsis(job.command, max(6, width - col - 4))
        row = f" {style}{glyph}{ansi.RESET} {t.hint_style}{name}{ansi.RESET}"
        row = ansi.pad(row, max(1, width - col))
        return ansi.clip(f"{row}{t.dim_style}{meta}{ansi.RESET}", width)
