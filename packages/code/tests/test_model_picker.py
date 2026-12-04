"""The /model picker's pending effort edits (kind=="model")."""

import asyncio
from dataclasses import dataclass
from typing import Any, cast

import pytest
from ctx.ai.models import ApiType, Model
from ctx.code.app import VxApp, _graft_commands
from ctx.code.commands import CommandsMixin
from ctx.code.tui import blocks, footer


@dataclass
class StubBlock(blocks.Block):
    kind: str = "assistant"
    text: str = "x"

    def rows(self, width: int) -> list[str]:
        return [self.text]


class StubTerminal:
    _fd = -1

    def __init__(self) -> None:
        self.writes: list[str] = []

    def size(self) -> tuple[int, int]:
        return 24, 80

    def write(self, data: str) -> None:
        self.writes.append(data)

    def enter(self) -> None:
        pass

    def exit(self) -> None:
        pass


def make_app() -> VxApp:
    # Slash-command mixins graft onto VxApp on the first "/" in production;
    # tests open the picker directly, so graft up front.
    _graft_commands(VxApp, CommandsMixin)
    app = VxApp(cwd="/tmp", terminal=cast(Any, StubTerminal()))
    app._ready = asyncio.Event()
    app._ready.set()
    app._draw = lambda *args, **kwargs: None
    return app


def _model(**kwargs: Any) -> Model:
    base = {
        "id": "claude-x",
        "provider": "anthropic",
        "api": ApiType("anthropic"),
        "base_url": "",
        "max_tokens": None,
        "supports_images": False,
        "supports_thinking": True,
        # minimal is explicitly unsupported; off maps to a real "none" effort.
        "thinking_level_map": {
            "off": "none",
            "minimal": None,
            "low": "low",
            "medium": "medium",
            "high": "high",
        },
    }
    return Model(**cast(Any, {**base, **kwargs}))


def _menu(app: VxApp, model: Model) -> None:
    item = footer.MenuItem(
        "claude-x", "anthropic · thinking · 200k ctx", "anthropic · 200k", "anthropic::claude-x"
    )
    app._menu = {
        "kind": "model",
        "items": [item],
        "selected": 0,
        "noun": "Models",
        "type_hint": False,
        "variants": footer.MODEL_HINT_VARIANTS,
        "filterable": False,
        "query": "",
        "on_select": None,
        "models": {item.value: model},
        "efforts": {},
    }


def test_effort_key_cycles_and_wraps():
    app = make_app()
    _menu(app, _model())
    assert app._menu is not None
    # No runtime: the base level falls back to the first offered level ("none").
    assert app._model_effort_key(1)
    assert app._menu["efforts"]["anthropic::claude-x"] == "low"
    assert app._model_effort_key(1)
    assert app._menu["efforts"]["anthropic::claude-x"] == "medium"
    assert app._model_effort_key(-1)
    assert app._menu["efforts"]["anthropic::claude-x"] == "low"
    assert app._model_effort_key(-1)
    assert app._menu["efforts"]["anthropic::claude-x"] == "none"


def test_effort_key_ignores_non_thinking_models():
    app = make_app()
    _menu(app, _model(supports_thinking=False, thinking_level_map=None))
    assert app._menu is not None
    assert not app._model_effort_key(1)
    assert app._menu["efforts"] == {}


def test_effort_state_prefers_pending_edit():
    app = make_app()
    _menu(app, _model())
    assert app._menu is not None
    app._menu["efforts"]["anthropic::claude-x"] = "high"
    item = app._menu["items"][0]
    levels, current = app._model_effort_state(app._menu, item)
    assert levels == ["none", "low", "medium", "high"]
    assert current == "high"


def test_menu_choose_stashes_pending_effort():
    app = make_app()
    _menu(app, _model())
    assert app._menu is not None
    app._menu["efforts"]["anthropic::claude-x"] = "medium"
    picked: list[str] = []
    app._menu["on_select"] = lambda item: picked.append(item.value or "")
    app._menu_key("enter")
    assert app._pending_model_effort == "medium"
    assert picked == ["anthropic::claude-x"]
    assert app._menu is None


def test_other_menu_kinds_unaffected_by_arrow_keys():
    app = make_app()
    item = footer.MenuItem("x", "", "", "x")
    app._menu = {
        "kind": "choice",
        "items": [item],
        "selected": 0,
        "noun": "Commands",
        "type_hint": False,
        "variants": (),
        "filterable": False,
        "query": "",
        "on_select": None,
    }
    # right confirms a plain choice menu exactly as before.
    picked: list[str] = []
    app._menu["on_select"] = lambda i: picked.append(i.value or "")
    app._menu_key("right")
    assert picked == ["x"]


def test_menu_key_arrows_cycle_and_keep_the_picker_open():
    app = make_app()
    _menu(app, _model())
    app._menu_key("right")
    assert app._menu is not None
    assert app._menu["efforts"]["anthropic::claude-x"] == "low"
    app._menu_key("left")
    assert app._menu is not None
    assert app._menu["efforts"]["anthropic::claude-x"] == "none"


def test_menu_key_left_still_closes_a_model_without_levels():
    app = make_app()
    _menu(app, _model(supports_thinking=False, thinking_level_map=None))
    app._menu_key("left")
    assert app._menu is None


def test_pick_applies_the_pending_effort_after_the_switch(monkeypatch):
    app = make_app()
    calls: list[str] = []

    class Runtime:
        model = "claude-x"
        model_provider = "anthropic"

        def set_thinking_level(self, level: str) -> None:
            calls.append(level)

    app.runtime = cast(Any, Runtime())
    model = _model()
    monkeypatch.setattr(
        "ctx.code.commands.models.get_model", lambda model_id, provider=None: model
    )
    app._select_model = lambda model: calls.append("switch")  # type: ignore[method-assign]
    app._pending_model_effort = "high"
    app._on_model_pick(footer.MenuItem("claude-x", "", "", "anthropic::claude-x"))
    assert calls == ["switch", "high"]


def _fake_limits(monkeypatch, levels_map):
    """Answer the picker's limits lookup without touching the store."""
    import threading

    from ctx.ai.context_length import TokenLimits
    from ctx.code.commands import models as model_commands

    asked: list[tuple[str, str | None]] = []

    def fake_get_limits(model, provider=None, *, fuzzy=True):
        asked.append((model, provider))
        return TokenLimits(
            context=200_000, output=8_192, supports_reasoning=True, thinking_level_map=levels_map
        )

    monkeypatch.setattr(model_commands.context_length_manager, "get_limits", fake_get_limits)
    ready = threading.Event()
    ready.set()
    monkeypatch.setattr(model_commands, "_LIMITS_READY", ready)
    monkeypatch.setattr(model_commands, "_LIMITS_THREAD", object())  # never spawn the loader
    return asked


def test_a_names_only_entry_is_resolved_from_the_limits_table(monkeypatch):
    # The picker lists the catalog names-only, so entries from providers that were
    # never fetched carry no effort map: the levels come from the limits table.
    app = make_app()
    _menu(app, _model(thinking_level_map=None))
    assert app._menu is not None
    asked = _fake_limits(
        monkeypatch, {"off": "none", "low": "low", "medium": "medium", "high": "high"}
    )
    assert app._model_effort_key(1)
    assert asked == [("claude-x", "anthropic")]
    levels, current = app._model_effort_state(app._menu, app._menu["items"][0])
    assert len(levels) >= 2 and current in levels


def test_the_limits_lookup_happens_once_per_model(monkeypatch):
    app = make_app()
    _menu(app, _model(thinking_level_map=None))
    assert app._menu is not None
    asked = _fake_limits(
        monkeypatch, {"off": "none", "low": "low", "medium": "medium", "high": "high"}
    )
    item = app._menu["items"][0]
    app._model_effort_state(app._menu, item)
    app._model_effort_state(app._menu, item)
    app._model_effort_key(1)
    assert asked == [("claude-x", "anthropic")]


def test_a_row_drawn_before_the_tables_land_is_not_memoized(monkeypatch):
    import threading

    from ctx.code.commands import models as model_commands

    app = make_app()
    _menu(app, _model(thinking_level_map=None))
    assert app._menu is not None
    _fake_limits(monkeypatch, {"low": "low", "high": "high"})
    monkeypatch.setattr(model_commands, "_LIMITS_READY", threading.Event())  # still loading
    levels, current = app._model_effort_state(app._menu, app._menu["items"][0])
    # Nothing to draw yet, and nothing remembered: the answer arrives next frame.
    assert levels == [] and current is None
    assert app._menu["level_cache"] == {}


# -- the "no models configured" dead end ---------------------------------


def _quiet(app, monkeypatch):
    """Capture the messages a command would show instead of drawing them."""
    seen: dict[str, list[str]] = {"fail": [], "ok": [], "notice": [], "report": []}
    for kind in seen:
        monkeypatch.setattr(
            app, f"_{kind}", lambda body, *a, _k=kind, **kw: seen[_k].append(str(body))
        )
    return seen


def test_an_empty_scope_names_the_filter_instead_of_the_cache(monkeypatch):
    from ctx.code.commands import models as model_commands
    from ctx.core.config import set_model_provider_filter

    app = make_app()
    # A fetch-only provider that has never been refreshed: an empty scope, not
    # an empty catalog.
    monkeypatch.setattr(model_commands, "get_catalog_models_for", lambda slug, enrich=False: [])
    set_model_provider_filter("moonshot")
    try:
        seen = _quiet(app, monkeypatch)
        app._handle_model_command("")
        assert app._menu is None
        assert seen["fail"] and "moonshot" in seen["fail"][0]
        assert "/provider" in seen["fail"][0]
        assert "cache is empty" not in seen["fail"][0]
    finally:
        set_model_provider_filter("")


def test_hiding_every_model_is_named_as_such(monkeypatch):
    from ctx.code.commands import models as model_commands

    app = make_app()
    monkeypatch.setattr(
        model_commands, "_parse_hidden_entries", lambda entries: ({"anthropic", "openai"}, set())
    )
    monkeypatch.setattr(
        model_commands,
        "get_all_models",
        lambda enrich=True: [_model(provider="anthropic"), _model(provider="openai")],
    )
    monkeypatch.setattr(
        model_commands,
        "get_catalog_models_for",
        lambda slug, enrich=False: [_model(provider="anthropic"), _model(provider="openai")],
    )
    seen = _quiet(app, monkeypatch)
    app._handle_model_command("")
    assert app._menu is None
    assert "hidden" in seen["fail"][0]


@pytest.mark.asyncio
async def test_a_refresh_that_fills_nothing_for_the_filter_says_so(monkeypatch):
    from ctx.code.commands import models as model_commands
    from ctx.core.config import set_model_provider_filter

    app = make_app()
    monkeypatch.setattr(model_commands, "DYNAMIC_PROVIDERS", {"kilo": object()})
    monkeypatch.setattr(model_commands, "refresh_all_providers", lambda: {})
    monkeypatch.setattr("ctx.ai.model_fetcher.refresh_all_provider_models", lambda slugs=None: {})
    set_model_provider_filter("moonshot")
    try:
        seen = _quiet(app, monkeypatch)
        await app._refresh_dynamic_models(None)
        assert any("moonshot" in body and "/provider" in body for body in seen["fail"])
    finally:
        set_model_provider_filter("")


def test_a_thinking_model_without_a_ladder_is_marked_fixed(monkeypatch):

    app = make_app()
    # The provider says the model thinks; nobody publishes an effort map for it.
    _menu(app, _model(thinking_level_map=None))
    assert app._menu is not None
    _fake_limits(monkeypatch, None)
    item = app._menu["items"][0]
    assert app._model_effort_state(app._menu, item) == ([], None)
    assert app._model_effort_note(app._menu, item) == "fixed"


def test_a_model_with_a_ladder_needs_no_note(monkeypatch):
    import threading

    from ctx.code.commands import models as model_commands

    app = make_app()
    _menu(app, _model())  # the fixture carries a real map
    assert app._menu is not None
    monkeypatch.setattr(model_commands, "_LIMITS_READY", threading.Event())
    item = app._menu["items"][0]
    assert app._model_effort_note(app._menu, item) == ""


def test_a_model_without_a_thinking_surface_needs_no_note(monkeypatch):
    app = make_app()
    _menu(app, _model(supports_thinking=False, thinking_level_map=None))
    assert app._menu is not None
    item = app._menu["items"][0]
    assert app._model_effort_note(app._menu, item) == ""
