"""The FreePi credit meter the statusline shows while a FreePi model is in use.

A free-lane account is metered per day: ``/me`` reports the credits left of the
day's allowance, the dollar cap behind premium turns, the refill time, and the
tier the server has put this account in. The statusline is the only place that
survives every screen — a turn running, a picker open, the swarm board — so the
meter lives there, next to the model it pays for.

Nothing here is drawn when the model in use is not a FreePi model: the numbers
belong to that account, and showing them beside someone else's model would be a
reading of the wrong meter.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from ctx.code.tui.freepi import is_freepi_turn
from ctx.code.tui.poll import Polled
from ctx.plugins.plugin import plugin
from ctx.term import ansi

#: ``/me`` is cheap but not free of latency; the day's allowance moves at turn
#: granularity, so a class-minute refresh is enough to keep it honest.
DEFAULT_TTL_S = 60.0
#: A failed lookup retries at this pace, so a signed-out session does not poll.
FAIL_TTL_S = 300.0
#: How close to the reset the statusline starts saying when it is.
_REFILL_NOTE_S = 3600.0


def _compact(count: Any) -> str:
    """``950``, ``4k``, ``12.5k`` — enough digits for a statusline segment."""
    try:
        value = float(count)
    except (TypeError, ValueError):
        return ""
    if value >= 100_000:
        return f"{value / 1000:.0f}k"
    if value >= 1000:
        text = f"{value / 1000:.1f}"
        return f"{text.rstrip('0').rstrip('.')}k"
    return f"{value:.0f}"


def _duration(seconds: float) -> str:
    """``9m``, ``42m``, ``1h0m`` — the shortest honest way to say how long."""
    minutes = max(1, int(seconds // 60))
    if minutes < 60:
        return f"{minutes}m"
    hours, rest = divmod(minutes, 60)
    return f"{hours}h{rest:02d}m"


@dataclass
class Credits(Polled):
    """The account's standing, as the statusline needs it.

    Fields mirror ``/me``; anything the server omits stays ``None`` and simply
    does not appear in the segment.
    """

    remaining_credits_today: int | None = None
    allowance_credits: int | None = None
    remaining_usd_today: float | None = None
    cap_usd_today: float | None = None
    premium_credits: int | None = None
    tier: str = ""
    lane: str = ""
    refill_at: str = ""
    fetched_at: float = 0.0
    last_try: float = 0.0
    note: str = ""

    # -- state ------------------------------------------------------------

    @property
    def known(self) -> bool:
        return self.fetched_at > 0.0 and (
            self.remaining_credits_today is not None or self.cap_usd_today is not None
        )

    def due(self, now: float | None = None) -> bool:
        at = now if now is not None else time.monotonic()
        refill = self._refill_in()
        if refill is not None and refill <= 0:
            # The day rolled over: the reading is now yesterday's, whatever its age.
            return True
        wait = DEFAULT_TTL_S if self.known else FAIL_TTL_S
        return at - max(self.fetched_at, self.last_try) >= wait

    def clear(self) -> None:
        self.remaining_credits_today = None
        self.allowance_credits = None
        self.remaining_usd_today = None
        self.cap_usd_today = None
        self.premium_credits = None
        self.tier = ""
        self.lane = ""
        self.refill_at = ""
        self.fetched_at = 0.0
        self.last_try = 0.0

    # -- drawing ----------------------------------------------------------

    def segment(self) -> str:
        """``4k/4k cr · refills 42m`` — the day's credits and, when close, the reset.

        The refill only joins the row in the last hour: further out it is a fact
        about tomorrow, and the statusline has an hour's worth of other things
        to say.
        """
        meter = self._meter()
        if not meter:
            return ""
        refill = self._refill_in()
        if refill is not None and 0 < refill <= _REFILL_NOTE_S:
            return f"{meter} \u00b7 refills {_duration(refill)}"
        return meter

    def _meter(self) -> str:
        remaining = self.remaining_credits_today
        if remaining is not None:
            allowance = _compact(self.allowance_credits) if self.allowance_credits else ""
            left = _compact(remaining)
            return f"{left}/{allowance} cr" if allowance else f"{left} cr"
        if self.cap_usd_today:
            return f"${(self.remaining_usd_today or 0.0):.2f}/${self.cap_usd_today:.2f}"
        return ""

    def _refill_in(self) -> float | None:
        """Seconds until the day's allowance resets, or ``None`` if unknown."""
        if not self.refill_at:
            return None
        try:
            reset = datetime.fromisoformat(self.refill_at.replace("Z", "+00:00"))
        except (TypeError, ValueError):
            return None
        if reset.tzinfo is None:
            reset = reset.replace(tzinfo=UTC)
        return (reset - datetime.now(UTC)).total_seconds()

    def styled(self) -> str:
        """The segment in the statusline's dim ink; empty when there is nothing."""
        text = self.segment()
        if not text:
            return ""
        from ctx.term import theme

        return f"{theme.current().dim_style}{text}{ansi.RESET}"

    # -- fetching ---------------------------------------------------------

    async def refresh(self) -> bool:
        """Read ``/me`` once. Never raises; a failure leaves the last reading."""
        self.last_try = time.monotonic()
        try:
            from ctx.ai.oauth.freepi import fetch_freepi_me

            me = await fetch_freepi_me()
        except Exception as exc:  # a meter never costs the frame  # noqa: BLE001
            self.note = f"credit lookup failed: {exc}"
            return self.known
        if not me:
            self.note = "no credit reading"
            return self.known
        self._adopt(me)
        self.note = ""
        return True

    def _adopt(self, me: dict[str, Any]) -> None:
        self.remaining_credits_today = _as_int(me.get("remaining_credits_today"))
        self.allowance_credits = _as_int(me.get("allowance_credits"))
        self.remaining_usd_today = _as_float(me.get("remaining_usd_today"))
        self.cap_usd_today = _as_float(me.get("cap_usd_today"))
        self.premium_credits = _as_int(me.get("premium_credits"))
        self.tier = str(me.get("tier") or "")
        self.lane = str(me.get("lane") or "")
        self.refill_at = str(me.get("refill_at") or "")
        self.fetched_at = time.monotonic()


def _as_int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _as_float(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


#: The reading the statusline shows, shared with whatever else asks for it.
_CREDITS = Credits()


def credits() -> Credits:
    return _CREDITS


def contribute_segment(frame: Any) -> str:
    """The meter, for a FreePi turn and no other: provider **and** model."""
    if not is_freepi_turn(getattr(frame, "provider", ""), getattr(frame, "model", "")):
        return ""
    return _CREDITS.segment()


def tick(frame: Any) -> None:
    """Read ``/me`` when the reading is due, and forget it off a FreePi turn."""
    if not is_freepi_turn(getattr(frame, "provider", ""), getattr(frame, "model", "")):
        if _CREDITS.known:
            _CREDITS.clear()
        return
    if _CREDITS.due():
        _CREDITS.kick(_CREDITS.refresh)


@plugin(name="credits", inject=("tui",))
def apply(ctx: Any, config: Any) -> None:
    """Row body: contribute the meter, and publish it for anything else that asks."""
    ctx.provide("credits", _CREDITS)
    # Declared as a dependency in ``apply.inject`` below: a meter nobody can draw
    # is a misconfigured profile, not a silent no-op.
    tui = ctx.require("tui")
    ctx.effect(tui.status_segment(contribute_segment))
    ctx.effect(tui.tick(tick))


PLUGIN = apply


__all__ = ["DEFAULT_TTL_S", "FAIL_TTL_S", "PLUGIN", "Credits", "apply", "credits"]
