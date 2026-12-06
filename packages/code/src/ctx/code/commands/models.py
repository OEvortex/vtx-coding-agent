"""``/model`` and ``/provider`` — the catalog surface, ported from ctx-code.

Differences from ctx-code are in the widget only: vx has one picker with a
right-hand metadata column, so the provider goes there and the recent models
keep their ``↻`` prefix in the label.
"""

from __future__ import annotations

import asyncio
import logging
import threading
from contextlib import suppress
from typing import Any

from ctx.ai import (
    DYNAMIC_PROVIDERS,
    Model,
    get_all_models,
    get_dynamic_provider,
    list_providers,
    refresh_all_providers,
    refresh_provider,
)
from ctx.ai.context_length import context_length_manager, safe_max_output_tokens
from ctx.ai.dynamic_models import find_dynamic_model
from ctx.ai.models import get_model
from ctx.ai.provider_catalog import get as get_provider_info
from ctx.ai.provider_catalog import get_catalog_models_for, provider_api_type
from ctx.ai.thinking import (
    ANTHROPIC_MESSAGES,
    OPENAI_COMPLETIONS,
    OPENAI_RESPONSES,
    THINKING_LEVELS,
    clamp_thinking_level,
    resolve_thinking_levels,
)
from ctx.code.commands.base import CommandSupport
from ctx.code.tui import footer
from ctx.core.config import get_config, get_recent_models, set_model_provider_filter

logger = logging.getLogger(__name__)

#: The "clear the filter" row in the provider picker.
ALL_PROVIDERS = "__all__"

#: ApiType value -> reasoning wire style, for per-model effort levels in the
#: picker. DEVIN and unknown transports get None (budget levels stay unsent).
_API_REASONING_STYLE = {
    "openai-sdk": OPENAI_COMPLETIONS,
    "openai-responses": OPENAI_RESPONSES,
    "anthropic": ANTHROPIC_MESSAGES,
}


def _levels_from_map(thinking_level_map: dict[str, str | None] | None, api: Any) -> list[str]:
    """The levels an effort map addresses over one API family.

    Same rule the runtime's ``effective_thinking_levels`` applies, minus the
    live provider instance: catalog map intersected with the transport's effort
    enum for the model's API family. ``rt.set_thinking_level`` clamps again
    against the real provider on apply, so an over-offer degrades to a clamp,
    never a bad wire value. ``["default"]``-only models return a single level
    and get no effort UI.
    """
    style = _API_REASONING_STYLE.get(getattr(api, "value", ""))
    try:
        return resolve_thinking_levels(
            reasoning=True,
            thinking_level_map=thinking_level_map,
            provider_levels=THINKING_LEVELS,
            style=style,
        )
    except Exception:  # noqa: BLE001
        return []


def _thinking_levels_for(model: Model) -> list[str]:
    """The cyclable levels a catalog entry advertises, or ``[]`` without one."""
    if not model.supports_thinking:
        return []
    return _levels_from_map(model.thinking_level_map, model.api)


#: How long a key press may wait for the models.dev tables (see ``_warm_limits``).
_LIMITS_WAIT_SECONDS = 2.0
_LIMITS_READY = threading.Event()
_LIMITS_THREAD: threading.Thread | None = None


def _warm_limits() -> None:
    """Load the models.dev limit tables in the background, once per process.

    The picker's effort cluster needs one per-model lookup, and the first of
    those would otherwise rebuild the whole table (~0.6 s: 9.8k rows out of
    SQLite, then the effort maps) on the frame that draws it. Opening the picker
    is the natural place to pay that, off the input path.
    """
    global _LIMITS_THREAD
    if _LIMITS_THREAD is not None:
        return

    def _load() -> None:
        with suppress(Exception):
            context_length_manager.ensure_loaded()
        _LIMITS_READY.set()

    _LIMITS_THREAD = threading.Thread(target=_load, name="vx-limits", daemon=True)
    _LIMITS_THREAD.start()


def _parse_hidden_entries(entries: list[str]) -> tuple[set[str], set[tuple[str, str]]]:
    """Split hidden-model entries into provider names and (provider, model) pairs."""
    hidden_providers: set[str] = set()
    hidden_combos: set[tuple[str, str]] = set()
    for entry in entries:
        if ":" in entry:
            provider, _, model_id = entry.partition(":")
            provider, model_id = provider.strip(), model_id.strip()
            if provider and model_id:
                hidden_combos.add((provider, model_id))
        else:
            entry = entry.strip()
            if entry:
                hidden_providers.add(entry)
    return hidden_providers, hidden_combos


def _is_model_hidden(
    model: Model, hidden_providers: set[str], hidden_combos: set[tuple[str, str]]
) -> bool:
    return model.provider in hidden_providers or (model.provider, model.id) in hidden_combos


class ModelCommands(CommandSupport):
    # -- /model ----------------------------------------------------------

    def _handle_model_command(self, args: str) -> None:
        stripped = args.strip()
        if stripped.startswith("refresh"):
            provider = stripped[len("refresh") :].strip() or None
            self._spawn(self._refresh_dynamic_models(provider))
            return
        if stripped:
            self._select_model_by_name(stripped)
            return
        self._open_model_menu()

    def _visible_models(self) -> tuple[list[Model] | None, str]:
        """The picker's catalog and, when it came up empty, why.

        The second value is ``""`` for a usable list, ``filter:<slug>`` when the
        active provider filter has nothing cached, or ``hidden`` when the hidden
        list removed everything. An empty *scope* is not an empty catalog: a
        provider that is only ever fetched has no models until a refresh lands,
        and saying "the cache is empty" there sends the reader to the wrong fix.
        """
        try:
            hidden_providers, hidden_combos = _parse_hidden_entries(
                list(get_config().ui.hidden_models)
            )
            filter_slug = get_config().ui.model_provider_filter
            # A scoped picker reads one provider out of the catalog store: the
            # full list is ~6.4k models and takes seconds to materialise, and
            # everything outside the filter would be thrown away anyway. Names
            # only — the chosen model's limits are resolved on selection.
            scoped = get_catalog_models_for(filter_slug, enrich=False) if filter_slug else None
            if filter_slug and not scoped:
                return [], f"filter:{filter_slug}"
            models = scoped if scoped is not None else list(get_all_models(enrich=False))
        except Exception as exc:  # noqa: BLE001
            self._fail(f"failed to load model catalog: {exc}", topic="model")
            return None, ""
        if hidden_providers or hidden_combos or any(m.hidden for m in models):
            current_id = getattr(self.runtime, "model", None)
            current_provider = getattr(self.runtime, "model_provider", None)
            models = [
                m
                for m in models
                if (not m.hidden and not _is_model_hidden(m, hidden_providers, hidden_combos))
                or (m.id == current_id and m.provider == current_provider)
            ]
            if not models:
                return models, "hidden"
        return models, ""

    def _open_model_menu(self) -> None:
        models, empty = self._visible_models()
        if models is None:
            return
        if empty.startswith("filter:"):
            self._no_models_for_filter(empty.split(":", 1)[1])
            return
        if empty == "hidden":
            self._fail(
                "every model is hidden — ui.hidden_models in /settings hides the whole "
                "catalog. Clear entries (provider or provider:model) to see them again.",
                topic="model",
            )
            return
        if not models:
            self._fail(
                "no models configured — the cache is empty. run /model refresh to fetch "
                "the catalog (or /model refresh <provider> for one provider).",
                topic="model",
            )
            return

        filter_slug = get_config().ui.model_provider_filter
        current_id = getattr(self.runtime, "model", "")
        current_provider = getattr(self.runtime, "model_provider", None)

        recent_pairs = get_recent_models()[:5]
        by_pair = {(m.provider, m.id): m for m in models}

        rows: list[footer.MenuItem] = []
        row_models: list[Model] = []
        seen: set[tuple[str, str]] = set()
        # Recent models are resolved one at a time: a scoped picker does not
        # hold other providers' catalogs, and a recent model from another
        # provider is still one keystroke away.
        recent_models: list[Model] = []
        for pair in recent_pairs:
            model = by_pair.get(pair) or get_model(pair[1], pair[0])
            if model is None:
                model = find_dynamic_model(pair[1], pair[0])
            if model is not None:
                recent_models.append(model)
        for model in recent_models:
            seen.add((model.provider, model.id))
            rows.append(self._model_item(model, current_id, current_provider, recent=True))
            row_models.append(model)

        others = [m for m in models if (m.provider, m.id) not in seen]
        if filter_slug:
            others = [m for m in others if m.provider == filter_slug]
            if not others and not rows:
                self._no_models_for_filter(filter_slug)
                return
        others.sort(key=lambda m: (m.provider, m.id))

        for model in others:
            rows.append(self._model_item(model, current_id, current_provider))
            row_models.append(model)
        if not rows:
            self._fail(
                "no models configured — the cache is empty. run /model refresh to fetch "
                "the catalog.",
                topic="model",
            )
            return

        index = next(
            (i for i, row in enumerate(rows) if row.value == f"{current_provider}::{current_id}"),
            0,
        )
        self._open_menu(
            rows,
            noun="Models",
            on_select=self._on_model_pick,
            variants=footer.MODEL_HINT_VARIANTS,
            selected=index,
            filterable=True,
            kind="model",
        )
        if self._menu is not None:
            # ←/→ effort cycling needs the Model behind each row (levels come
            # from its thinking_level_map) and a per-model pending override.
            self._menu["models"] = {
                item.value: model for item, model in zip(rows, row_models, strict=True)
            }
            self._menu["efforts"] = {}
            # The effort column needs the limits table; load it while the human
            # reads the list instead of on the frame that first draws a cluster.
            _warm_limits()

    def _no_models_for_filter(self, filter_slug: str) -> None:
        info = get_provider_info(filter_slug)
        if info is not None and info.fetch_models:
            self._fail(
                f"no cached models for provider '{filter_slug}'. run "
                f"/model refresh {filter_slug} to fetch, or /provider to clear the filter.",
                topic="model",
            )
        else:
            self._fail(
                f"no models for provider '{filter_slug}' (filter active). "
                "clear the filter with /provider to see every provider.",
                topic="model",
            )

    def _model_item(
        self, model: Model, current_id: str, current_provider: str | None, *, recent: bool = False
    ) -> footer.MenuItem:
        """One picker row: name, then provider, an eye when it sees images, limits."""
        is_current = model.id == current_id and model.provider == current_provider
        free_suffix = " (free)" if getattr(model, "is_free", False) else ""
        prefix = "↻ " if recent else ""
        label = f"{prefix}{model.id}{free_suffix}{' ✓' if is_current else ''}"
        facts = [model.provider]
        if model.supports_images:
            # An eye, not the word: the column is a legend, and a model without
            # image input needs no mark at all.
            facts.append("◉")
        if model.context_window:
            facts.append(f"{model.context_window // 1000}k")
        # The model panel's detail line: the same facts in words, since vx
        # models carry no pricing to show like prime-agent's picker does.
        detail_facts = [model.provider]
        if model.supports_images:
            detail_facts.append("vision")
        if model.supports_thinking:
            detail_facts.append("thinking")
        if getattr(model, "is_free", False):
            detail_facts.append("free")
        if model.context_window:
            detail_facts.append(f"{model.context_window // 1000}k ctx")
        return footer.MenuItem(
            label=label,
            detail=" · ".join(detail_facts),
            metadata=" · ".join(facts),
            value=f"{model.provider}::{model.id}",
        )

    def _picker_levels(
        self, menu: dict, value: str, model: Model, *, wait: bool = False
    ) -> list[str]:
        """The levels one row can cycle, resolved on demand.

        The picker lists the catalog names-only (a few thousand entries), and a
        provider whose models were never fetched carries no per-model effort map
        in that list -- so most of the catalog would offer no effort at all. The
        limits table has the map, and reading it is one dict lookup once the
        tables are loaded, so the row under the cursor asks it.

        A row drawn before the tables land answers from the list alone and is not
        memoized, so it fills in a frame later; a key press may wait for them
        (``wait``), because the arrow has nothing to do until it knows the levels.
        """
        cache = menu.setdefault("level_cache", {})
        if value in cache:
            return cache[value]
        levels = _thinking_levels_for(model)
        if len(levels) < 2 and not model.thinking_level_map and model.supports_thinking:
            _warm_limits()
            if not _LIMITS_READY.is_set() and wait:
                _LIMITS_READY.wait(_LIMITS_WAIT_SECONDS)
            if _LIMITS_READY.is_set():
                limits = context_length_manager.get_limits(
                    model.id, provider=model.provider or None
                )
                if limits.thinking_level_map:
                    levels = _levels_from_map(limits.thinking_level_map, model.api)
        if _LIMITS_READY.is_set() or len(levels) >= 2 or model.thinking_level_map:
            # Only a resolved answer is worth remembering: one built while the
            # tables were still loading would hide the effort for good.
            cache[value] = levels
        return levels

    def _model_effort_state(
        self, menu: dict, item: footer.MenuItem, *, wait: bool = False
    ) -> tuple[list[str], str | None]:
        """(cyclable levels, level to display) for the picker's selected row.

        The displayed level is the pending ←/→ edit when there is one, else the
        runtime's current level clamped into what this model can express —
        the same reconciliation ``switch_model`` performs on selection.
        """
        value = item.value or ""
        model = (menu.get("models") or {}).get(value)
        if model is None:
            return [], None
        levels = self._picker_levels(menu, value, model, wait=wait)
        if len(levels) < 2:
            return [], None
        current = (menu.get("efforts") or {}).get(value)
        if current is None:
            rt = self.runtime
            base = getattr(rt, "thinking_level", None) if rt is not None else None
            current = clamp_thinking_level(base, levels) if base else levels[0]
        return levels, current

    def _model_effort_note(self, menu: dict, item: footer.MenuItem) -> str:
        """Why a row has no effort cluster, when the answer is "not advertised".

        ``deepai`` is the shipped example: its listing says a model thinks, but
        neither it nor models.dev publishes the per-model effort map, so there is
        no rung to cycle and nothing to send. An empty cell there reads as a
        broken arrow, so the picker says which it is.
        """
        value = item.value or ""
        model = (menu.get("models") or {}).get(value)
        if model is None or not model.supports_thinking:
            return ""
        return "" if len(self._picker_levels(menu, value, model)) >= 2 else "fixed"

    def _model_effort_key(self, step: int) -> bool:
        """←/→ (or ctrl+b/ctrl+f) on the model picker: pending effort ±1.

        Returns False when the highlighted model has no cyclable levels, so the
        caller can fall through to the picker's normal key handling.
        """
        menu = self._menu
        if menu is None or menu.get("kind") != "model":
            return False
        view = self._menu_view()
        if not view:
            return False
        item = view[max(0, min(int(menu["selected"]), len(view) - 1))]
        levels, current = self._model_effort_state(menu, item, wait=True)
        if not levels or current is None:
            return False
        value = item.value or ""
        index = levels.index(current) if current in levels else 0
        menu.setdefault("efforts", {})[value] = levels[(index + step) % len(levels)]
        self._draw()
        return True

    def _on_model_pick(self, item: footer.MenuItem) -> None:
        # A pending ←/→ effort edit was stashed by _menu_choose before the menu
        # closed; apply it after the switch, like prime-agent's set_model then
        # set_thinking_level. set_thinking_level persists via set_last_selected.
        pending_level = getattr(self, "_pending_model_effort", None)
        self._pending_model_effort = None
        provider, _, model_id = (item.value or "").partition("::")
        if not provider or not model_id:
            return
        model = get_model(model_id, provider) or find_dynamic_model(model_id, provider)
        if model is None:
            self._fail(f"model not found: {provider}::{model_id}", topic="model")
            return
        self._select_model(model)
        rt = self.runtime
        if (
            pending_level
            and rt is not None
            and rt.model == model.id
            and rt.model_provider == model.provider
        ):
            rt.set_thinking_level(pending_level)

    def _select_model_by_name(self, spec: str) -> None:
        """Select by ``model``, ``provider::model``, or build an ad-hoc model."""
        provider: str | None = None
        model_id = spec
        if "::" in spec:
            candidate, rest = spec.split("::", 1)
            if rest and (
                get_provider_info(candidate) is not None
                or get_dynamic_provider(candidate) is not None
            ):
                provider = candidate
                model_id = rest

        model = get_model(model_id, provider)
        if model is None and provider is not None:
            model = find_dynamic_model(model_id, provider)
        if model is None and provider is None:
            current_provider = getattr(self.runtime, "model_provider", None)
            model = get_model(spec, current_provider) or find_dynamic_model(spec, current_provider)
            if model is None:
                model = get_model(spec, None) or find_dynamic_model(spec, None)

        if model is None:
            if provider is None:
                self._fail(
                    f"unknown model: {spec}. use provider::model for an uncataloged model "
                    "(for example /model respan::gemini-4-carbon:free).",
                    topic="model",
                )
                return
            model = self._build_adhoc_model(provider, model_id)
            if model is None:
                self._fail(
                    f"unknown provider: {provider}. cannot select an uncataloged model.",
                    topic="model",
                )
                return
        self._select_model(model)

    @staticmethod
    def _build_adhoc_model(provider_slug: str, model_id: str) -> Model | None:
        info = get_provider_info(provider_slug)
        if info is not None:
            context_window = 128_000
            return Model(
                id=model_id,
                provider=provider_slug,
                api=provider_api_type(info),
                base_url=info.base_url or "",
                max_tokens=info.max_tokens or safe_max_output_tokens(context_window),
                supports_images=bool(info.supports_vision),
                supports_thinking=bool(info.supports_thinking),
                context_window=context_window,
                supports_tools=bool(info.supports_tools),
            )
        dyn = get_dynamic_provider(provider_slug)
        if dyn is None:
            return None
        context_window = 128_000
        return Model(
            id=model_id,
            provider=provider_slug,
            api=dyn.api,
            base_url=dyn.base_url,
            max_tokens=safe_max_output_tokens(context_window),
            supports_images=False,
            supports_thinking=False,
            context_window=context_window,
            supports_tools=True,
        )

    def _select_model(self, model: Model) -> None:
        rt = self.runtime
        if rt is None:
            return
        try:
            rt.switch_model(model)
        except ValueError as exc:
            self._fail(str(exc), topic="model")
            return
        self._context_total = model.context_window  # type: ignore[attr-defined]
        try:
            from ctx.core.config import set_last_selected

            set_last_selected(
                model.id,
                model.provider,
                getattr(rt, "thinking_level", None),
                getattr(rt, "agent_name", None),
            )
        except Exception:  # noqa: BLE001
            logger.debug("persist last-selected model failed", exc_info=True)
        self._ok(f"model changed to {model.id} ({model.provider})", topic="model")
        self._refresh_stats(force=True)

    async def _refresh_dynamic_models(self, provider: str | None) -> None:
        from ctx.ai.model_fetcher import refresh_provider_models as refresh_legacy
        from ctx.ai.provider_catalog import list_providers as list_catalog_providers

        if provider is not None:
            is_dynamic = get_dynamic_provider(provider) is not None
            info = get_provider_info(provider)
            is_legacy = bool(info and info.fetch_models)
            if not is_dynamic and not is_legacy:
                legacy = [
                    p.slug
                    for p in list_catalog_providers()
                    if (info := get_provider_info(p.slug)) is not None and info.fetch_models
                ]
                valid = sorted(set(DYNAMIC_PROVIDERS) | set(legacy))
                self._fail(f"unknown provider: {provider}. providers: {', '.join(valid)}")
                return
            self._notice(f"refreshing {provider}…", topic="model")
        else:
            if not DYNAMIC_PROVIDERS:
                self._fail("no providers to refresh", topic="model")
                return
            self._notice(f"refreshing all {len(DYNAMIC_PROVIDERS)} providers…", topic="model")

        def _run() -> dict[str, int | str]:
            if provider is not None:
                best = 0
                last_err: str | None = None
                if is_dynamic:
                    try:
                        best = max(best, int(refresh_provider(provider)))
                    except Exception as exc:  # noqa: BLE001
                        last_err = str(exc)
                if is_legacy:
                    try:
                        best = max(best, int(refresh_legacy(provider)))
                    except Exception as exc:  # noqa: BLE001
                        last_err = str(exc)
                if best == 0 and last_err:
                    return {provider: -1, "_error": last_err}
                return {provider: best}

            try:
                dyn = dict(refresh_all_providers())
            except Exception as exc:  # noqa: BLE001
                dyn = {"_error": str(exc)}
            try:
                from ctx.ai.model_fetcher import refresh_all_provider_models

                dynamic_slugs = set(DYNAMIC_PROVIDERS.keys())
                legacy_only = [
                    p.slug
                    for p in list_catalog_providers()
                    if p.fetch_models and p.slug not in dynamic_slugs
                ]
                legacy = dict(refresh_all_provider_models(legacy_only)) if legacy_only else {}
            except Exception:  # noqa: BLE001
                legacy = {}
            merged: dict[str, int | str] = {}
            for key, value in dyn.items():
                if key == "_error":
                    continue
                legacy_value = int(legacy.get(key, 0)) if isinstance(legacy.get(key), int) else 0
                merged[key] = max(int(value) if isinstance(value, int) else 0, legacy_value)
            for key, value in legacy.items():
                merged.setdefault(key, value)
            if "_error" in dyn:
                merged["_error"] = dyn["_error"]
            return merged

        try:
            result = await asyncio.to_thread(_run)
        except Exception as exc:  # noqa: BLE001
            self._fail(f"refresh failed: {exc}", topic="model")
            return

        error = result.pop("_error", None)
        if error:
            self._fail(f"refresh failed: {error}", topic="model")
            return
        # A refresh does not touch the provider filter, so a filter pointing at a
        # provider that answered with nothing leaves /model empty however often
        # it is refreshed. Say which filter is doing it, and how to clear it.
        filtered = get_config().ui.model_provider_filter
        info = get_provider_info(filtered) if filtered else None
        filter_empty = bool(
            filtered and info is not None and info.fetch_models and not result.get(filtered)
        )
        if not result:
            self._ok("refresh complete (no providers returned models)", topic="model")
        else:
            rows = [(str(name), f"{count} models") for name, count in sorted(result.items())]
            self._report("Model catalog refreshed", [(f"{len(rows)} providers", rows)])
        if filter_empty:
            self._fail(
                f"provider '{filtered}' still returned no models, so /model stays empty. "
                "/provider clears the filter and shows every provider.",
                topic="model",
            )

    # -- /provider -------------------------------------------------------

    def _handle_provider_command(self, args: str) -> None:
        providers = list_providers()
        if not providers:
            self._fail("no providers configured", topic="provider")
            return
        if args.strip().lower() in ("reset", "all", "clear"):
            self._set_provider_filter("")
            return

        active = get_config().ui.model_provider_filter
        items = [
            footer.MenuItem(
                label="All providers ✓" if not active else "All providers",
                detail=(
                    "currently showing every provider in /model"
                    if not active
                    else "show every provider in /model"
                ),
                value=ALL_PROVIDERS,
            )
        ]
        for provider in providers:
            enabled = bool(active) and provider.slug == active
            items.append(
                footer.MenuItem(
                    label=f"{provider.slug} ✓" if enabled else provider.slug,
                    detail=provider.display_name,
                    metadata="filter active" if enabled else "",
                    value=provider.slug,
                )
            )
        index = next((i for i, item in enumerate(items) if item.value == active), 0)
        self._open_menu(
            items,
            noun="Providers",
            on_select=lambda item: self._set_provider_filter(
                "" if item.value == ALL_PROVIDERS else (item.value or item.label)
            ),
            selected=index,
            filterable=True,
        )

    def _set_provider_filter(self, slug: str) -> None:
        set_model_provider_filter(slug)
        if slug:
            self._ok(f"provider set to {slug} — /model will show only {slug} models")
        else:
            self._ok("provider filter cleared — /model now shows all providers")
