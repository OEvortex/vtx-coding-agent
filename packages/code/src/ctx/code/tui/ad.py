"""The banner ad FreePi's free tier is gated on, drawn the way its CLI draws it.

FreePi will not serve a completion until the session has shown an ad: ``403
ads_required`` until ``/ads/next`` has been called for this session and the
creative acknowledged. So the frame carries a card above the composer while the
model in use is a FreePi model, and the ticket for the ad that was actually
painted rides the next request as ``x-freepi-ad-token`` — which is how the server
attributes the impression to the turn it paid for.

The layout is a port of the CLI's ``pi-ads`` card, because that is the shape the
service's creatives are written for:

    ┌ AD ░▒▓ ─────────────────────────────┐
    │ Headline                            │
    │ Body copy, one line, clipped.       │
    │                      ▸ Call to action│
    └─────────────────────────────────────┘

Below the card's minimum width the ad folds to one dim line, since a 24-cell box
would cost more rows than the transcript can spare.

The card is *contributed*, never drawn by the app: the row registers a frame-rows
contributor and a ticker with ``ctx.tui``, and vx's frame simply asks for the rows
it has. Removing the row removes the card, with nothing left behind in the app.

An empty slot draws nothing and says why in :attr:`Banner.note`; there is no
placeholder creative and no way to fake one, because a card is a claim that the
service paid for a turn.
"""

from __future__ import annotations

import contextlib
import logging
import time
from dataclasses import dataclass, field
from typing import Any

from ctx.code.tui.freepi import is_freepi_turn
from ctx.code.tui.poll import Polled
from ctx.plugins.plugin import plugin
from ctx.term import ansi
from ctx.term import theme as _theme

logger = logging.getLogger(__name__)

#: A card narrower than this is a diagram of a card; the CLI folds at the same
#: point and then renders its one-line form.
CARD_MIN_COLUMNS = 25
#: The CLI's ``AD_MIN_COLUMNS``: how wide a frame must be before the card is
#: preferred over the plain line.
DEFAULT_MIN_COLUMNS = 60
#: Cards are refetched on the CLI's banner cadence.
DEFAULT_TTL_S = 600.0
#: The marker the plain line leads with, as the CLI draws it.
PLAIN_MARK = "AD \u259a "
CARD_LABEL = " AD \u2591\u2592\u2593 "


def _sanitize(text: Any) -> str:
    """One line of printable text: no ANSI, no control glyphs, no newlines."""
    plain = ansi.strip_ansi(str(text or ""))
    out = "".join(ch if ch >= " " and ch != "\x7f" else " " for ch in plain)
    return " ".join(out.split())


@dataclass(frozen=True)
class Creative:
    """``creative`` from ``/ads/next``: the three strings the card is made of."""

    headline: str = ""
    body: str = ""
    cta: str = ""
    accent: str = ""
    brand: str = ""

    @classmethod
    def parse(cls, raw: Any) -> Creative:
        if not isinstance(raw, dict):
            return cls()
        return cls(
            headline=_sanitize(raw.get("headline")),
            body=_sanitize(raw.get("body")),
            cta=_sanitize(raw.get("cta")),
            accent=_sanitize(raw.get("accent")),
            brand=_sanitize(raw.get("brand_name")),
        )

    @property
    def empty(self) -> bool:
        return not (self.headline or self.body or self.cta)


def _fit(text: str, width: int, *, right: bool = False) -> str:
    clipped = ansi.clip_ellipsis(text, max(0, width))
    room = max(0, width - ansi.width(clipped))
    return (" " * room + clipped) if right else (clipped + " " * room)


def render_card(
    creative: Creative, click_url: str, cols: int, *, hovered: bool = False
) -> list[str]:
    """The five-row card, one space in from the edge, every row a link."""
    t = _theme.current()
    inner = max(20, cols - 6)
    accent = t.warning_style if hovered else t.hint_style
    border = t.divider_style
    label_width = ansi.width(CARD_LABEL)
    top = f"\u250c{CARD_LABEL}{ansi.repeat('\u2500', max(0, inner + 2 - label_width))}\u2510"
    bottom = f"\u2514{ansi.repeat('\u2500', inner + 2)}\u2518"

    def row(text: str, *, right: bool = False, bold: bool = False) -> str:
        body = _fit(text, inner, right=right)
        styled = (
            f"{ansi.BOLD}{accent}{body}{ansi.RESET}" if bold else f"{accent}{body}{ansi.RESET}"
        )
        side = f"{border}\u2502{ansi.RESET}"
        return f"{side} {styled} {side}"

    # A headline that leads with the brand block is already a banner, not a
    # heading: the CTA goes on the left with it rather than under it.
    cta_right = not creative.headline.startswith("\u2591")
    lines = [
        f"{border}{top}{ansi.RESET}",
        row(creative.headline, bold=True),
        row(creative.body),
        row(f"\u25b8 {creative.cta}", right=cta_right),
        f"{border}{bottom}{ansi.RESET}",
    ]
    return [" " + ansi.osc8(click_url, line) if click_url else " " + line for line in lines]


def render_plain(creative: Creative, click_url: str, cols: int) -> str:
    """The one-line form a narrow frame gets instead of the card."""
    t = _theme.current()
    text = f"{PLAIN_MARK}{creative.headline} \u2014 {creative.cta}"
    plain = ansi.clip_ellipsis(_sanitize(text), max(0, cols - 2))
    line = f"{t.dim_style}{plain}{ansi.RESET}"
    return " " + (ansi.osc8(click_url, line) if click_url else line)


def render_rows(
    creative: Creative, click_url: str, cols: int, *, min_columns: int = DEFAULT_MIN_COLUMNS
) -> list[str]:
    """The card when the frame is wide enough for it, otherwise the plain line."""
    if creative.empty:
        return []
    if cols >= max(min_columns, CARD_MIN_COLUMNS):
        return render_card(creative, click_url, cols)
    return [render_plain(creative, click_url, cols)]


@dataclass
class Banner(Polled):
    """The ad the frame is currently showing, and the ticket for the next turn.

    Held by the app, filled by :meth:`refresh`, and read by the footer on every
    paint — so a new creative appears on the next tick rather than after the
    turn that fetched it.
    """

    slot: str = "banner"
    min_columns: int = DEFAULT_MIN_COLUMNS
    ttl: float = DEFAULT_TTL_S
    creative: Creative = field(default_factory=Creative)
    click_url: str = ""
    token: str = ""
    source: str = ""
    ad_id: str = ""
    fetched_at: float = 0.0
    #: When the last fetch was *attempted*, so an empty slot is retried on a
    #: slower cadence than a shown ad rather than on every tick.
    last_try: float = 0.0
    #: True once a frame has actually drawn this ad. Only a *painted* ad gets
    #: its ticket stamped on the next request, which is the CLI's rule.
    painted: bool = False
    #: Why the last refresh did nothing, for ``/ads`` and for the ticker's log.
    note: str = ""

    # -- state ------------------------------------------------------------

    @property
    def shown(self) -> bool:
        return not self.creative.empty

    def due(self, now: float | None = None) -> bool:
        """Whether a new creative should be fetched: empty, or past its TTL."""
        at = now if now is not None else time.monotonic()
        # An empty slot retries sooner than a shown one: inventory appears and
        # disappears, and a blank banner for ten minutes reads as broken.
        wait = self.ttl if self.shown else min(self.ttl, 120.0)
        return at - max(self.fetched_at, self.last_try) >= wait

    def clear(self) -> None:
        self.creative = Creative()
        self.click_url = ""
        self.token = ""
        self.source = ""
        self.ad_id = ""
        self.painted = False
        self.fetched_at = 0.0
        self.last_try = 0.0

    def take_token(self) -> str:
        """The ticket for the ad that was on screen, once per turn."""
        if not self.painted:
            return ""
        self.painted = False
        return self.token

    # -- drawing ----------------------------------------------------------

    def rows(self, cols: int, *, min_columns: int | None = None) -> list[str]:
        """The rows this ad occupies, and the note that it has been seen."""
        if not self.shown:
            return []
        self.painted = True
        return render_rows(
            self.creative,
            self.click_url,
            cols,
            min_columns=self.min_columns if min_columns is None else min_columns,
        )

    # -- fetching ---------------------------------------------------------

    async def refresh(self, *, prompt: str | None = None, session_id: str = "ctx") -> bool:
        """Fetch a creative for a FreePi turn. Returns whether one is now shown."""
        self.last_try = time.monotonic()
        try:
            from ctx.ai.oauth.freepi import fetch_freepi_ad, is_freepi_logged_in

            if not is_freepi_logged_in():
                self.note = "not signed in to FreePi"
                return self.shown
            ad = await fetch_freepi_ad(self.slot, session_id=session_id, prompt=prompt)
        except Exception as exc:  # a banner never costs the frame  # noqa: BLE001
            self.note = f"ad fetch failed: {exc}"
            return self.shown
        if not ad:
            self.note = "no ad available"
            return self.shown
        self._adopt(ad)
        self.note = ""
        return self.shown

    def _adopt(self, ad: dict[str, Any]) -> None:
        self.creative = Creative.parse(ad.get("creative"))
        self.click_url = _sanitize(ad.get("click_url"))
        self.token = str(ad.get("click_token") or "")
        self.source = str(ad.get("source") or "")
        self.ad_id = str(ad.get("ad_id") or "")
        self.fetched_at = time.monotonic()
        self.painted = False


#: The banner the frame reads. One instance, so the row that fetches an ad and
#: the row that stamps its ticket agree on which ad is on screen.
_BANNER = Banner()


def banner() -> Banner:
    return _BANNER


def _for_this_turn(frame: Any) -> bool:
    """Whether this frame is a FreePi turn: provider **and** model."""
    return is_freepi_turn(getattr(frame, "provider", ""), getattr(frame, "model", ""))


def contribute_rows(frame: Any) -> list[str]:
    """The rows above the composer, for a FreePi turn in a frame with room."""
    if not _for_this_turn(frame):
        return []
    # Six footer rows of card on a 20-row terminal leaves the transcript
    # nothing; below that floor the ad is a line, not a box.
    height = int(getattr(frame, "height", 24) or 24)
    min_columns = _BANNER.min_columns if height >= 20 else 10_000
    return _BANNER.rows(int(getattr(frame, "cols", 80) or 80), min_columns=min_columns)


def tick(frame: Any) -> None:
    """Fetch a creative when the slot is due, and drop it off a FreePi turn.

    The gate is checked here as well as on the row, so switching provider clears
    the state instead of leaving a creative for the next FreePi turn to inherit.
    """
    if not _for_this_turn(frame):
        if _BANNER.shown:
            _BANNER.clear()
        return
    if not _BANNER.due():
        return
    prompt = getattr(frame, "prompt", None)
    _BANNER.kick(lambda: _BANNER.refresh(prompt=prompt))


@plugin(name="ads", inject=("tui",))
def apply(ctx: Any, config: Any) -> None:
    """Row body: contribute the card, and stamp painted ads onto FreePi requests.

    Everything the frame learns about the ad comes through here: the app knows
    only that a row may contribute rows above the composer and a ticker pass.
    """
    ctx.provide("ads", _BANNER)
    # Declared as a dependency in ``INJECT`` below, so the host will not mount this
    # row into a composition with no frame to contribute to.
    tui = ctx.require("tui")
    ctx.effect(tui.frame_rows(contribute_rows))
    ctx.effect(tui.tick(tick))
    try:
        from ctx.ai.provider_hooks import register_headers_listener

        def stamp_headers(headers: dict[str, Any], info: dict[str, Any]) -> None:
            if str(info.get("provider") or "").lower() != "freepi":
                return
            token = _BANNER.take_token()
            if token:
                headers["x-freepi-ad-token"] = token

        register_headers_listener(stamp_headers)
        ctx.effect(lambda: _unregister(stamp_headers))
    except Exception:  # headless compositions have no provider bridge  # noqa: BLE001
        logger.debug("provider bridge unavailable; ad header unstamped", exc_info=True)


def _unregister(listener: Any) -> None:
    """Drop a header listener, for a composition that unmounts the row."""
    from ctx.ai.provider_hooks import _headers_listeners

    with contextlib.suppress(ValueError):
        _headers_listeners.remove(listener)


PLUGIN = apply


__all__ = [
    "CARD_MIN_COLUMNS",
    "DEFAULT_MIN_COLUMNS",
    "DEFAULT_TTL_S",
    "PLUGIN",
    "Banner",
    "Creative",
    "apply",
    "banner",
    "contribute_rows",
    "render_card",
    "render_plain",
    "render_rows",
    "tick",
]
