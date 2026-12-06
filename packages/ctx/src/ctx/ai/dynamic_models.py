"""
Dynamic model fetching and caching for OpenAI-compatible providers.

Many modern LLM gateways (Kilo, OpenCode Zen, Airouter, TokenRouter, etc.) expose
their model catalog via the standard OpenAI ``GET /v1/models`` endpoint and rotate
it frequently. Hard-coding a model list in ``models.py`` would go stale the same
day it ships, so this module:

1. Derives :data:`DYNAMIC_PROVIDERS` from ``provider.yaml`` — every provider
   with a ``base_url`` becomes a dynamic provider. Providers with
   ``api_key_optional: true`` (e.g. ollama) are recognized as not requiring
   any key.
2. Fetches ``<base_url>/models`` on demand with short retries.
3. Persists the result to ``~/.ctx/models/<provider>.json`` with a TTL so
   the UI stays responsive when the network is slow or offline.
4. Falls back to the cached snapshot on network failure (stale-while-revalidate).
5. Filters free vs. paid models using a dual heuristic:

   - For providers that expose pricing (Kilo/OpenRouter-style), a model is free
     iff ``cost.input == 0 and cost.output == 0`` (or its name contains
     ``"free"``).
   - For providers without pricing (OpenCode Zen, etc.), a model is free iff
     its name contains ``"free"`` (case-insensitive).

The fetched catalog is merged into the static ``MODELS`` table by
:func:`get_all_models` so the rest of ctx (model picker, runtime, etc.) does
not need to know the difference.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import aiohttp

from ctx.ai.context_length import safe_max_output_tokens
from ctx.ai.models import ApiType, Model
from ctx.ai.thinking import parse_models_dev_reasoning_options

logger = logging.getLogger(__name__)

# =================================================================================================
# Configuration
# =================================================================================================

CACHE_DIR_NAME = "models"
CACHE_TTL_SECONDS = 60 * 60 * 6
FETCH_TIMEOUT_SECONDS = 7.0
HTTP_CONNECTOR_LIMIT = 40
HTTP_CONNECTOR_LIMIT_PER_HOST = 20
MAX_CONCURRENT_FETCHES = 10

# In-memory cache for cline free ids to avoid per-model I/O
_CLINE_FREE_IDS: set[str] | None = None
_CLINE_FREE_IDS_AT: float = 0.0
_CLINE_FREE_IDS_MEM_TTL = 60.0


def _get_cline_free_ids() -> set[str]:
    global _CLINE_FREE_IDS, _CLINE_FREE_IDS_AT
    now = time.time()
    if _CLINE_FREE_IDS is not None and now - _CLINE_FREE_IDS_AT < _CLINE_FREE_IDS_MEM_TTL:
        return _CLINE_FREE_IDS
    try:
        from ctx.ai.oauth.cline import get_cline_free_model_ids

        ids = get_cline_free_model_ids()
        _CLINE_FREE_IDS = ids
        _CLINE_FREE_IDS_AT = now
        return ids
    except Exception:  # noqa: BLE001
        return _CLINE_FREE_IDS if _CLINE_FREE_IDS is not None else set()


@dataclass(frozen=True)
class DynamicProviderConfig:
    """Static metadata for a provider whose models are fetched at runtime."""

    name: str
    base_url: str
    env_var: str
    api: ApiType = field(default_factory=lambda: ApiType(ApiType.OPENAI_SDK))
    # Extra headers required by some gateways (e.g. Kilo's editor banner).
    headers: dict[str, str] = field(default_factory=dict)
    # If True, the provider does not check the Authorization header at all
    # (e.g. a local server like ollama). Requests are sent with no key.
    api_key_optional: bool = False
    # If True, the provider's ``/models`` catalog endpoint is publicly
    # accessible (no key required for discovery). Inference still needs a
    # real key; this only relaxes the auth gate for the catalog fetch.
    openmodelendpoint: bool = False
    # Path appended to base_url for the catalog (default "/models").
    models_endpoint: str = "/models"
    # Some gateways return a bare JSON array instead of ``{"data": [...]}``.
    response_format: str = "openai"  # "openai" | "bare_array"


def _build_dynamic_providers() -> dict[str, DynamicProviderConfig]:
    """Build the dynamic-provider registry from ``provider.yaml``.

    Every provider with a ``base_url`` becomes a dynamic provider. Extra
    request headers and the ``api_key_optional`` flag are passed through
    unchanged — they are how the catalog tells us "this provider does not
    require a key at all" (e.g. ollama). Custom providers registered via
    :func:`ctx.llm.provider_catalog.register_custom_provider` are included
    automatically because they live in the same catalog.
    """
    from ctx.ai.provider_catalog import list_providers, provider_api_type

    out: dict[str, DynamicProviderConfig] = {}
    for p in list_providers():
        if not p.base_url:
            continue
        out[p.slug] = DynamicProviderConfig(
            name=p.slug,
            base_url=p.base_url,
            env_var=p.api_key_env or "",
            api=provider_api_type(p),
            headers=dict(p.headers),
            api_key_optional=p.api_key_optional,
            openmodelendpoint=p.openmodelendpoint,
            models_endpoint=p.models_endpoint or "/models",
        )
    return out


# Built-in dynamic providers, derived from provider.yaml. Users can register
# more at runtime by calling :func:`register_dynamic_provider` before the first
# model lookup.
#
# NOTE: Initialised lazily to avoid a circular import at module load time:
# ``_build_dynamic_providers`` imports ``ai.provider_catalog`` which itself
# imports ``ai.models``. If we built the dict eagerly, importing
# ``ai.dynamic_models`` would trigger ``ai.provider_catalog`` before
# ``ai.models`` is fully initialised, producing a partially-initialised module
# cycle. Lazy initialisation keeps every ``ai.*`` module importable in any
# order.
_built_dynamic_providers = False


class _LazyProviderDict(dict):
    """Dict that populates itself from provider.yaml on first access."""

    def _ensure(self) -> None:
        _ensure_dynamic_providers()

    def __getitem__(self, key):
        self._ensure()
        return super().__getitem__(key)

    def __contains__(self, key):
        self._ensure()
        return super().__contains__(key)

    def get(self, key, default=None):
        self._ensure()
        return super().get(key, default)

    def keys(self):
        self._ensure()
        return super().keys()

    def values(self):
        self._ensure()
        return super().values()

    def items(self):
        self._ensure()
        return super().items()

    def __iter__(self):
        self._ensure()
        return super().__iter__()

    def __len__(self):
        self._ensure()
        return super().__len__()


DYNAMIC_PROVIDERS: dict[str, DynamicProviderConfig] = _LazyProviderDict()


def _ensure_dynamic_providers() -> None:
    """Populate :data:`DYNAMIC_PROVIDERS` on first use."""
    global _built_dynamic_providers
    if _built_dynamic_providers:
        return
    _built_dynamic_providers = True
    try:
        built = _build_dynamic_providers()
    except Exception:  # noqa: BLE001
        # During early import (e.g. pytest collection with a broken
        # provider.yaml) we prefer an empty registry over a crash.
        built = {}
    # Bypass the lazy wrapper's _ensure to avoid recursion.
    for _k, _v in built.items():
        dict.__setitem__(DYNAMIC_PROVIDERS, _k, _v)


def register_dynamic_provider(config: DynamicProviderConfig) -> None:
    """Register or replace a dynamic provider at runtime."""
    _ensure_dynamic_providers()
    DYNAMIC_PROVIDERS[config.name] = config


def get_dynamic_provider(name: str) -> DynamicProviderConfig | None:
    _ensure_dynamic_providers()
    return DYNAMIC_PROVIDERS.get(name)


# =================================================================================================
# Catalog types
# =================================================================================================


@dataclass
class DynamicModelEntry:
    """A single model returned by a dynamic provider's /models endpoint."""

    id: str
    name: str
    context_window: int | None = None
    max_tokens: int | None = None
    supports_images: bool = False
    supports_thinking: bool = False
    thinking_level_map: dict[str, str | None] | None = None
    is_free: bool = False
    pricing_known: bool = False  # False = name-based free detection only
    hidden: bool = False  # provider visibility: "hide" — picker-excluded
    # Per-model transport override (an ``ApiType`` value, e.g.
    # "openai-responses"). None = the provider's own api type. Some gateways
    # split models across endpoints: DeepAI serves only ``api:
    # openai-responses`` models on /responses and 400s everything else there.
    api: str | None = None
    raw: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, m: dict[str, Any]) -> DynamicModelEntry:
        context_window = m.get("context_window")
        if context_window is None:
            context_window = m.get("context_length")
        max_tokens = m.get("max_tokens")
        if max_tokens is None:
            max_tokens = m.get("max_output_tokens")
        raw_value = m.get("raw")

        return cls(
            id=str(m.get("id", "")),
            name=str(m.get("name", m.get("id", ""))),
            context_window=int(context_window) if context_window is not None else None,
            max_tokens=int(max_tokens) if max_tokens is not None else None,
            supports_images=bool(m.get("supports_images", False)),
            supports_thinking=bool(m.get("supports_thinking", False)),
            thinking_level_map=m.get("thinking_level_map"),
            is_free=bool(m.get("is_free", False)),
            pricing_known=bool(m.get("pricing_known", False)),
            hidden=bool(m.get("hidden", False)),
            api=m.get("api") or None,
            raw=raw_value if isinstance(raw_value, dict) else {},
        )


@dataclass
class CachedCatalog:
    """Serialized snapshot of a provider's model catalog."""

    provider: str
    fetched_at: float
    models: list[DynamicModelEntry]

    def to_dict(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "fetched_at": self.fetched_at,
            "models": [asdict(m) for m in self.models],
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> CachedCatalog:
        models_data = data.get("models", [])
        models = [
            DynamicModelEntry.from_dict(m)
            for m in models_data
            if isinstance(m, dict) and m.get("id")
        ]
        return cls(
            provider=data.get("provider", ""),
            fetched_at=float(data.get("fetched_at", 0.0)),
            models=models,
        )


# =================================================================================================
# Cache IO
# =================================================================================================


def get_cache_dir() -> Path:
    """Return the directory where per-provider model catalogs are cached."""
    from ctx.core.paths import get_config_dir

    base = os.environ.get("CTX_MODELS_CACHE_DIR")
    if base:
        return Path(base)
    return get_config_dir() / CACHE_DIR_NAME


def _cache_path(provider: str) -> Path:
    safe = provider.replace("/", "_").replace("..", "_")
    return get_cache_dir() / f"{safe}.json"


def _cache_name(provider: str) -> str:
    return f"dynamic:{provider}"


def _read_cache(provider: str) -> CachedCatalog | None:
    from ctx.core import store

    data: dict[str, Any] | None = None
    try:
        data = store.get_catalog(_cache_name(provider))
    except Exception as exc:  # noqa: BLE001
        logger.debug("Failed to read catalog for %s: %s", provider, exc)
    if data is None:
        # One-time migration from the per-provider JSON files this used to
        # write; the row is the store now and the file is only a fallback.
        data = _read_legacy_cache(provider)
        if data is None:
            return None
        with contextlib.suppress(Exception):
            store.put_catalog(_cache_name(provider), data)
    try:
        return CachedCatalog.from_dict(data)
    except (TypeError, ValueError) as exc:
        logger.debug("Discarding corrupt catalog for %s: %s", provider, exc)
        return None


def _read_legacy_cache(provider: str) -> dict[str, Any] | None:
    path = _cache_path(provider)
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def _write_cache(catalog: CachedCatalog) -> None:
    from ctx.core import store

    try:
        store.put_catalog(_cache_name(catalog.provider), catalog.to_dict())
    except Exception as exc:  # noqa: BLE001
        logger.warning("Failed to write catalog for %s: %s", catalog.provider, exc)
    # The legacy fetcher memoizes per-provider lists (empty ones included);
    # drop its memos or pickers keep serving the pre-refresh list all session.
    with contextlib.suppress(Exception):
        from ctx.ai import model_fetcher as _fetcher

        for memo in (_fetcher._MODELS_CACHE, _fetcher._LITE_CACHE, _fetcher._IDS_CACHE):
            memo.pop(catalog.provider, None)
    # Same for the whole-catalog memo in ctx.ai.models: a TTL fetch that
    # lands here (not via an explicit refresh) must not leave it stale.
    with contextlib.suppress(Exception):
        from ctx.ai.models import invalidate_all_models_cache

        invalidate_all_models_cache()


# =================================================================================================
# Fetching
# =================================================================================================


def _parse_pricing(raw: dict[str, Any]) -> tuple[float, float, bool]:
    """Extract (input_cost, output_cost, pricing_known) from a raw model entry."""
    pricing = raw.get("pricing")
    if not isinstance(pricing, dict):
        return 0.0, 0.0, False
    try:
        prompt = float(pricing.get("prompt", 0) or 0)
        completion = float(pricing.get("completion", 0) or 0)
    except (TypeError, ValueError):
        return 0.0, 0.0, False
    return prompt, completion, True


def _supports_images(raw: dict[str, Any]) -> bool:
    arch = raw.get("architecture")
    if isinstance(arch, dict):
        modalities = arch.get("input_modalities")
        if isinstance(modalities, list) and "image" in modalities:
            return True
    modalities = raw.get("input_modalities")
    return isinstance(modalities, list) and "image" in modalities


def _flatten_entry(raw: dict[str, Any]) -> dict[str, Any]:
    """Hoist a nested model object up to the top level.

    Codex returns ``{"model": {...}, "providers": [...]}`` -- the model fields
    (slug, context window, modalities) sit one level down, where every reader
    in :func:`_parse_models` looks for them at the top. Outer keys win, so a
    provider that already reports flat fields is untouched.
    """
    nested = raw.get("model")
    flat = dict(nested) if isinstance(nested, dict) else {}
    flat.update({k: v for k, v in raw.items() if k != "model"})
    # Codex names its display label display_name; _entry_name reads "name".
    if "name" not in flat and isinstance(flat.get("display_name"), str):
        flat["name"] = flat["display_name"]
    # _parse_models reads the OpenAI key names; Codex uses its own.
    if "context_length" not in flat and isinstance(flat.get("context_window"), int):
        flat["context_length"] = flat["context_window"]
    if "max_completion_tokens" not in flat and isinstance(flat.get("max_output_tokens"), int):
        flat["max_completion_tokens"] = flat["max_output_tokens"]
    # Codex publishes effort tiers as supported_reasoning_levels; convert to
    # the models.dev reasoning_options shape so thinking_level_map is built.
    if "reasoning_options" not in flat and isinstance(
        flat.get("supported_reasoning_levels"), list
    ):
        efforts = [
            str(level["effort"])
            for level in flat["supported_reasoning_levels"]
            if isinstance(level, dict) and level.get("effort")
        ]
        if efforts:
            flat["reasoning_options"] = [{"type": "effort", "values": efforts}]
    # FreePi marks gated models with "unavailable": true; keep them resolvable
    # but out of pickers, same as Codex's visibility:"hide".
    if flat.get("unavailable") is True:
        flat["visibility"] = "hide"
    return flat


def _entry_id(raw: dict[str, Any]) -> str:
    # "slug" first: Codex's "id" is an opaque UUID, the slug is the model name
    # you actually pass to the API. Providers using OpenAI's shape have no slug.
    for key in ("slug", "id", "name", "model"):
        value = raw.get(key)
        if isinstance(value, str) and value:
            return value
    return ""


def _entry_name(raw: dict[str, Any], model_id: str) -> str:
    # FreePi repeats its marketing line in "name" ("Particle-1 · 🔥 Free
    # Unlimited: limited time") and keeps the plain label in display_name.
    display = raw.get("display_name")
    if isinstance(display, str) and display.strip():
        return display.strip()
    name = raw.get("name")
    if isinstance(name, str) and name and name != model_id:
        # Some providers prefix the name with the model id; strip it.
        if name.startswith(f"{model_id}:"):
            candidate = name.split(":", 1)[1].strip()
            if candidate:
                return candidate
        return name
    return model_id


def _entry_api(raw: dict[str, Any]) -> str | None:
    """Per-model endpoint override (an ``ApiType`` value), if the provider sets one.

    DeepAI's catalog carries ``api: openai-responses`` on the models that must
    be called through /responses. Unknown values are ignored: a typo in a
    provider catalog must not redirect a model to a transport we don't have.
    """
    value = raw.get("api") or raw.get("endpoint_type")
    if not isinstance(value, str):
        return None
    value = value.strip().lower()
    if value in ApiType._VALUES:
        return value
    return None


def _normalize_deepai_models(raw_models: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Transform DeepAI's API response to the standard format _parse_models expects.

    DeepAI returns: contextWindow, maxTokens, reasoning, input (list),
    premier (bool), theosPerRequest (string), theosPerSecond (per-level rates).
    This maps them to context_length, max_completion_tokens, supports_reasoning,
    modalities, etc., and applies the desktop's free-model rule.
    """
    normalized: list[dict[str, Any]] = []
    for m in raw_models:
        if not isinstance(m, dict):
            continue
        entry = dict(m)
        # Map contextWindow -> context_length
        if "contextWindow" in entry and "context_length" not in entry:
            entry["context_length"] = entry.pop("contextWindow")
        # Map maxTokens -> max_completion_tokens
        if "maxTokens" in entry and "max_completion_tokens" not in entry:
            entry["max_completion_tokens"] = entry.pop("maxTokens")
        # Map reasoning -> supports_reasoning
        if "reasoning" in entry and "supports_reasoning" not in entry:
            entry["supports_reasoning"] = entry.pop("reasoning")
        # Map input list -> modalities
        if "input" in entry and isinstance(entry["input"], list):
            entry["modalities"] = {"input": entry.pop("input")}
        # Same rule as the desktop (isDeepAIModelMetered): an explicit
        # per-request price wins, else any per-second rate, else ``premier``.
        # A price is free only when it has no non-zero digit ("0", "0.00").
        from ctx.ai.oauth.deepai import is_deepai_model_metered

        premier = bool(entry.get("premier", False))
        entry["is_free"] = not is_deepai_model_metered(entry, premier)
        normalized.append(entry)
    return normalized


def _is_free_model(
    name: str, prompt_cost: float, completion_cost: float, pricing_known: bool
) -> bool:
    """Dual free-model heuristic (zero-cost pricing or "free" keyword)."""
    name_lower = name.lower()
    has_free_keyword = "free" in name_lower
    if pricing_known:
        zero_cost = prompt_cost == 0.0 and completion_cost == 0.0
        return zero_cost or has_free_keyword
    return has_free_keyword


def _raw_model_list(payload: Any, response_format: str) -> list[dict[str, Any]]:
    if isinstance(payload, list):
        return [m for m in payload if isinstance(m, dict)]
    if isinstance(payload, dict):
        data = payload.get("data")
        if isinstance(data, list):
            return [m for m in data if isinstance(m, dict)]
        models = payload.get("models")
        if isinstance(models, list):
            return [m for m in models if isinstance(m, dict)]
    return []


# Models.dev specifications URL
MODELS_DEV_URL = "https://models.dev/models.json"

_FETCH_TIMEOUT = aiohttp.ClientTimeout(total=FETCH_TIMEOUT_SECONDS, connect=3.0)


def _new_client_session() -> aiohttp.ClientSession:
    """Create an aiohttp session with the shared timeout and connection limits."""
    return aiohttp.ClientSession(
        timeout=_FETCH_TIMEOUT,
        connector=aiohttp.TCPConnector(
            limit=HTTP_CONNECTOR_LIMIT, limit_per_host=HTTP_CONNECTOR_LIMIT_PER_HOST
        ),
    )


# In-memory cache for models.dev to avoid re-reading/parsing per provider.
_models_dev_mem: dict[str, Any] | None = None
_models_dev_mem_at: float = 0.0


async def _fetch_models_dev(client: aiohttp.ClientSession | None = None) -> dict[str, Any]:
    global _models_dev_mem, _models_dev_mem_at
    # Reuse in-memory cache for 1 hour to avoid repeated disk/IO in batch fetches.
    if _models_dev_mem is not None and (time.time() - _models_dev_mem_at) < 3600:
        return _models_dev_mem

    from ctx.core import store

    try:
        cached = store.get_catalog("modelsdev")
        if cached is not None:
            row = (
                store.read()
                .execute("SELECT fetched_at FROM catalog WHERE name = 'modelsdev'")
                .fetchone()
            )
            # Cache for 24 hours
            if row and (time.time() - float(row["fetched_at"])) < (60 * 60 * 24):
                _models_dev_mem = cached
                _models_dev_mem_at = time.time()
                return cached
    except Exception as exc:  # noqa: BLE001
        logger.debug("Failed to read models.dev cache: %s", exc)

    async def _do_fetch(c: aiohttp.ClientSession) -> dict[str, Any] | None:
        try:
            async with c.get(MODELS_DEV_URL, allow_redirects=False) as response:
                if 200 <= response.status < 400:
                    data = await response.json(content_type=None)
                    with contextlib.suppress(Exception):
                        store.put_catalog("modelsdev", data)
                    _models_dev_mem = data
                    _models_dev_mem_at = time.time()
                    return data
        except Exception as exc:  # noqa: BLE001
            logger.debug("Failed to fetch models.dev: %s", exc)
        return None

    if client is not None:
        fetched = await _do_fetch(client)
        if fetched is not None:
            return fetched
    else:
        try:
            async with _new_client_session() as _client:
                fetched = await _do_fetch(_client)
                if fetched is not None:
                    return fetched
        except Exception as exc:  # noqa: BLE001
            logger.debug("Failed to fetch models.dev: %s", exc)

    if _models_dev_mem is not None:
        return _models_dev_mem
    return {}


def _read_models_dev_sync() -> dict[str, Any]:
    """Merge both models.dev caches: flat specs + effort metadata.

    The ``models.json`` file only holds specs, while ``models_dev_limits.json``
    holds the ``reasoning_options`` block that carries effort metadata. Both
    are flattened and merged; the limits spec wins because it is the only one
    that can carry a ``reasoning_options`` block.
    """
    flat = _load_flat_models_dev()
    limits = _load_limits_models_dev()
    if not flat:
        return limits
    if not limits:
        return flat
    merged = dict(flat)
    merged.update(limits)
    return merged


def _load_flat_models_dev() -> dict[str, Any]:
    path = get_cache_dir() / "models_dev.json"
    try:
        if path.exists():
            data = json.loads(path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001
        logger.debug("models_dev flat cache read failed", exc_info=True)
    return {}


def _load_limits_models_dev() -> dict[str, Any]:
    """Flatten the nested models.dev limits cache into ``model_id -> spec``.

    ``models_dev_limits.json`` is written by :mod:`ctx.ai.context_length` and
    nests specs per provider, so ``grok-4.5`` sits under ``xai``. The flat
    ``models.json`` spells the same model ``"xai/grok-4.5"``, so both the bare
    id and the provider-prefixed id are emitted; that is what lets the two
    caches merge instead of sitting side by side under different keys.
    """
    from ctx.core.paths import get_config_dir

    path = get_config_dir() / "models_dev_limits.json"
    data: Any = None
    try:
        if path.exists():
            data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return {}
    if not isinstance(data, dict):
        return {}
    flat: dict[str, Any] = {}
    for provider_name, provider_data in data.items():
        if not isinstance(provider_data, dict):
            continue
        models = provider_data.get("models")
        if not isinstance(models, dict):
            continue
        for model_id, model_info in models.items():
            if not isinstance(model_info, dict):
                continue
            flat[model_id] = model_info
            prefixed = f"{provider_name}/{model_id}"
            flat.setdefault(prefixed, model_info)
    return flat


def _find_spec_in_models_dev(
    model_id: str, models_dev: dict[str, Any], provider: str | None = None
) -> dict[str, Any] | None:
    model_id_lower = model_id.lower()
    p_lower = provider.lower() if provider else None

    # 1. Provider-prefixed check if provider given
    if p_lower:
        prefixed = f"{p_lower}/{model_id_lower}"
        if prefixed in models_dev and isinstance(models_dev[prefixed], dict):
            return models_dev[prefixed]

    # 2. Check exact key match in models_dev
    if model_id_lower in models_dev and isinstance(models_dev[model_id_lower], dict):
        return models_dev[model_id_lower]
    if model_id in models_dev and isinstance(models_dev[model_id], dict):
        return models_dev[model_id]

    # 3. Check stripped free / preview / latest suffix
    for suffix in ("-free", "_free", "-preview", "-latest"):
        if model_id_lower.endswith(suffix):
            stem = model_id_lower[: -len(suffix)]
            if stem in models_dev and isinstance(models_dev[stem], dict):
                return models_dev[stem]
            if p_lower and f"{p_lower}/{stem}" in models_dev:
                return models_dev[f"{p_lower}/{stem}"]

    # 4. Strip vendor / organization prefix
    if "/" in model_id_lower:
        bare = model_id_lower.split("/", 1)[1]
        if bare in models_dev and isinstance(models_dev[bare], dict):
            return models_dev[bare]

    # 5. Nested provider structure check and fallback scan
    for key, spec in models_dev.items():
        if not isinstance(spec, dict):
            continue
        models_sub = spec.get("models")
        if isinstance(models_sub, dict):
            for sub_id, sub_spec in models_sub.items():
                if isinstance(sub_spec, dict):
                    sub_id_lower = sub_id.lower()
                    if sub_id_lower == model_id_lower:
                        return sub_spec
                    if "/" in sub_id_lower and sub_id_lower.split("/", 1)[1] == model_id_lower:
                        return sub_spec

        key_lower = key.lower()
        if key_lower == model_id_lower:
            return spec
        if "/" in key_lower:
            parts = key_lower.split("/", 1)
            if parts[1] == model_id_lower:
                return spec
    return None


def _parse_models(
    raw_models: list[dict[str, Any]],
    models_dev: dict[str, Any] | None = None,
    provider: str | None = None,
) -> list[DynamicModelEntry]:
    explicit_models_dev = models_dev is not None
    if models_dev is None:
        models_dev = _read_models_dev_sync()

    entries: list[DynamicModelEntry] = []
    for raw_entry in raw_models:
        raw = _flatten_entry(raw_entry)
        model_id = _entry_id(raw)
        if not model_id:
            continue
        # Codex flags catalog entries that cannot be used via the API.
        if raw.get("supported_in_api") is False:
            continue
        # Skip embedding / image-only models
        output_modalities = raw.get("output_modalities")
        if isinstance(output_modalities, list) and "image" in output_modalities:
            continue
        arch = raw.get("architecture")
        if isinstance(arch, dict):
            modalities = arch.get("output_modalities")
            if isinstance(modalities, list) and "image" in modalities and "text" not in modalities:
                continue

        prompt_cost, completion_cost, pricing_known = _parse_pricing(raw)
        name = _entry_name(raw, model_id)

        spec = _find_spec_in_models_dev(model_id, models_dev, provider=provider)

        # Provider-reported fields win; the models.dev spec is only a fallback
        # for providers that don't publish a given limit themselves.

        # 1. Context window
        raw_ctx = raw.get("context_length")
        context_window = int(raw_ctx) if raw_ctx else None
        if context_window is None and spec:
            spec_ctx = spec.get("limit", {}).get("context")
            context_window = int(spec_ctx) if spec_ctx else None

        # 2. Max output tokens
        raw_max = (
            raw.get("max_completion_tokens")
            or (raw.get("top_provider") or {}).get("max_completion_tokens")
            or raw.get("max_tokens")
        )
        max_tokens = int(raw_max) if raw_max else None
        if max_tokens is None and spec:
            spec_out = spec.get("limit", {}).get("output")
            max_tokens = int(spec_out) if spec_out else None

        if (provider or "").lower() == "freepi":
            # FreePi has no limits endpoint; take the numbers its client pins.
            from ctx.ai.oauth.freepi import FREEPI_MAX_OUTPUT_TOKENS, freepi_context_window

            context_window = freepi_context_window(model_id)
            max_tokens = FREEPI_MAX_OUTPUT_TOKENS

        if context_window and max_tokens and context_window - max_tokens <= 8192:
            max_tokens = safe_max_output_tokens(context_window)

        # 3. Supports thinking/reasoning — explicit provider signals win,
        # then the models.dev spec, then name heuristics.
        supports_params = raw.get("supported_parameters") or []
        supports_thinking = None
        for key in ("supports_reasoning", "reasoning"):
            if key in raw:
                supports_thinking = bool(raw[key])
                break
        if supports_thinking is None and (
            "reasoning" in supports_params or "reasoning_effort" in supports_params
        ):
            supports_thinking = True
        raw_ro_early = raw.get("reasoning_options") or (
            raw.get("opencode", {}).get("reasoning_options")
            if isinstance(raw.get("opencode"), dict)
            else None
        )
        if supports_thinking is None and raw_ro_early:
            supports_thinking = True
        if supports_thinking is None and spec and "reasoning" in spec:
            supports_thinking = bool(spec.get("reasoning"))
        if supports_thinking is None:
            model_id_lower = model_id.lower()
            supports_thinking = bool("thinking" in model_id_lower or "reasoning" in model_id_lower)

        # 3b. Reasoning-effort detection — provider's own options win.
        thinking_level_map = None
        if raw_ro_early:
            thinking_level_map = parse_models_dev_reasoning_options(
                raw_ro_early, max_tokens=max_tokens
            )
        if thinking_level_map is None and spec:
            thinking_level_map = parse_models_dev_reasoning_options(
                spec.get("reasoning_options"), max_tokens=max_tokens
            )
        if thinking_level_map is None and not explicit_models_dev:
            from ctx.ai.context_length import context_length_manager

            lims = context_length_manager.get_limits(model_id, provider=provider)
            if lims.thinking_level_map:
                thinking_level_map = lims.thinking_level_map
                if not supports_thinking:
                    supports_thinking = True
        if thinking_level_map and not supports_thinking:
            supports_thinking = True

        # 4. Supports images — provider's own modality list wins.
        supports_images = None
        arch_modalities = None
        if isinstance(arch, dict):
            arch_modalities = arch.get("input_modalities")
        raw_modalities = (
            arch_modalities if arch_modalities is not None else raw.get("input_modalities")
        )
        if isinstance(raw_modalities, list):
            supports_images = "image" in raw_modalities
        if supports_images is None and spec:
            input_modalities = spec.get("modalities", {}).get("input", [])
            if input_modalities:
                supports_images = "image" in input_modalities
        if supports_images is None:
            supports_images = _supports_images(raw)

        # A provider-reported is_free wins in both directions (DeepAI marks
        # zero-Theos models free and metered ones not); otherwise fall back to
        # the pricing/name heuristic.
        reported_free = raw.get("is_free")
        if not isinstance(reported_free, bool):
            # FreePi marks the ad-funded lane as access/free rather than is_free.
            from ctx.ai import model_fetcher as _fetcher

            reported_free = _fetcher._reported_free(raw)
        if isinstance(reported_free, bool):
            is_free = reported_free
        else:
            is_free = _is_free_model(name, prompt_cost, completion_cost, pricing_known)

        entry = DynamicModelEntry(
            id=model_id,
            name=name,
            context_window=context_window,
            max_tokens=max_tokens,
            supports_images=supports_images,
            supports_thinking=supports_thinking,
            thinking_level_map=thinking_level_map,
            is_free=is_free,
            pricing_known=pricing_known,
            hidden=raw.get("visibility") == "hide",
            api=_entry_api(raw),
            raw=raw,
        )
        entries.append(entry)
    return entries


async def _async_fetch_catalog(
    config: DynamicProviderConfig,
    *,
    api_key: str | None,
    force: bool = False,
    client: aiohttp.ClientSession | None = None,
    models_dev: dict[str, Any] | None = None,
) -> CachedCatalog:
    """Fetch the live model list for a single provider, refreshing the cache.

    Prefer passing a shared ``client`` and ``models_dev`` when fetching in batch.
    """
    if not force:
        cached = _read_cache(config.name)
        if cached and (time.time() - cached.fetched_at) < CACHE_TTL_SECONDS:
            return cached

    if not api_key and not config.api_key_optional and not config.openmodelendpoint:
        cached = _read_cache(config.name)
        if cached:
            return cached
        raise RuntimeError(
            f"No API key found for {config.name}. "
            f"Set {config.env_var} or /login for this provider."
        )

    headers = {"Accept": "application/json", **config.headers}
    if api_key:
        # DeepAI uses "Api-Key" instead of "Authorization: Bearer" and requires
        # custom X-DeepAI-Code-* headers — build them here to keep the credential
        # module as the single source of truth for the lane protocol.
        if config.name == "deepai":
            try:
                from ctx.ai.oauth.deepai import DeepAICredentials, build_headers, get_machine_id

                creds = DeepAICredentials(api_key=api_key, machine_id=get_machine_id())
                headers = build_headers(creds)
            except Exception:  # noqa: BLE001
                # Fallback: use Api-Key header at minimum
                headers["Api-Key"] = api_key
        else:
            headers["Authorization"] = f"Bearer {api_key}"

    base = config.base_url.rstrip("/")
    endpoint = config.models_endpoint or "/models"
    # ensure leading slash
    if not endpoint.startswith("/"):
        endpoint = "/" + endpoint
    url = f"{base}{endpoint}"

    async def _fetch(
        c: aiohttp.ClientSession,
    ) -> tuple[int, str, Any, json.JSONDecodeError | None]:
        async with c.get(url, headers=headers, allow_redirects=False) as response:
            raw = await response.read()
            payload: Any = None
            json_error: json.JSONDecodeError | None = None
            try:
                payload = json.loads(raw)
            except json.JSONDecodeError as exc:
                json_error = exc
            return response.status, response.reason or "", payload, json_error

    status = 0
    reason = ""
    payload: Any = None
    json_error: json.JSONDecodeError | None = None
    if client is not None:
        try:
            status, reason, payload, json_error = await _fetch(client)
        except (aiohttp.ClientError, TimeoutError) as exc:
            cached = _read_cache(config.name)
            if cached:
                logger.debug("Falling back to stale cache for %s: %s", config.name, exc)
                return cached
            raise RuntimeError(f"Network error fetching models for {config.name}: {exc}") from exc
    else:
        try:
            async with _new_client_session() as _client:
                status, reason, payload, json_error = await _fetch(_client)
        except (aiohttp.ClientError, TimeoutError) as exc:
            cached = _read_cache(config.name)
            if cached:
                logger.debug("Falling back to stale cache for %s: %s", config.name, exc)
                return cached
            raise RuntimeError(f"Network error fetching models for {config.name}: {exc}") from exc

    if status == 401 or status == 403:
        cached = _read_cache(config.name)
        if cached:
            logger.debug("Auth error fetching %s; using cached snapshot", config.name)
            return cached
        error_detail = ""
        if isinstance(payload, dict):
            raw_error = payload.get("error") or payload.get("message", "")
            if isinstance(raw_error, dict):
                error_detail = raw_error.get("message", "")
            elif isinstance(raw_error, str):
                error_detail = raw_error
        elif isinstance(payload, str):
            error_detail = payload
        if error_detail:
            raise RuntimeError(
                f"Authentication error for {config.name}: {error_detail}. "
                f"Set {config.env_var} or /login for this provider."
            )
        raise RuntimeError(
            f"Authentication failed for {config.name}. "
            f"Set {config.env_var} or /login for this provider."
        )

    if status >= 500:
        cached = _read_cache(config.name)
        if cached:
            return cached
        raise RuntimeError(f"Server error {status} fetching models for {config.name}")

    if not 200 <= status < 400:
        cached = _read_cache(config.name)
        if cached:
            return cached
        raise RuntimeError(f"Failed to fetch models for {config.name}: {status} {reason}")

    if json_error is not None:
        cached = _read_cache(config.name)
        if cached:
            return cached
        raise RuntimeError(
            f"Invalid JSON from {config.name} /models: {json_error}"
        ) from json_error

    raw_models = _raw_model_list(payload, config.response_format)
    if not raw_models:
        cached = _read_cache(config.name)
        if cached:
            return cached
        raise RuntimeError(f"No models returned by {config.name} /models")

    # DeepAI returns a non-standard format: contextWindow, maxTokens, reasoning,
    # input (list), premier (bool), theosPerRequest (string). Normalize to the
    # standard shape _parse_models expects.
    if config.name == "deepai":
        raw_models = _normalize_deepai_models(raw_models)

    if models_dev is None:
        models_dev = await _fetch_models_dev(client)

    catalog = CachedCatalog(
        provider=config.name,
        fetched_at=time.time(),
        models=_parse_models(raw_models, models_dev, provider=config.name),
    )
    # Register DeepAI context limits so they override the generic models.dev catalog
    if config.name == "deepai":
        try:
            from ctx.ai.oauth.deepai import register_deepai_model_limits

            register_deepai_model_limits()
        except Exception as exc:  # noqa: BLE001
            logger.debug("Error registering deepai model limits: %s", exc)
    _write_cache(catalog)
    return catalog


# Public synchronous entry points
# -----------------------------------------------------------------------------


def _resolve_api_key(config: DynamicProviderConfig) -> str | None:
    # Delegate to the auth module so the env-var/stored-key priority lives in
    # exactly one place. Providers with api_key_optional (e.g. ollama) end
    # up with no key here; the caller is responsible for skipping the
    # Authorization header in that case.
    from ctx.ai.oauth.dynamic import get_dynamic_api_key

    return get_dynamic_api_key(config.name)


def get_provider_models(provider: str, *, force_refresh: bool = False) -> list[DynamicModelEntry]:
    """Return the cached/fetched model list for a single provider (sync)."""
    _ensure_dynamic_providers()
    config = DYNAMIC_PROVIDERS.get(provider)
    if config is None:
        return []

    # If not forcing a refresh, return cached models if they exist.
    # In an active event loop (like the Textual app), we must avoid blocking/asyncio.run()
    # and always return the cache.
    if not force_refresh:
        cached = _read_cache(config.name)
        if cached:
            try:
                asyncio.get_running_loop()
                return list(cached.models)
            except RuntimeError:
                # No running loop, fallback to TTL check
                if (time.time() - cached.fetched_at) < CACHE_TTL_SECONDS:
                    return list(cached.models)

    api_key = _resolve_api_key(config)
    try:
        catalog = asyncio.run(_async_fetch_catalog(config, api_key=api_key, force=force_refresh))
    except RuntimeError as exc:
        logger.debug("Provider %s unavailable: %s", provider, exc)
        # Fallback to cache on error
        cached = _read_cache(config.name)
        if cached:
            return list(cached.models)
        return []
    return list(catalog.models)


async def aget_provider_models(
    provider: str,
    *,
    force_refresh: bool = False,
    client: aiohttp.ClientSession | None = None,
    models_dev: dict[str, Any] | None = None,
) -> list[DynamicModelEntry]:
    """Async variant of :func:`get_provider_models`."""
    _ensure_dynamic_providers()
    config = DYNAMIC_PROVIDERS.get(provider)
    if config is None:
        return []
    api_key = _resolve_api_key(config)
    catalog = await _async_fetch_catalog(
        config, api_key=api_key, force=force_refresh, client=client, models_dev=models_dev
    )
    return list(catalog.models)


def refresh_provider(provider: str) -> int:
    """Force-refresh a single provider's cache. Returns number of models cached."""
    from ctx.ai.models import invalidate_all_models_cache

    invalidate_all_models_cache()
    _ensure_dynamic_providers()
    config = DYNAMIC_PROVIDERS.get(provider)
    if config is None:
        raise ValueError(f"Unknown dynamic provider: {provider}")
    api_key = _resolve_api_key(config)
    catalog = asyncio.run(_async_fetch_catalog(config, api_key=api_key, force=True))
    return len(catalog.models)


def refresh_all_providers() -> dict[str, int]:
    """Force-refresh every known dynamic provider. Returns {name: model_count}."""
    from ctx.ai.models import invalidate_all_models_cache

    invalidate_all_models_cache()
    _ensure_dynamic_providers()
    providers = list(DYNAMIC_PROVIDERS.items())
    if not providers:
        return {}

    async def _run() -> dict[str, int]:
        async with _new_client_session() as client:
            models_dev = await _fetch_models_dev(client)
            semaphore = asyncio.Semaphore(MAX_CONCURRENT_FETCHES)

            async def _one(name: str, config: DynamicProviderConfig) -> tuple[str, int]:
                async with semaphore:
                    api_key = _resolve_api_key(config)
                    try:
                        catalog = await _async_fetch_catalog(
                            config,
                            api_key=api_key,
                            force=True,
                            client=client,
                            models_dev=models_dev,
                        )
                        return name, len(catalog.models)
                    except RuntimeError as exc:
                        logger.debug("Skipping %s during refresh: %s", name, exc)
                        return name, 0

            return dict(await asyncio.gather(*(_one(name, cfg) for name, cfg in providers)))

    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(_run())
    else:
        # If already in an event loop (TUI), we cannot block with `asyncio.run`.
        # Fall back to a simpler sequential sync refresh to avoid crashing the UI.
        results: dict[str, int] = {}
        for name, config in providers:
            api_key = _resolve_api_key(config)
            try:
                catalog = asyncio.run(_async_fetch_catalog(config, api_key=api_key, force=True))
            except RuntimeError as exc:
                logger.debug("Skipping %s during refresh: %s", name, exc)
                results[name] = 0
                continue
            results[name] = len(catalog.models)
        return results


# =================================================================================================
# Integration with the static MODELS table
# =================================================================================================


def _model_api(entry: DynamicModelEntry, config: DynamicProviderConfig) -> ApiType:
    """The transport for one model: its own override, else the provider's."""
    if entry.api:
        try:
            return ApiType(entry.api)
        except ValueError:
            pass
    return config.api


def _to_static_model(
    provider: str, entry: DynamicModelEntry, *, cline_free_ids: set[str] | None = None
) -> Model:
    _ensure_dynamic_providers()
    config = DYNAMIC_PROVIDERS[provider]

    # Start with entry values
    max_tokens = entry.max_tokens
    supports_images = entry.supports_images
    supports_thinking = entry.supports_thinking
    context_window = entry.context_window
    is_free = entry.is_free
    # cline: free list overrides pricing heuristic (exact match)
    # cline_free_ids is passed from the loop scope when available to avoid
    # per-model I/O; fallback to process-wide cache.
    if provider == "cline":
        try:
            free_ids = cline_free_ids if cline_free_ids is not None else _get_cline_free_ids()
            if entry.id in free_ids:
                is_free = True
        except Exception:  # noqa: BLE001
            logger.debug("cline free-id lookup failed", exc_info=True)

    from ctx.ai.context_length import context_length_manager

    limits = context_length_manager.get_limits(entry.id, provider=provider)
    is_matched = (
        limits.context > 0
        or limits.output > 0
        or limits.supports_reasoning
        or limits.thinking_level_map is not None
        or entry.id in context_length_manager._limits
    )

    if is_matched:
        if context_window is None or context_window == 0:
            context_window = limits.context
        if max_tokens is None or max_tokens == 0:
            max_tokens = limits.output
        if not supports_thinking:
            supports_thinking = limits.supports_reasoning
        if not supports_images:
            supports_images = limits.supports_vision
        if context_window and max_tokens and context_window - max_tokens <= 8192:
            max_tokens = safe_max_output_tokens(context_window)

        supports_tools = limits.supports_tools
        supports_audio = limits.supports_audio
        thinking_level_map = entry.thinking_level_map or limits.thinking_level_map
    else:
        if context_window and max_tokens and context_window - max_tokens <= 8192:
            max_tokens = safe_max_output_tokens(context_window)
        # No catalog limits for this model: the provider entry is the only
        # place a per-model vision override can come from.
        if not supports_images:
            from ctx.ai.provider_catalog import get

            info = get(provider)
            supports_images = bool(info and info.sees_images(entry.id))
        supports_tools = True
        supports_audio = False
        thinking_level_map = entry.thinking_level_map

    if thinking_level_map and not supports_thinking:
        supports_thinking = True

    return Model(
        id=entry.id,
        provider=provider,
        # A per-model endpoint override wins: some gateways serve different
        # models on different transports (DeepAI: /responses vs /chat/
        # completions).
        api=_model_api(entry, config),
        base_url=config.base_url,
        max_tokens=max_tokens,
        supports_images=supports_images,
        supports_thinking=supports_thinking,
        thinking_level_map=thinking_level_map,
        context_window=context_window,
        supports_tools=supports_tools,
        supports_audio=supports_audio,
        is_free=is_free,
        hidden=entry.hidden,
    )


async def _aget_all_dynamic_models(force_refresh: bool = False) -> list[Model]:
    """Async batch fetch of all dynamic models."""
    _ensure_dynamic_providers()
    providers = list(DYNAMIC_PROVIDERS.keys())
    if not providers:
        return []

    async with _new_client_session() as client:
        models_dev = await _fetch_models_dev(client)
        semaphore = asyncio.Semaphore(MAX_CONCURRENT_FETCHES)

        async def _one(name: str) -> tuple[str, list[DynamicModelEntry]]:
            async with semaphore:
                try:
                    entries = await aget_provider_models(
                        name, force_refresh=force_refresh, client=client, models_dev=models_dev
                    )
                    return name, entries
                except RuntimeError as exc:
                    logger.debug("Skipping %s during model gather: %s", name, exc)
                    cached = _read_cache(name)
                    if cached:
                        return name, list(cached.models)
                    return name, []

        results = await asyncio.gather(*(_one(name) for name in providers))

    out: list[Model] = []
    for provider, entries in results:
        cids = _get_cline_free_ids() if provider == "cline" else None
        out.extend(_to_static_model(provider, e, cline_free_ids=cids) for e in entries)
    return out


def get_dynamic_models(force_refresh: bool = False) -> list[Model]:
    """Return all dynamic models converted to the static :class:`Model` shape."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(_aget_all_dynamic_models(force_refresh=force_refresh))
    else:
        # In an active event loop (TUI), avoid blocking/asyncio.run.
        # Use the existing sequential path instead, which is cache-friendly.
        _ensure_dynamic_providers()
        out: list[Model] = []
        for provider in DYNAMIC_PROVIDERS:
            cids = _get_cline_free_ids() if provider == "cline" else None
            for entry in get_provider_models(provider, force_refresh=force_refresh):
                out.append(_to_static_model(provider, entry, cline_free_ids=cids))
        return out


def find_dynamic_model(model_id: str, provider: str | None = None) -> Model | None:
    """Look up a single model in the dynamic catalog (cache-only, sync)."""
    _ensure_dynamic_providers()
    providers: list[str]
    if provider:
        if provider not in DYNAMIC_PROVIDERS:
            return None
        providers = [provider]
    else:
        providers = list(DYNAMIC_PROVIDERS)

    for name in providers:
        cached = _read_cache(name)
        if cached is None:
            continue
        cids = _get_cline_free_ids() if name == "cline" else None
        for entry in cached.models:
            if entry.id == model_id:
                return _to_static_model(name, entry, cline_free_ids=cids)
    return None


def get_dynamic_provider_headers(provider: str) -> dict[str, str]:
    """Return the default headers a provider requires (e.g. Kilo banner)."""
    _ensure_dynamic_providers()
    config = DYNAMIC_PROVIDERS.get(provider)
    return dict(config.headers) if config else {}


async def _aget_all_dynamic_model_ids(force_refresh: bool = False) -> dict[str, list[str]]:
    """Async batch fetch of all dynamic model ids."""
    _ensure_dynamic_providers()
    providers = list(DYNAMIC_PROVIDERS.keys())
    if not providers:
        return {}

    async with _new_client_session() as client:
        models_dev = await _fetch_models_dev(client)
        semaphore = asyncio.Semaphore(MAX_CONCURRENT_FETCHES)

        async def _one(name: str) -> tuple[str, list[str]]:
            async with semaphore:
                try:
                    entries = await aget_provider_models(
                        name, force_refresh=force_refresh, client=client, models_dev=models_dev
                    )
                    return name, [m.id for m in entries]
                except RuntimeError as exc:
                    logger.debug("Skipping %s during id gather: %s", name, exc)
                    cached = _read_cache(name)
                    if cached:
                        return name, [m.id for m in cached.models]
                    return name, []

        return dict(await asyncio.gather(*(_one(name) for name in providers)))


def get_dynamic_model_ids(force_refresh: bool = False) -> dict[str, list[str]]:
    """Return ``{provider: [model_id, ...]}`` for the dynamic catalog."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(_aget_all_dynamic_model_ids(force_refresh=force_refresh))
    else:
        _ensure_dynamic_providers()
        result: dict[str, list[str]] = {}
        for provider in DYNAMIC_PROVIDERS:
            result[provider] = [
                m.id for m in get_provider_models(provider, force_refresh=force_refresh)
            ]
        return result


async def _aget_all_models_with_dynamic(force_refresh: bool = False) -> list[Model]:
    if force_refresh:
        await _aget_all_dynamic_models(force_refresh=True)
    from ctx.ai.models import dedupe_models
    from ctx.ai.provider_catalog import get_all_catalog_models

    return dedupe_models(get_all_catalog_models())


def get_all_models_with_dynamic(force_refresh: bool = False) -> list[Model]:
    """Return the catalog merged with freshly-fetched dynamic models.

    Historically this appended ``get_dynamic_models`` on top of
    ``get_all_catalog_models``, duplicating every dynamic entry. The
    duplication is now removed: ``get_all_catalog_models`` is the single
    source of truth (it already reads the model_fetcher cache). When
    ``force_refresh`` is requested we refresh the dynamic cache first.
    """
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(_aget_all_models_with_dynamic(force_refresh=force_refresh))
    else:
        if force_refresh:
            get_dynamic_models(force_refresh=True)
        from ctx.ai.models import dedupe_models
        from ctx.ai.provider_catalog import get_all_catalog_models

        return dedupe_models(get_all_catalog_models())


__all__ = [
    "CACHE_DIR_NAME",
    "CACHE_TTL_SECONDS",
    "DYNAMIC_PROVIDERS",
    "FETCH_TIMEOUT_SECONDS",
    "CachedCatalog",
    "DynamicModelEntry",
    "DynamicProviderConfig",
    "aget_provider_models",
    "find_dynamic_model",
    "get_all_models_with_dynamic",
    "get_cache_dir",
    "get_dynamic_model_ids",
    "get_dynamic_models",
    "get_dynamic_provider",
    "get_dynamic_provider_headers",
    "get_provider_models",
    "refresh_all_providers",
    "refresh_provider",
    "register_dynamic_provider",
]
