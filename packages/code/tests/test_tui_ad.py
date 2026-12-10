"""The sponsor banner: the card shape, its state, and its ticket on the wire."""

from __future__ import annotations

import asyncio
import re

import pytest
from ctx.ai import provider_hooks
from ctx.code.tui import ad, ext, freepi

_ANSI = re.compile(r"\x1b\[[0-9;]*m")
_OSC = re.compile(r"\x1b\]8;;[^\x1b]*\x1b\\")


class _FakeCtx:
    def __init__(self) -> None:
        self.services: dict[str, object] = {"tui": ext.TuiService()}

    def provide(self, key, value):
        self.services[key] = value
        return value

    def get(self, key, default=None):
        return self.services.get(key, default)

    def require(self, key):
        return self.services[key]

    def effect(self, fn):
        return fn


def plain(line: str) -> str:
    return _OSC.sub("", _ANSI.sub("", line))


#: What ``/ads/next`` returns: the three strings the card is made of.
CREATIVE = {
    "headline": "Ship faster with FreePi",
    "body": "Unlimited free tokens across the models you already use.",
    "cta": "Open the dashboard",
}
URL = "https://freepi.ai/dashboard"


def _creative() -> ad.Creative:
    return ad.Creative.parse(CREATIVE)


@pytest.fixture(autouse=True)
def _clean():
    banner = ad.banner()
    banner.clear()
    banner.note = ""
    provider_hooks.reset_listeners()
    yield
    banner.clear()
    provider_hooks.reset_listeners()


class TestCard:
    def test_the_card_is_five_rows_with_its_borders(self):
        rows = ad.render_card(_creative(), URL, 100)
        assert len(rows) == 5
        assert all(row.startswith(" ") for row in rows)
        text = [plain(row) for row in rows]
        assert "AD \u2591\u2592\u2593" in text[0]
        assert text[0].startswith(" \u250c") and text[0].endswith("\u2510")
        assert text[-1].startswith(" \u2514") and text[-1].endswith("\u2518")
        assert text[1].strip().startswith(f"\u2502 {_creative().headline}")
        assert text[1].endswith("\u2502")
        assert _creative().body in text[2]
        assert text[3].rstrip().rstrip("\u2502").rstrip().endswith(_creative().cta)

    def test_every_row_is_a_link(self):
        rows = ad.render_card(_creative(), URL, 100)
        for row in rows:
            assert f"\x1b]8;;{URL}\x1b\\" in row

    def test_the_card_fits_the_width_it_is_given(self):
        for cols in (40, 60, 80, 120):
            rows = ad.render_card(_creative(), URL, cols)
            assert all(len(plain(row)) <= cols for row in rows)

    def test_the_cta_is_right_aligned_unless_the_headline_is_branded(self):
        right = plain(ad.render_card(_creative(), "", 100)[3]).rstrip().rstrip("\u2502").rstrip()
        assert right.endswith(_creative().cta) and "\u25b8" in right
        assert right.index("\u25b8") > 20
        branded = ad.Creative(headline="\u2591brand: hello", body="b", cta="Go")
        left = plain(ad.render_card(branded, "", 100)[3])
        assert "\u25b8 Go" in left[:40]

    def test_narrow_frames_get_one_line(self):
        rows = ad.render_rows(_creative(), URL, 40)
        assert len(rows) == 1
        assert plain(rows[0]).strip().startswith(ad.PLAIN_MARK)

    def test_wide_frames_get_the_card(self):
        assert len(ad.render_rows(_creative(), "", 100)) == 5

    def test_an_empty_creative_draws_nothing(self):
        assert ad.render_rows(ad.Creative(), "", 100) == []

    def test_creative_is_sanitized(self):
        parsed = ad.Creative.parse(
            {
                "headline": "\x1b[31mRed\x1b[0m\ttitle\n",
                "body": "two\nlines",
                "cta": "Go",
                "brand_name": "B",
            }
        )
        assert parsed.headline == "Red title"
        assert parsed.body == "two lines"
        assert parsed.brand == "B"


class TestBanner:
    def test_an_empty_banner_is_due_and_paints_nothing(self):
        banner = ad.Banner()
        assert banner.due()
        assert not banner.shown
        assert banner.rows(100) == []

    def test_adopting_an_ad_makes_it_shown_and_not_due(self):
        banner = ad.Banner()
        banner._adopt(
            {
                "ad_id": "a",
                "click_token": "t",
                "creative": CREATIVE,
                "click_url": URL,
                "source": "gravity",
            }
        )
        assert banner.shown
        assert not banner.due()
        rows = banner.rows(100)
        assert len(rows) == 5
        assert banner.painted

    def test_a_short_frame_forces_the_plain_line(self):
        banner = ad.Banner()
        banner._adopt({"ad_id": "a", "click_token": "t", "creative": CREATIVE})
        assert len(banner.rows(100, min_columns=10_000)) == 1

    def test_the_ticket_is_taken_once_and_only_after_a_paint(self):
        banner = ad.Banner()
        banner._adopt({"ad_id": "a", "click_token": "tok", "creative": CREATIVE})
        assert banner.take_token() == ""
        banner.rows(100)
        assert banner.take_token() == "tok"
        assert banner.take_token() == ""

    def test_an_empty_slot_retries_sooner_than_a_shown_one(self):
        banner = ad.Banner(ttl=600.0)
        assert banner.due()
        banner.last_try = 0.0
        banner.fetched_at = 0.0
        assert banner.due(now=121.0)

    def test_clear_forgets_everything(self):
        banner = ad.Banner()
        banner._adopt({"ad_id": "a", "click_token": "t", "creative": CREATIVE})
        banner.rows(100)
        banner.clear()
        assert not banner.shown and banner.token == "" and not banner.painted

    def test_an_empty_slot_draws_nothing_and_says_why(self, monkeypatch):
        async def no_fill(slot, **kwargs):
            return None

        monkeypatch.setattr("ctx.ai.oauth.freepi.fetch_freepi_ad", no_fill)
        monkeypatch.setattr("ctx.ai.oauth.freepi.is_freepi_logged_in", lambda: True)
        banner = ad.Banner()
        assert asyncio.run(banner.refresh()) is False
        assert banner.rows(100) == []
        assert banner.note == "no ad available"


class TestGate:
    def test_a_freepi_model_on_a_freepi_provider_is_a_freepi_turn(self):
        assert freepi.is_freepi_turn("freepi", "particle")

    @pytest.mark.parametrize("provider", ["openai", "", None])
    def test_another_provider_is_never_a_freepi_turn(self, provider):
        assert not freepi.is_freepi_turn(provider, "particle")

    def test_a_model_freei_does_not_serve_is_not_a_freepi_turn(self):
        assert not freepi.serves_model("gpt-5.1")
        assert not freepi.is_freepi_turn("freepi", "gpt-5.1")

    def test_an_unknown_model_trusts_the_provider(self):
        # The catalogs have never seen it; the provider has already said yes.
        assert freepi.serves_model("some-unreleased-model-2099")
        assert freepi.is_freepi_turn("freepi", "some-unreleased-model-2099")

    def test_the_row_is_gated_on_the_frame(self):
        ctx = _FakeCtx()
        ad.PLUGIN.apply(ctx, {})
        ad.banner()._adopt({"ad_id": "a", "click_token": "t", "creative": CREATIVE})
        assert ad.contribute_rows(
            ext.Frame(cols=100, height=26, provider="freepi", model="particle")
        )
        assert (
            ad.contribute_rows(ext.Frame(cols=100, height=26, provider="openai", model="gpt-5.1"))
            == []
        )
        assert (
            ad.contribute_rows(ext.Frame(cols=100, height=26, provider="freepi", model="gpt-5.1"))
            == []
        )


class TestPlugin:
    def test_the_row_publishes_the_shared_banner(self):
        ctx = _FakeCtx()
        ad.PLUGIN.apply(ctx, {})
        assert ctx.services["ads"] is ad.banner()

    def test_a_painted_ad_rides_the_next_freepi_request_once(self):
        ad.PLUGIN.apply(_FakeCtx(), {})
        banner = ad.banner()
        message = {"model": "particle"}

        def headers() -> dict:
            extra, _ = asyncio.run(
                provider_hooks.prepare_request(provider="freepi", payload=dict(message))
            )
            return extra

        banner._adopt({"ad_id": "a", "click_token": "tok", "creative": CREATIVE})
        assert headers().get("x-freepi-ad-token") is None
        banner.rows(100)
        assert headers().get("x-freepi-ad-token") == "tok"
        assert headers().get("x-freepi-ad-token") is None

    def test_another_provider_never_gets_the_ticket(self):
        ad.PLUGIN.apply(_FakeCtx(), {})
        banner = ad.banner()
        banner._adopt({"ad_id": "a", "click_token": "tok", "creative": CREATIVE})
        banner.rows(100)
        extra, _ = asyncio.run(
            provider_hooks.prepare_request(provider="openai", payload={"model": "gpt"})
        )
        assert "x-freepi-ad-token" not in extra
        # The ticket is still there for the FreePi turn it belongs to.
        assert banner.take_token() == "tok"
