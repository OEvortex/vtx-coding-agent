"""The FreePi credit meter: its segments, its refresh, and when it disappears."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from ctx.code.tui import ad, credits, ext, footer, freepi


class Composition:
    """A composition with ``ctx.tui``, the way a profile stacking ``tui`` has one."""

    def __init__(self) -> None:
        self.services: dict[str, object] = {"tui": ext.TuiService()}
        self.effects: list = []

    def provide(self, key, value):
        self.services[key] = value
        return value

    def get(self, key, default=None):
        return self.services.get(key, default)

    def require(self, key):
        return self.services[key]

    def effect(self, fn):
        self.effects.append(fn)
        return fn


def _creative_payload() -> dict:
    return {
        "headline": "Ship faster with FreePi",
        "body": "Unlimited free tokens across the models you already use.",
        "cta": "Open the dashboard",
    }


def frame(**overrides) -> ext.Frame:
    facts: dict[str, Any] = {"cols": 100, "height": 26, "provider": "freepi", "model": "particle"}
    facts.update(overrides)
    return ext.Frame(**facts)


def _me(**overrides):
    me = {
        "user_id": "u",
        "handle": "h",
        "remaining_usd_today": 0.92,
        "cap_usd_today": 0.30,
        "tier": "established",
        "credit_usd": 0.0,
        "allowance_credits": 4000,
        "remaining_credits_today": 4000,
        # A day out, not a frozen literal: a past refill_at makes the meter read
        # as due and fails the tests once the calendar passes the hardcoded date.
        "refill_at": (datetime.now(UTC) + timedelta(days=1)).isoformat(),
        "lane": "standard",
    }
    me.update(overrides)
    return me


@pytest.fixture(autouse=True)
def _clean():
    ext.dispose_all()
    credits.credits().clear()
    ad.banner().clear()
    yield
    ext.dispose_all()
    credits.credits().clear()
    ad.banner().clear()


class TestSegment:
    def test_credits_with_an_allowance(self):
        meter = credits.Credits()
        meter._adopt(_me())
        assert meter.segment() == "4k/4k cr"

    def test_a_partial_day_is_shown_exactly(self):
        meter = credits.Credits()
        meter._adopt(_me(remaining_credits_today=950))
        assert meter.segment() == "950/4k cr"

    def test_credits_without_an_allowance(self):
        meter = credits.Credits()
        meter._adopt(_me(allowance_credits=None))
        assert meter.segment() == "4k cr"

    def test_a_dollar_cap_is_the_fallback(self):
        meter = credits.Credits()
        meter._adopt(
            _me(remaining_credits_today=None, allowance_credits=None, remaining_usd_today=0.18)
        )
        assert meter.segment() == "$0.18/$0.30"

    def test_the_refill_joins_the_row_inside_the_last_hour(self):
        meter = credits.Credits()
        meter._adopt(_me())
        meter.refill_at = (datetime.now(UTC) + timedelta(minutes=42)).isoformat()
        assert meter.segment().startswith("4k/4k cr \u00b7 refills ")
        assert meter.segment().endswith("m")

    def test_a_refill_further_out_stays_off_the_row(self):
        meter = credits.Credits()
        meter._adopt(_me())
        meter.refill_at = (datetime.now(UTC) + timedelta(hours=6)).isoformat()
        assert meter.segment() == "4k/4k cr"

    def test_a_refill_in_the_past_is_not_announced(self):
        meter = credits.Credits()
        meter._adopt(_me())
        meter.refill_at = (datetime.now(UTC) - timedelta(minutes=5)).isoformat()
        assert meter.segment() == "4k/4k cr"

    def test_an_unreadable_refill_is_ignored(self):
        meter = credits.Credits()
        meter._adopt(_me())
        meter.refill_at = "not a timestamp"
        assert meter.segment() == "4k/4k cr"

    def test_the_duration_is_short_and_honest(self):
        assert credits._duration(9 * 60) == "9m"
        assert credits._duration(59 * 60) == "59m"
        assert credits._duration(60 * 60) == "1h00m"
        assert credits._duration(5) == "1m"

    def test_nothing_known_draws_nothing(self):
        assert credits.Credits().segment() == ""
        assert credits.Credits().styled() == ""

    def test_styling_keeps_the_text(self):
        meter = credits.Credits()
        meter._adopt(_me())
        assert "4k/4k cr" in meter.styled()


class TestState:
    def test_an_empty_meter_is_due_immediately(self):
        assert credits.Credits().due()

    def test_a_reading_holds_for_its_ttl(self):
        meter = credits.Credits()
        meter._adopt(_me())
        assert not meter.due()
        assert meter.due(now=meter.fetched_at + credits.DEFAULT_TTL_S + 1)

    def test_an_unknown_account_backs_off(self):
        meter = credits.Credits()
        meter.last_try = 0.0
        assert meter.due(now=credits.DEFAULT_TTL_S + 1) is False
        assert meter.due(now=credits.FAIL_TTL_S + 1)

    def test_the_day_rolling_over_forces_a_fresh_read(self):
        meter = credits.Credits()
        meter._adopt(_me())
        assert not meter.due()
        meter.refill_at = (datetime.now(UTC) - timedelta(minutes=1)).isoformat()
        assert meter.due()

    def test_clear_empties_it(self):
        meter = credits.Credits()
        meter._adopt(_me())
        meter.clear()
        assert not meter.known and meter.segment() == ""

    def test_refresh_reads_me(self, monkeypatch):
        async def fake_me():
            return _me(remaining_credits_today=1234)

        monkeypatch.setattr("ctx.ai.oauth.freepi.fetch_freepi_me", fake_me)
        meter = credits.Credits()
        assert asyncio.run(meter.refresh())
        assert meter.segment() == "1.2k/4k cr"

    def test_a_failed_refresh_keeps_the_last_reading(self, monkeypatch):
        async def fake_me():
            return None

        monkeypatch.setattr("ctx.ai.oauth.freepi.fetch_freepi_me", fake_me)
        meter = credits.Credits()
        meter._adopt(_me())
        asyncio.run(meter.refresh())
        assert meter.segment() == "4k/4k cr"
        assert meter.note == "no credit reading"


class TestRow:
    def test_the_row_publishes_the_shared_meter(self):
        ctx = Composition()
        credits.PLUGIN.apply(ctx, {})
        assert ctx.services["credits"] is credits.credits()


class TestStatusline:
    def test_the_segment_joins_the_hint_row(self):
        row = footer.hint_row(
            cols=100,
            permission="auto",
            model="particle",
            effort="high",
            context_used=0,
            context_total=None,
            workspace="/tmp/project",
            extra=["4k/4k cr"],
        )
        assert "4k/4k cr" in row
        assert row.index("particle") < row.index("4k/4k cr")

    def test_an_empty_extra_costs_no_separator(self):
        base = footer.hint_row(
            cols=100,
            permission="",
            model="particle",
            effort="",
            context_used=0,
            context_total=None,
            workspace="/tmp/project",
        )
        padded = footer.hint_row(
            cols=100,
            permission="",
            model="particle",
            effort="",
            context_used=0,
            context_total=None,
            workspace="/tmp/project",
            extra=["", ""],
        )
        assert padded == base


class TestProviderGates:
    def _compose(self) -> Composition:
        ctx = Composition()
        ad.PLUGIN.apply(ctx, {})
        credits.PLUGIN.apply(ctx, {})
        credits.credits()._adopt(_me())
        ad.banner()._adopt({"ad_id": "a", "click_token": "t", "creative": _creative_payload()})
        return ctx

    def test_a_freepi_model_shows_the_card_and_the_meter(self):
        self._compose()
        facts = frame()
        assert len(ext.frame_rows(facts)) == 5
        assert ext.status_segments(facts) == ["4k/4k cr"]

    def test_another_provider_shows_neither(self):
        self._compose()
        facts = frame(provider="openai", model="gpt-5.1")
        assert ext.frame_rows(facts) == []
        assert ext.status_segments(facts) == []

    def test_a_model_freei_does_not_serve_shows_neither(self):
        self._compose()
        facts = frame(provider="freepi", model="gpt-5.1")
        assert not freepi.serves_model("gpt-5.1")
        assert ext.frame_rows(facts) == []
        assert ext.status_segments(facts) == []

    def test_the_ticker_clears_both_off_a_freepi_turn(self):
        self._compose()
        ext.tick(frame(provider="openai", model="gpt-5.1"))
        assert not ad.banner().shown
        assert not credits.credits().known

    def test_the_ticker_keeps_both_on_a_freepi_turn(self):
        self._compose()
        ext.tick(frame())
        assert ad.banner().shown
        assert credits.credits().known

    def test_unmounting_the_rows_takes_the_panel_with_it(self):
        ctx = self._compose()
        assert ext.frame_rows(frame())
        for dispose in reversed(ctx.effects):
            dispose()
        assert ext.frame_rows(frame()) == []
        assert ext.status_segments(frame()) == []
