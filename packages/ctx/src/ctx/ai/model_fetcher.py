"""Auto-fetch model lists from provider /models endpoints.

.. deprecated::
    ``ai.model_fetcher`` is retained for backward compatibility but its
    logic duplicates :mod:`ai.dynamic_models`. New code should use
    :mod:`ai.dynamic_models` and :func:`ai.provider_catalog.get_all_catalog_models`
    instead. The module will be removed once the provider catalog no longer
    reads its legacy cache format; until then it remains a thin shim that
    shares the same cache directory as :mod:`ai.dynamic_models`.

When a provider has ``fetch_models: true`` in provider.yaml, this module
can fetch ``<base_url>/models``, parse the response, and cache the result
to ``~/.ctx/models/<provider>.json`` with a configurable TTL.

Fetching is opt-in: call ``refresh_provider_models(slug)`` or
``refresh_all_provider_models()`` to trigger a fetch. The catalog
only reads from cache, never blocks on network I/O.
"""

from __future__ import annotations

import json
import logging
import os
import time
from contextlib import suppress
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from ctx.ai.models import ApiType, Model, invalidate_all_models_cache

logger = logging.getLogger(__name__)


CACHE_DIR = "models"
DEFAULT_COOLDOWN = 60  # minutes

#: provider slug -> models built from its cached fetch, in this process.
_MODELS_CACHE: dict[str, list[Model]] = {}

#: Same, but without resolving token limits (names/metadata only).
_LITE_CACHE: dict[str, list[Model]] = {}


@dataclass
class FetchedModel:
    id: str
    name: str
    context_length: int = 0
    max_output_tokens: int = 0
    supports_images: bool = False
    api_model_id: str = ""
    supports_thinking: bool = False
    thinking_level_map: dict[str, str | None] | None = None
    is_free: bool = False
    hidden: bool = False
    # Per-model endpoint override (e.g. Junie's multi-route gateway). Empty =
    # use the provider-level base_url.
    base_url: str = ""
    # Per-model transport override (e.g. "openai-responses"). Empty = use the
    # provider's api type.
    api: str = ""


def _get_cache_dir() -> Path:
    from ctx.core.paths import get_config_dir

    env = os.environ.get("CTX_MODELS_CACHE_DIR")
    return Path(env) if env else get_config_dir() / CACHE_DIR


def _cache_path(provider_slug: str) -> Path:
    return _get_cache_dir() / f"{provider_slug}.json"


def _cached_entry_api(entry: dict[str, Any]) -> str:
    """Per-model transport override from a cached entry.

    Caches written before per-model overrides existed have no top-level
    ``api``; the provider's raw catalog entry still carries it, so fall back to
    that instead of silently sending such a model down the default transport.
    """
    value = entry.get("api")
    if not value:
        raw = entry.get("raw")
        if isinstance(raw, dict):
            value = raw.get("api") or raw.get("endpoint_type")
    return str(value).strip().lower() if isinstance(value, str) else ""


def _read_cache(provider_slug: str, *, check_cooldown: bool = False) -> list[FetchedModel] | None:
    from ctx.core import store

    data: dict | None = None
    try:
        data = store.get_catalog(f"fetch:{provider_slug}")
    except Exception:  # noqa: BLE001
        data = None
    from_fallback = False
    if data is None:
        # Refreshes land in the dynamic: row first (the dynamic fetcher speaks
        # gateways the legacy one cannot, e.g. kilo's banner headers). Its
        # entries parse through the same shape below, so fall back to it
        # before the legacy JSON files.
        try:
            data = store.get_catalog(f"dynamic:{provider_slug}")
        except Exception:  # noqa: BLE001
            data = None
        from_fallback = data is not None
    if data is None:
        # One-time migration from the per-provider JSON files this used to
        # write; the row is the store now and the file is only a fallback.
        try:
            data = json.loads(_cache_path(provider_slug).read_text(encoding="utf-8"))
        except (FileNotFoundError, json.JSONDecodeError, OSError):
            return None
        from_fallback = True
    if from_fallback:
        with suppress(Exception):
            store.put_catalog(f"fetch:{provider_slug}", data)

    if check_cooldown:
        fetched_at = data.get("fetched_at", 0)
        cooldown = data.get("cooldown_minutes", DEFAULT_COOLDOWN) * 60
        if time.time() - fetched_at > cooldown:
            return None

    models = []
    for entry in data.get("models", []):
        if not isinstance(entry, dict) or not entry.get("id"):
            continue
        ctx = entry.get("context_length")
        if ctx is None:
            ctx = entry.get("context_window", 0)
        max_out = entry.get("max_output_tokens")
        if max_out is None:
            max_out = entry.get("max_tokens", 0)

        models.append(
            FetchedModel(
                id=str(entry["id"]),
                name=str(entry.get("name", entry["id"])),
                context_length=int(ctx) if ctx else 0,
                max_output_tokens=int(max_out) if max_out else 0,
                supports_images=bool(entry.get("supports_images", False)),
                api_model_id=str(entry.get("api_model_id", "")),
                supports_thinking=bool(entry.get("supports_thinking", False)),
                thinking_level_map=entry.get("thinking_level_map"),
                is_free=bool(entry.get("is_free", False)),
                hidden=bool(entry.get("hidden", False)),
                base_url=str(entry.get("base_url", "")),
                api=_cached_entry_api(entry),
            )
        )
    return models


def _write_cache(provider_slug: str, models: list[FetchedModel], cooldown_minutes: int) -> None:
    from ctx.core import store

    _MODELS_CACHE.pop(provider_slug, None)
    _LITE_CACHE.pop(provider_slug, None)
    _IDS_CACHE.pop(provider_slug, None)
    # A fetch landing here (devin/junie/sync paths) must not leave the
    # whole-catalog memo in ctx.ai.models serving the pre-fetch list.
    invalidate_all_models_cache()
    try:
        store.put_catalog(
            f"fetch:{provider_slug}",
            {
                "fetched_at": time.time(),
                "cooldown_minutes": cooldown_minutes,
                "models": [asdict(m) for m in models],
            },
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("Failed to write model cache for %s: %s", provider_slug, exc)


def _resolve_api_key(provider) -> str | None:
    if provider.api_key_env:
        key = os.environ.get(provider.api_key_env)
        if key:
            return key
    # check stored dynamic / oauth keys (cline, etc.)
    try:
        from ctx.ai.oauth.dynamic import get_dynamic_api_key

        dyn = get_dynamic_api_key(provider.slug)
        if dyn:
            return dyn
    except Exception:  # noqa: BLE001
        logger.debug("dynamic api key lookup failed", exc_info=True)
    if provider.api_key_optional:
        return "ctx-local"
    return None


_FREEPI_SLUG = "freepi"


def _reported_free(raw: dict[str, Any]) -> bool | None:
    """A provider's own free/metered flag, or ``None`` when it states neither.

    FreePi publishes ``access: "free_unlimited" | "free" | "premium_only"``
    next to a plain ``free`` boolean; the other catalogs leave both out.
    """
    access = raw.get("access")
    if isinstance(access, str):
        if access in ("free", "free_unlimited"):
            return True
        if access == "premium_only":
            return False
    free = raw.get("free")
    return free if isinstance(free, bool) else None


def _is_free_model(raw: dict[str, Any]) -> bool:
    bp = raw.get("benchmark_pricing")
    if not isinstance(bp, dict):
        return False
    return bp.get("input_per_mtok_min", 1) == 0 and bp.get("output_per_mtok_min", 1) == 0


def _parse_models(
    raw_models: list[dict[str, Any]], parser_config, provider_slug: str | None = None
) -> list[FetchedModel]:
    models: list[FetchedModel] = []
    flatten_field = getattr(parser_config, "flatten_field", None)
    for raw in raw_models:
        if flatten_field and isinstance(raw, dict):
            raw = raw.get(flatten_field, raw)

        model_id = raw.get(parser_config.id_field, "")
        if not model_id:
            continue

        api_model_id = ""
        if _is_free_model(raw):
            api_model_id = model_id
            model_id = f"{model_id}-free"

        name = raw.get(parser_config.name_field, model_id)
        # FreePi repeats its marketing line in "name" ("Particle-1 · 🔥 Free
        # Unlimited: limited time") and keeps the plain label in display_name.
        display = raw.get("display_name")
        if isinstance(display, str) and display.strip():
            name = display.strip()
        elif isinstance(name, str) and name.startswith(f"{model_id}:"):
            # Some providers prefix the name with the model id; strip it.
            candidate = name.split(":", 1)[1].strip()
            if candidate:
                name = candidate

        context_length = 0
        ctx_val = raw.get(parser_config.context_field)
        if ctx_val is not None:
            with suppress(TypeError, ValueError):
                context_length = int(ctx_val)

        max_output = 0
        out_val = raw.get(parser_config.output_field)
        if out_val is not None:
            with suppress(TypeError, ValueError):
                max_output = int(out_val)

        if (provider_slug or "").lower() == _FREEPI_SLUG:
            # FreePi has no limits endpoint; take the numbers its client pins.
            from ctx.ai.oauth.freepi import FREEPI_MAX_OUTPUT_TOKENS, freepi_context_window

            context_length = freepi_context_window(api_model_id or model_id)
            max_output = FREEPI_MAX_OUTPUT_TOKENS

        supports_images = False
        arch = raw.get("architecture")
        if isinstance(arch, dict):
            modalities = arch.get("input_modalities", [])
            supports_images = "image" in modalities if isinstance(modalities, list) else False
        if not supports_images:
            modalities = raw.get("input_modalities")
            supports_images = isinstance(modalities, list) and "image" in modalities

        supports_thinking = False
        thinking_level_map = None

        if raw.get("supports_reasoning") or raw.get("reasoning"):
            supports_thinking = True
        supported_params = raw.get("supported_parameters") or []
        if isinstance(supported_params, list) and (
            "reasoning" in supported_params or "reasoning_effort" in supported_params
        ):
            supports_thinking = True

        raw_ro = raw.get("reasoning_options") or (
            raw.get("opencode", {}).get("reasoning_options")
            if isinstance(raw.get("opencode"), dict)
            else None
        )
        if raw_ro:
            from ctx.ai.thinking import parse_models_dev_reasoning_options

            thinking_level_map = parse_models_dev_reasoning_options(
                raw_ro, max_tokens=max_output or None
            )
            if thinking_level_map:
                supports_thinking = True

        from ctx.ai.context_length import context_length_manager

        limits = context_length_manager.get_limits(model_id, provider=provider_slug)
        if not supports_thinking and limits.supports_reasoning:
            supports_thinking = True
        if thinking_level_map is None and limits.thinking_level_map:
            thinking_level_map = limits.thinking_level_map
            supports_thinking = True
        if context_length == 0 and limits.context > 0:
            context_length = limits.context
        if max_output == 0 and limits.output > 0:
            max_output = limits.output

        raw_api = raw.get("api")
        # A provider that reports its own free/metered flag wins (DeepAI marks
        # zero-Theos models in the normalized catalog); benchmark pricing is
        # only a fallback for the providers that publish it.
        reported_free = raw.get("is_free")
        if not isinstance(reported_free, bool):
            # FreePi marks the ad-funded lane as access/free rather than is_free.
            reported_free = _reported_free(raw)
        is_free = reported_free if isinstance(reported_free, bool) else _is_free_model(raw)
        models.append(
            FetchedModel(
                id=model_id,
                name=name,
                context_length=context_length,
                max_output_tokens=max_output,
                supports_images=supports_images,
                api_model_id=api_model_id,
                supports_thinking=supports_thinking,
                thinking_level_map=thinking_level_map,
                is_free=is_free,
                api=str(raw_api).strip().lower() if isinstance(raw_api, str) and raw_api else "",
            )
        )

    return models


def _raw_model_list(payload: Any) -> list[dict[str, Any]]:
    if isinstance(payload, list):
        return [m for m in payload if isinstance(m, dict)]
    if isinstance(payload, dict):
        for key in ("data", "models", "results"):
            val = payload.get(key)
            if isinstance(val, list):
                return [m for m in val if isinstance(m, dict)]
    return []


def _fetch_devin_models(provider) -> list[FetchedModel]:
    """Fetch Devin models via the Connect-RPC ``GetCascadeModelConfigs`` call."""
    try:
        from ctx.ai.oauth.devin import list_devin_models

        async def _run():
            return await list_devin_models()

        import asyncio

        raw = asyncio.run(_run())
    except Exception as exc:  # noqa: BLE001
        logger.debug("Error fetching devin models: %s", exc)
        return []
    models = [
        FetchedModel(
            id=m["id"],
            name=m.get("name") or m["id"],
            max_output_tokens=int(m.get("max_tokens") or 0),
            context_length=int(m.get("context_length") or 0),
            supports_images=bool(m.get("supports_images")),
            supports_thinking=bool(m.get("supports_thinking")),
            thinking_level_map=m.get("thinking_level_map"),
        )
        for m in raw
        if m.get("id")
    ]
    _write_cache(provider.slug, models, provider.model_parser.cooldown_minutes)
    return models


def _fetch_junie_models(provider) -> list[FetchedModel]:
    """Fetch Junie models the current license can run.

    ingrazzio exposes one OpenAI-compatible route per vendor (``/v1``), so the
    per-model ``base_url`` from the listing wins; the transport is chosen per
    model too (``/responses`` for ``gpt-6*``, ``/messages`` for Claude).
    """
    try:
        from ctx.ai.oauth.junie import list_junie_models_sync

        raw = list_junie_models_sync()
    except Exception as exc:  # noqa: BLE001
        logger.debug("Error fetching junie models: %s", exc)
        return []
    models = [
        FetchedModel(
            id=m["id"],
            name=m.get("name") or m["id"],
            supports_thinking=True,
            is_free=bool(m.get("is_free", True)),
            base_url=str(m.get("base_url") or "")
            or str(m.get("route_url") or "")
            .removesuffix("/chat/completions")
            .removesuffix("/responses"),
            api=m.get("api") or "",
        )
        for m in raw
        if m.get("id")
    ]
    _write_cache(provider.slug, models, provider.model_parser.cooldown_minutes)
    return models


def _fetch_models_sync(provider) -> list[FetchedModel]:
    """Fetch models from a provider's /models endpoint (sync, with network)."""
    if provider.slug == "devin":
        return _fetch_devin_models(provider)
    if provider.slug == "junie":
        return _fetch_junie_models(provider)
    if not provider.fetch_models or not provider.base_url:
        return []

    api_key = _resolve_api_key(provider)
    base = provider.base_url.rstrip("/")
    url = f"{base}{provider.models_endpoint}"

    headers = {"Accept": "application/json"}
    if api_key and api_key != "ctx-local":
        if provider.slug == "deepai":
            headers["Api-Key"] = api_key
            try:
                from ctx.ai.oauth.deepai import (
                    LANE_VERSION,
                    build_headers,
                    load_deepai_credentials,
                )

                creds = load_deepai_credentials()
                if creds:
                    lane = build_headers(creds, lane_version=LANE_VERSION)
                    for k in (
                        "X-DeepAI-Code-Theos",
                        "X-DeepAI-Code-Machine",
                        "X-DeepAI-Code-Instance",
                    ):
                        if k in lane:
                            headers[k] = lane[k]
            except Exception:  # noqa: BLE001
                logger.debug("lane header build failed", exc_info=True)
        else:
            headers["Authorization"] = f"Bearer {api_key}"

    # This fetcher is synchronous and is called from sync-only code paths, so an
    # async HTTP client cannot be used here without a running event loop. Use the
    # stdlib urllib for this single GET instead of pulling in a sync HTTP stack.
    from urllib.parse import urlsplit, urlunsplit
    from urllib.request import Request, urlopen

    try:
        # The old client collapsed dot segments in URLs (e.g. the freepi endpoint
        # "/v1/../client-version" -> "/client-version"); urllib does not, so do it
        # here to keep the request path identical.
        parts = urlsplit(url)
        path = parts.path
        if ".." in path:
            from posixpath import normpath

            path = normpath(path)
        request = Request(
            urlunsplit((parts.scheme, parts.netloc, path, parts.query, parts.fragment)),
            # Avoid gzip/deflate payloads: unlike the old client, urllib does not
            # transparently decompress response bodies.
            headers={**headers, "Accept-Encoding": "identity"},
        )
        with urlopen(request, timeout=10.0) as resp:
            if resp.status >= 400:
                logger.debug("Failed to fetch models for %s: %s", provider.slug, resp.status)
                return []
            payload = json.loads(resp.read().decode("utf-8"))
    except Exception as exc:  # noqa: BLE001
        logger.debug("Error fetching models for %s: %s", provider.slug, exc)
        return []

    raw_models = _raw_model_list(payload)
    if not raw_models:
        return []
    if provider.slug == "deepai":
        try:
            from ctx.ai.dynamic_models import _normalize_deepai_models

            raw_models = _normalize_deepai_models(raw_models)
        except Exception:  # noqa: BLE001
            logger.debug("deepai model normalize failed", exc_info=True)

    models = _parse_models(raw_models, provider.model_parser, provider_slug=provider.slug)
    cooldown = provider.model_parser.cooldown_minutes
    _write_cache(provider.slug, models, cooldown)
    return models


def refresh_provider_models(slug: str) -> int:
    """Force-refresh a single provider's model cache. Returns model count."""
    from ctx.ai.models import invalidate_all_models_cache
    from ctx.ai.provider_catalog import get

    invalidate_all_models_cache()

    provider = get(slug)
    if provider is None or not provider.fetch_models:
        return 0
    models = _fetch_models_sync(provider)
    return len(models)


def refresh_all_provider_models(provider_slugs: list[str] | None = None) -> dict[str, int]:
    """Force-refresh providers. Returns {slug: model_count}.

    When ``provider_slugs`` is provided, only those providers are refreshed.
    This allows callers to skip providers already covered by the dynamic
    fetcher and avoid duplicate sequential network I/O.
    """
    from ctx.ai.models import invalidate_all_models_cache
    from ctx.ai.provider_catalog import list_providers

    invalidate_all_models_cache()
    allowed = set(provider_slugs) if provider_slugs is not None else None
    results: dict[str, int] = {}
    for p in list_providers():
        if not p.fetch_models:
            continue
        if allowed is not None and p.slug not in allowed:
            continue
        models = _fetch_models_sync(p)
        results[p.slug] = len(models)
    return results


#: provider slug -> model ids present in its cached fetch, in this process.
_IDS_CACHE: dict[str, set[str]] = {}


def fetched_ids(provider) -> set[str]:
    """Ids this provider has cached, without resolving any token limits.

    ``get_fetched_models`` enriches each entry (limits lookup, vision flags),
    which costs about a second across the whole catalog. A caller that only
    wants to know *whether* an id exists can read the ids instead.
    """
    ids = _IDS_CACHE.get(provider.slug)
    if ids is None:
        ids = {entry.id for entry in (_read_cache(provider.slug) or [])}
        _IDS_CACHE[provider.slug] = ids
    return ids


def get_fetched_models(provider, *, enrich: bool = True) -> list[Model]:
    """Get fetched models from cache only (no network). Returns empty if not cached.

    Materialising a provider's list resolves token limits for every entry,
    which is the single most expensive catalog step, and lookups walk every
    provider (``find_model`` with no provider scope). The result is memoized per
    provider and invalidated when a refresh rewrites the cache.

    ``enrich=False`` skips the limits lookup and reports only what the cache
    itself recorded, which is what a menu needs to list names; the selected
    model is enriched the moment it is chosen.
    """
    memo = _MODELS_CACHE if enrich else _LITE_CACHE
    memoized = memo.get(provider.slug)
    if memoized is not None:
        return list(memoized)
    models = _build_fetched_models(provider, enrich=enrich)
    memo[provider.slug] = models
    return list(models)


def _entry_sees_images(provider, entry) -> bool:
    """Whether this fetched entry accepts image input.

    The provider's own listing is per-model evidence and wins. A provider-wide
    ``supports_vision`` flag must not: ``devin`` sets it while still listing
    text-only models, so trusting it marks those models as vision.
    """
    if entry.supports_images:
        return True
    return bool(provider.vision_models) and provider.sees_images(entry.id)


def _build_fetched_models(provider, *, enrich: bool = True) -> list[Model]:
    cached = _read_cache(provider.slug)
    if not cached:
        return []

    from ctx.ai.provider_catalog import provider_api_type

    context_length_manager = None
    if enrich:
        from ctx.ai.context_length import context_length_manager as manager

        context_length_manager = manager

    # cline free list for is_free marking
    cline_free_ids: set[str] = set()
    if provider.slug == "cline":
        try:
            from ctx.ai.oauth.cline import get_cline_free_model_ids

            cline_free_ids = get_cline_free_model_ids(allow_fetch=False)
        except Exception:  # noqa: BLE001
            cline_free_ids = set()

    models: list[Model] = []
    for entry in cached:
        if context_length_manager is None:
            # Names only: the cache already carries the id, flags and (for most
            # providers) a context length, so no limits lookup is needed here.
            lite_api = provider_api_type(provider)
            if entry.api:
                with suppress(ValueError):
                    lite_api = ApiType(entry.api)
            models.append(
                Model(
                    id=entry.id,
                    provider=provider.slug,
                    api=lite_api,
                    base_url=entry.base_url or provider.base_url or "",
                    max_tokens=entry.max_output_tokens or provider.max_tokens,
                    supports_images=_entry_sees_images(provider, entry),
                    supports_thinking=entry.supports_thinking or provider.supports_thinking,
                    thinking_level_map=entry.thinking_level_map,
                    context_window=entry.context_length or None,
                    supports_tools=provider.supports_tools,
                    supports_audio=False,
                    api_model_id=entry.api_model_id,
                    is_free=entry.is_free,
                    hidden=entry.hidden,
                )
            )
            continue

        limits = context_length_manager.get_limits(entry.id, provider=provider.slug)
        is_matched = (
            limits.context > 0
            or limits.supports_reasoning
            or limits.thinking_level_map is not None
            or entry.id in context_length_manager._limits
        )

        max_tokens = entry.max_output_tokens or provider.max_tokens
        supports_images = _entry_sees_images(provider, entry)
        supports_thinking = entry.supports_thinking or provider.supports_thinking
        context_window = entry.context_length or None

        if is_matched:
            if context_window is None or context_window == 0:
                context_window = limits.context
            if max_tokens == 0 or max_tokens == provider.max_tokens:
                max_tokens = limits.output
            if not supports_thinking:
                supports_thinking = limits.supports_reasoning
            if not supports_images and not provider.vision_models:
                supports_images = limits.supports_vision
            supports_tools = limits.supports_tools
            supports_audio = limits.supports_audio
            thinking_level_map = entry.thinking_level_map or limits.thinking_level_map
        else:
            supports_tools = provider.supports_tools
            supports_audio = False
            thinking_level_map = entry.thinking_level_map

        if thinking_level_map and not supports_thinking:
            supports_thinking = True

        is_free = entry.is_free
        if provider.slug == "cline" and not is_free:
            is_free = entry.id in cline_free_ids
        api = provider_api_type(provider)
        if entry.api:
            with suppress(ValueError):
                api = ApiType(entry.api)
        models.append(
            Model(
                id=entry.id,
                provider=provider.slug,
                api=api,
                base_url=entry.base_url or provider.base_url or "",
                max_tokens=max_tokens,
                supports_images=supports_images,
                supports_thinking=supports_thinking,
                thinking_level_map=thinking_level_map,
                context_window=context_window,
                supports_tools=supports_tools,
                supports_audio=supports_audio,
                api_model_id=entry.api_model_id,
                is_free=is_free,
                hidden=entry.hidden,
            )
        )
    return models
