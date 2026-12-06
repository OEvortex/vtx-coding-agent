"""Load LLM provider catalog from provider.yaml.

Clients can add their own providers without editing this file:

* Drop a YAML file into ``~/.ctx/providers/*.yaml`` (same schema as a single
  ``providers`` entry). Files are auto-loaded on first catalog access.
* Or call :func:`register_custom_provider` from Python before the first lookup.

Custom providers are merged into the real catalog, so they're visible to
:func:`get`, :func:`list_providers`, :func:`find_model`,
:func:`detect_provider_from_env`, and the dynamic model fetcher.
"""

from __future__ import annotations

import fnmatch
import logging
import os
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from ctx.ai.models import ApiType, Model

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ModelParserConfig:
    array_path: str = "data"
    id_field: str = "id"
    name_field: str = "name"
    context_field: str = "context_length"
    output_field: str = "max_completion_tokens"
    cooldown_minutes: int = 60
    flatten_field: str | None = None


@dataclass(frozen=True)
class ProviderInfo:
    slug: str
    display_name: str
    description: str
    family: str
    api: str | None = None
    base_url: str | None = None
    api_key_env: str | None = None
    known_models: tuple[str, ...] = ()
    supports_tools: bool = True
    supports_vision: bool = False
    #: Models that see images on a provider whose default is text-only, e.g.
    #: junie serves Qwen (text) and GPT-6 Luna (vision) behind one slug.
    #: Entries match the full model id, its bare name, or an ``fnmatch`` glob.
    vision_models: tuple[str, ...] = ()
    api_key_optional: bool = False
    is_local: bool = False
    max_tokens: int | None = None
    supports_thinking: bool = False
    fetch_models: bool = False
    models_endpoint: str = "/models"
    headers: dict[str, str] = field(default_factory=dict)
    openmodelendpoint: bool = False
    model_parser: ModelParserConfig = field(default_factory=ModelParserConfig)

    def sees_images(self, model_id: str) -> bool:
        """Whether ``model_id`` accepts image input on this provider."""
        if self.supports_vision:
            return True
        if not self.vision_models or not model_id:
            return False
        name = model_id.strip().lower()
        bare = name.split("/", 1)[-1]
        for pattern in self.vision_models:
            rule = pattern.strip().lower()
            if rule in (name, bare):
                return True
            if any(ch in rule for ch in "*?[") and (
                fnmatch.fnmatch(name, rule) or fnmatch.fnmatch(bare, rule)
            ):
                return True
        return False


_YAML_PATH = Path(__file__).parent / "provider.yaml"
_cache: dict[str, ProviderInfo] | None = None
_order_cache: list[str] | None = None

# Custom providers registered at runtime (highest precedence).
_custom_cache: dict[str, ProviderInfo] = {}

# Slugs contributed by the providers *files*, as opposed to a runtime
# :func:`register_custom_provider` call. A reload re-reads the files and must
# drop a provider whose file was deleted, while keeping one an extension (or a
# test) registered from Python.
_file_provider_slugs: set[str] = set()


def _parse_entry(entry: dict) -> ProviderInfo:
    """Build a :class:`ProviderInfo` from a raw catalog dict entry."""
    slug = entry["slug"]
    parser_data = entry.get("model_parser") or {}
    parser = ModelParserConfig(
        array_path=parser_data.get("array_path", "data"),
        id_field=parser_data.get("id_field", "id"),
        name_field=parser_data.get("name_field", "name"),
        context_field=parser_data.get("context_field", "context_length"),
        output_field=parser_data.get("output_field", "max_completion_tokens"),
        cooldown_minutes=parser_data.get("cooldown_minutes", 60),
        flatten_field=parser_data.get("flatten_field"),
    )
    return ProviderInfo(
        slug=slug,
        display_name=entry.get("display_name", slug),
        description=entry.get("description", ""),
        family=entry["family"],
        api=entry.get("api"),
        base_url=entry.get("base_url"),
        api_key_env=entry.get("api_key_env"),
        known_models=tuple(entry.get("known_models", [])),
        supports_tools=entry.get("supports_tools", True),
        supports_vision=entry.get("supports_vision", False),
        vision_models=tuple(entry.get("vision_models", [])),
        api_key_optional=entry.get("api_key_optional", False),
        is_local=entry.get("is_local", False),
        max_tokens=entry.get("max_tokens"),
        supports_thinking=entry.get("supports_thinking", False),
        fetch_models=entry.get("fetch_models", False),
        models_endpoint=entry.get("models_endpoint", "/models"),
        headers=entry.get("headers") or {},
        openmodelendpoint=entry.get("openmodelendpoint", False),
        model_parser=parser,
    )


def _load_raw_yaml() -> dict:
    # 1. Try importlib.resources (handles zip/uv-tool/installed packages)
    try:
        from importlib import resources

        text = resources.files("ctx.ai").joinpath("provider.yaml").read_text(encoding="utf-8")
        data = yaml.safe_load(text)
        if isinstance(data, dict) and "providers" in data:
            return data
    except Exception:  # noqa: BLE001
        logger.debug("provider.yaml load via ctx.ai resources failed", exc_info=True)

    # 2. Try importlib.resources under legacy ctx.llm
    try:
        from importlib import resources

        text = resources.files("ctx.llm").joinpath("provider.yaml").read_text(encoding="utf-8")
        data = yaml.safe_load(text)
        if isinstance(data, dict) and "providers" in data:
            return data
    except Exception:  # noqa: BLE001
        logger.debug("provider.yaml load via ctx.llm resources failed", exc_info=True)

    # 3. Try relative to __file__ and sibling/parent dirs
    candidates = [
        _YAML_PATH,
        Path(__file__).parent.parent / "llm" / "provider.yaml",
        Path(__file__).parent.parent / "ai" / "provider.yaml",
    ]
    for p in candidates:
        try:
            if p.is_file():
                with open(p, encoding="utf-8") as f:
                    data = yaml.safe_load(f)
                if isinstance(data, dict) and "providers" in data:
                    return data
        except Exception:  # noqa: BLE001
            logger.debug("provider.yaml load via %s failed", p, exc_info=True)

    return {}


def is_oauth_provider(slug: str) -> bool:
    """Whether ``slug`` is a builtin OAuth-backed provider (cline, codex, ...)."""
    return slug in _get_builtin_oauth_providers()


def _junie_headers() -> dict[str, str]:
    """Junie/ingrazzio client + license headers, or bare defaults if unavailable."""
    try:
        from ctx.ai.oauth.junie import junie_provider_headers

        return junie_provider_headers()
    except Exception:  # noqa: BLE001
        return {"User-Agent": "junie-cli:26.11.3", "X-LLM-Model": "openai"}


def _freepi_headers() -> dict[str, str]:
    """FreePi client headers: the CLI's version and the ``pi`` user agent.

    ``x-client-version`` only picks the creative layout, but the ``User-Agent``
    is the free lane: the server charges a completion against the day's
    allowance unless it looks like the pi SDK, which is why ``particle`` and
    the other "Free Unlimited" models were billing credits from CTX.
    """
    headers = {"x-client-version": "0.6.30", "x-session-id": "ctx"}
    try:
        from ctx.ai.oauth.freepi import CLIENT_VERSION, freepi_user_agent

        headers["x-client-version"] = CLIENT_VERSION
        headers["User-Agent"] = freepi_user_agent()
    except Exception:  # noqa: BLE001
        headers["User-Agent"] = "pi"
    return headers


def _get_builtin_oauth_providers() -> dict[str, ProviderInfo]:
    copilot_headers = {
        "User-Agent": "GitHubCopilotChat/0.35.0",
        "Editor-Version": "vscode/1.107.0",
        "Editor-Plugin-Version": "copilot-chat/0.35.0",
        "Copilot-Integration-Id": "vscode-chat",
    }
    return {
        "github-copilot": ProviderInfo(
            slug="github-copilot",
            display_name="GitHub Copilot",
            description="GitHub Copilot OAuth provider.",
            family="openai_compat",
            base_url="https://api.individual.githubcopilot.com",
            api_key_env="GITHUB_TOKEN",
            known_models=(
                "gpt-4o",
                "gpt-4o-mini",
                "claude-3.5-sonnet",
                "claude-3.7-sonnet",
                "o1",
                "o1-mini",
                "o3-mini",
            ),
            supports_tools=True,
            supports_vision=True,
            supports_thinking=True,
            fetch_models=True,
            models_endpoint="/models",
            headers=copilot_headers,
        ),
        "cline": ProviderInfo(
            slug="cline",
            display_name="Cline",
            description="Cline (WorkOS) OAuth provider.",
            family="openai_compat",
            base_url="https://api.cline.bot/api/v1",
            api_key_env="CLINE_API_KEY",
            known_models=(),
            supports_tools=True,
            supports_vision=True,
            supports_thinking=True,
            fetch_models=True,
            models_endpoint="/models",
            headers={
                "HTTP-Referer": "https://cline.bot",
                "X-Title": "Cline",
                "X-IS-MULTIROOT": "false",
                "X-CLIENT-TYPE": "cline-sdk",
                "X-CLIENT-VERSION": "3.0.0",
                "X-PLATFORM": "linux",
                "X-PLATFORM-VERSION": "3.0.0",
                "User-Agent": "Cline/3.0.0",
            },
        ),
        "codex": ProviderInfo(
            slug="codex",
            display_name="OpenAI Codex",
            description="OpenAI Codex OAuth provider.",
            family="openai_compat",
            api="openai-responses",
            base_url="https://chatgpt.com/backend-api/codex",
            api_key_env="OPENAI_API_KEY",
            known_models=(
                "gpt-6-astra",
                "gpt-5.6-sol",
                "gpt-5.6-terra",
                "gpt-5.6-luna",
                "gpt-daybreak-blue-latest",
                "gpt-daybreak-red-latest",
                "gpt-5.5",
                "gpt-5.4",
                "gpt-5.4-mini",
                "gpt-5.2",
                "codex-auto-review",
            ),
            supports_tools=True,
            supports_vision=True,
            supports_thinking=True,
            fetch_models=True,
            models_endpoint="/models?client_version=0.167.1",
            headers={},
        ),
        "devin": ProviderInfo(
            slug="devin",
            display_name="Devin",
            description="Devin CLI (Cognition) session provider.",
            family="devin",
            api="devin",
            base_url="https://server.codeium.com",
            api_key_env="WINDSURF_API_KEY",
            known_models=(),
            supports_tools=True,
            supports_vision=True,
            supports_thinking=True,
            fetch_models=True,
            models_endpoint="/exa.api_server_pb.ApiServerService/GetCascadeModelConfigs",
            headers={},
        ),
        "freepi": ProviderInfo(
            slug="freepi",
            display_name="FreePi",
            description="FreePi (freepi.ai) OAuth provider.",
            family="openai_compat",
            base_url="https://api.freepi.ai/v1",
            api_key_env="FREEPI_API_KEY",
            known_models=(),
            supports_tools=True,
            supports_vision=True,
            supports_thinking=True,
            fetch_models=True,
            # The fetcher collapses "/v1/../client-version" -> "/client-version".
            models_endpoint="/../client-version",
            # Kept level with ``ctx.ai.oauth.freepi.CLIENT_VERSION``: the server
            # gates on this to pick a creative layout, never on the build.
            headers=_freepi_headers(),
        ),
        "junie": ProviderInfo(
            slug="junie",
            display_name="Junie (JetBrains)",
            description="Junie CLI / JetBrains Junie Lite free tier (GPT-6 Luna).",
            family="openai_compat",
            api="openai-responses",
            base_url="https://ingrazzio-cloud-prod.labs.jb.gg/v1",
            api_key_env="JUNIE_API_KEY",
            known_models=("gpt-6-luna",),
            supports_tools=True,
            supports_vision=False,
            vision_models=("gpt-6-luna",),
            supports_thinking=True,
            fetch_models=True,
            models_endpoint="/models",
            headers=_junie_headers(),
        ),
    }


_BUILTIN_CACHE: dict[str, ProviderInfo] | None = None


def _load_builtin() -> dict[str, ProviderInfo]:
    global _BUILTIN_CACHE
    if _BUILTIN_CACHE is not None:
        return _BUILTIN_CACHE
    data = _load_raw_yaml()
    providers = {e["slug"]: _parse_entry(e) for e in data.get("providers", [])}
    for slug, info in _get_builtin_oauth_providers().items():
        if slug not in providers:
            providers[slug] = info
    _BUILTIN_CACHE = providers
    return providers


def _get_order() -> list[str]:
    global _order_cache
    if _order_cache is not None:
        return _order_cache
    _ensure_custom_files_loaded()
    data = _load_raw_yaml()
    _order_cache = [e["slug"] for e in data.get("providers", [])]
    for slug in _get_builtin_oauth_providers():
        if slug not in _order_cache:
            _order_cache.append(slug)
    # Append slugs of runtime-registered custom providers not already present.
    for slug in _custom_cache:
        if slug not in _order_cache:
            _order_cache.append(slug)
    return _order_cache


DEFAULT_PROVIDER_SLUG = "openai"


def get(slug: str) -> ProviderInfo | None:
    _ensure_custom_files_loaded()
    return _load().get(slug)


def list_providers() -> list[ProviderInfo]:
    order = _get_order()
    providers = _load()
    return [providers[s] for s in order if s in providers]


def detect_provider_from_env() -> ProviderInfo:
    providers = _load()
    order = _get_order()

    explicit = os.getenv("CTX_PROVIDER", "").strip().lower()
    if explicit and explicit in providers:
        return providers[explicit]

    for slug in order:
        p = providers[slug]
        if p.is_local:
            continue
        if p.api_key_env and os.getenv(p.api_key_env):
            return p

    # Check OAuth-backed providers by probing their credential file
    for slug in order:
        p = providers[slug]
        if p.is_local:
            continue
        if slug == "cline":
            try:
                from ctx.ai.oauth.cline import is_cline_logged_in

                if is_cline_logged_in():
                    return p
            except Exception:  # noqa: BLE001
                logger.debug("cline login probe failed", exc_info=True)
        elif slug in ("github-copilot", "copilot"):
            try:
                from ctx.ai.oauth.copilot import is_copilot_logged_in

                if is_copilot_logged_in():
                    return p
            except Exception:  # noqa: BLE001
                logger.debug("copilot login probe failed", exc_info=True)
        elif slug == "codex":
            try:
                from ctx.ai.oauth.codex import is_codex_logged_in

                if is_codex_logged_in():
                    return p
            except Exception:  # noqa: BLE001
                logger.debug("codex login probe failed", exc_info=True)
        elif slug == "devin":
            try:
                from ctx.ai.oauth.devin import is_devin_logged_in

                if is_devin_logged_in():
                    return p
            except Exception:  # noqa: BLE001
                logger.debug("devin login probe failed", exc_info=True)
        elif slug == "junie":
            try:
                from ctx.ai.oauth.junie import is_junie_logged_in

                if is_junie_logged_in():
                    return p
            except Exception:  # noqa: BLE001
                logger.debug("junie login probe failed", exc_info=True)

    for slug in order:
        p = providers[slug]
        if p.is_local and p.api_key_optional:
            return p

    return providers[DEFAULT_PROVIDER_SLUG]


def is_provider_configured(p: ProviderInfo) -> bool:
    if p.api_key_optional:
        return True
    if p.api_key_env and os.getenv(p.api_key_env):
        return True
    if p.slug == "cline":
        try:
            from ctx.ai.oauth.cline import is_cline_logged_in

            return is_cline_logged_in()
        except Exception:  # noqa: BLE001
            return False
    if p.slug in ("github-copilot", "copilot"):
        try:
            from ctx.ai.oauth.copilot import is_copilot_logged_in

            return is_copilot_logged_in()
        except Exception:  # noqa: BLE001
            return False
    if p.slug == "codex":
        try:
            from ctx.ai.oauth.codex import is_codex_logged_in

            return is_codex_logged_in()
        except Exception:  # noqa: BLE001
            return False
    if p.slug == "devin":
        try:
            from ctx.ai.oauth.devin import is_devin_logged_in

            return is_devin_logged_in()
        except Exception:  # noqa: BLE001
            return False
    if p.slug == "junie":
        try:
            from ctx.ai.oauth.junie import is_junie_logged_in

            return is_junie_logged_in()
        except Exception:  # noqa: BLE001
            return False
    from ctx.ai.oauth.dynamic import has_api_key

    if has_api_key(p.slug):
        return True
    return p.api_key_env is None


_FAMILY_TO_API: dict[str, ApiType] = {
    "openai_compat": ApiType(ApiType.OPENAI_SDK),
    "anthropic": ApiType(ApiType.ANTHROPIC),
    "devin": ApiType(ApiType.DEVIN),
}


def provider_api_type(p: ProviderInfo) -> ApiType:
    """Resolve a provider's transport ApiType.

    ``ProviderInfo.api`` (set per-entry in ``provider.yaml`` or by
    :func:`register_custom_provider`) wins; otherwise the ``family`` field
    decides. This is the single source of truth for slug -> ApiType.
    """
    if p.api:
        try:
            return ApiType(p.api)
        except ValueError:
            pass
    return _FAMILY_TO_API.get(p.family, ApiType(ApiType.OPENAI_SDK))


def _provider_info_to_model(p: ProviderInfo, model_id: str, *, enrich: bool = True) -> Model:
    api = provider_api_type(p)
    if not enrich:
        # Names only: no limits lookup. The model is enriched when it is picked.
        return Model(
            id=model_id,
            provider=p.slug,
            api=api,
            base_url=p.base_url or "",
            max_tokens=p.max_tokens,
            supports_images=p.sees_images(model_id),
            supports_thinking=p.supports_thinking,
            supports_tools=p.supports_tools,
        )

    from ctx.ai.context_length import context_length_manager

    limits = context_length_manager.get_limits(model_id, provider=p.slug)
    is_matched = (
        limits.context > 0
        or limits.output > 0
        or limits.supports_reasoning
        or limits.thinking_level_map is not None
        or model_id in context_length_manager._limits
    )

    if is_matched:
        max_tokens = limits.output
        # An explicit per-model allowlist beats the global catalog, which knows
        # the model but not which providers expose image input for it.
        supports_images = p.sees_images(model_id) if p.vision_models else limits.supports_vision
        supports_thinking = limits.supports_reasoning
        context_window = limits.context
        supports_tools = limits.supports_tools
        supports_audio = limits.supports_audio
        thinking_level_map = limits.thinking_level_map
    else:
        max_tokens = p.max_tokens
        supports_images = p.sees_images(model_id)
        supports_thinking = p.supports_thinking
        context_window = limits.context
        supports_tools = p.supports_tools
        supports_audio = False
        thinking_level_map = None

    if thinking_level_map and not supports_thinking:
        supports_thinking = True

    return Model(
        id=model_id,
        provider=p.slug,
        api=api,
        base_url=p.base_url or "",
        max_tokens=max_tokens,
        supports_images=supports_images,
        supports_thinking=supports_thinking,
        context_window=context_window,
        supports_tools=supports_tools,
        supports_audio=supports_audio,
        thinking_level_map=thinking_level_map,
    )


def get_all_catalog_models(*, enrich: bool = True) -> list[Model]:
    from ctx.ai.model_fetcher import get_fetched_models

    models: list[Model] = []
    for p in _load().values():
        fetched = get_fetched_models(p, enrich=enrich)
        if fetched:
            models.extend(fetched)
        else:
            for model_id in p.known_models:
                models.append(_provider_info_to_model(p, model_id, enrich=enrich))
    return models


def get_catalog_models_for(slug: str, *, enrich: bool = True) -> list[Model] | None:
    """The catalog for one provider, or ``None`` when ``slug`` is unknown.

    Building the whole catalog costs seconds (every provider's fetched list is
    materialised with its token limits), which is wasted work when a picker is
    scoped to a single provider. This is the same per-provider step
    :func:`get_all_catalog_models` runs, so both agree on the entries.

    ``enrich=False`` lists names without resolving any token limits.
    """
    from ctx.ai.model_fetcher import get_fetched_models

    provider = get(slug)
    if provider is None:
        return None
    fetched = get_fetched_models(provider, enrich=enrich)
    if fetched:
        return list(fetched)
    return [
        _provider_info_to_model(provider, model_id, enrich=enrich)
        for model_id in provider.known_models
    ]


# =================================================================================================
# Custom providers
# =================================================================================================
#
# Clients can add their own providers without editing ``provider.yaml``. Three
# supported paths:
#
#   1. Drop a YAML file into ``~/.ctx/providers/*.yaml`` (global / user-wide).
#   2. Drop a YAML file into ``.ctx/providers/*.yaml`` in the current working
#      directory (project-local; handy for committing a provider per-repo).
#   3. Call :func:`register_custom_provider` from Python before the first
#      catalog lookup. This is handy for programmatic/test setups.
#
# All file-based routes load the global dir first, then the project-local dir
# (project-local overrides global). Each file uses the same schema as a single
# entry in ``provider.yaml`` (``slug``, ``display_name``, ``family``,
# ``base_url``, ...). Files are loaded in sorted filename order; a slug already
# defined by a built-in provider or an earlier file is overwritten.
#
# Both file and runtime routes funnel through :func:`register_custom_provider`,
# so they share the same validation and override semantics.


def custom_providers_dir() -> Path:
    """User-wide directory where custom-provider YAML files live (``~/.ctx/providers``)."""
    from ctx.core.paths import get_config_dir

    return get_config_dir() / "providers"


def local_custom_providers_dir() -> Path:
    """Project-local directory for custom-provider YAML files (``<cwd>/.ctx/providers``)."""
    return Path.cwd() / ".ctx" / "providers"


def _load_custom_provider_files() -> list[ProviderInfo]:
    """Parse every ``*.yaml`` file across the global then local providers dirs."""
    loaded: list[ProviderInfo] = []
    for directory in (custom_providers_dir(), local_custom_providers_dir()):
        if not directory.is_dir():
            continue
        for path in sorted(directory.glob("*.yaml")):
            if not path.is_file():
                continue
            try:
                with open(path, encoding="utf-8") as f:
                    data = yaml.safe_load(f)
            except Exception as exc:  # noqa: BLE001
                logger.warning("Failed to read custom provider file %s: %s", path, exc)
                continue
            if not data:
                continue
            # A file may define either a single mapping or a ``providers`` list.
            entries = data.get("providers", [data]) if isinstance(data, dict) else []
            if isinstance(data, dict) and "providers" not in data:
                entries = [data]
            for entry in entries:
                try:
                    loaded.append(_parse_entry(entry))
                except (KeyError, TypeError) as exc:
                    logger.warning("Skipping invalid custom provider in %s: %s", path, exc)
    return loaded


def register_custom_provider(
    slug: str,
    *,
    display_name: str,
    family: str,
    description: str = "",
    base_url: str | None = None,
    api_key_env: str | None = None,
    known_models: list[str] | None = None,
    supports_tools: bool = True,
    supports_vision: bool = False,
    vision_models: list[str] | None = None,
    api_key_optional: bool = False,
    is_local: bool = False,
    max_tokens: int | None = None,
    supports_thinking: bool = False,
    fetch_models: bool = False,
    models_endpoint: str = "/models",
    headers: dict[str, str] | None = None,
    openmodelendpoint: bool = False,
    model_parser: dict | None = None,
    api: str | None = None,
) -> ProviderInfo:
    """Register (or replace) a custom provider at runtime.

    The provider becomes part of the catalog immediately and is visible to
    :func:`get`, :func:`list_providers`, :func:`find_model`,
    :func:`detect_provider_from_env`, and the dynamic model fetcher.
    """
    global _cache
    if family not in ("openai_compat", "anthropic"):
        raise ValueError(
            f"Unsupported family {family!r}; expected 'openai_compat' or 'anthropic'."
        )
    parser_data = model_parser or {}
    info = ProviderInfo(
        slug=slug,
        display_name=display_name,
        description=description,
        family=family,
        api=api,
        base_url=base_url,
        api_key_env=api_key_env,
        known_models=tuple(known_models or []),
        supports_tools=supports_tools,
        supports_vision=supports_vision,
        vision_models=tuple(vision_models or []),
        api_key_optional=api_key_optional,
        is_local=is_local,
        max_tokens=max_tokens,
        supports_thinking=supports_thinking,
        fetch_models=fetch_models,
        models_endpoint=models_endpoint,
        headers=headers or {},
        openmodelendpoint=openmodelendpoint,
        model_parser=ModelParserConfig(
            array_path=parser_data.get("array_path", "data"),
            id_field=parser_data.get("id_field", "id"),
            name_field=parser_data.get("name_field", "name"),
            context_field=parser_data.get("context_field", "context_length"),
            output_field=parser_data.get("output_field", "max_completion_tokens"),
            cooldown_minutes=parser_data.get("cooldown_minutes", 60),
            flatten_field=parser_data.get("flatten_field"),
        ),
    )
    _custom_cache[slug] = info
    _cache = None  # force rebuild on next access
    global _order_cache
    _order_cache = None  # force order rebuild so new slug is listed
    from ctx.ai.models import invalidate_all_models_cache

    invalidate_all_models_cache()
    _sync_dynamic_provider(info)
    return info


def _sync_dynamic_provider(info: ProviderInfo) -> None:
    """Mirror a custom provider into the dynamic model fetcher if it has a URL."""
    if not info.base_url:
        return
    try:
        from ctx.ai.dynamic_models import ApiType as _DynApiType
        from ctx.ai.dynamic_models import DynamicProviderConfig, register_dynamic_provider

        family_api = {
            "openai_compat": _DynApiType(_DynApiType.OPENAI_SDK),
            "anthropic": _DynApiType(_DynApiType.ANTHROPIC),
        }
        register_dynamic_provider(
            DynamicProviderConfig(
                name=info.slug,
                base_url=info.base_url,
                env_var=info.api_key_env or "",
                api=family_api.get(info.family, _DynApiType(_DynApiType.OPENAI_SDK)),
                headers=dict(info.headers),
                api_key_optional=info.api_key_optional,
                openmodelendpoint=info.openmodelendpoint,
            )
        )
    except Exception as exc:  # noqa: BLE001
        logger.debug("Could not sync custom provider %s to dynamic fetcher: %s", info.slug, exc)


def load_custom_providers() -> int:
    """Load all custom provider YAML files, registering each.

    Calling this is optional: catalog lookups auto-load custom files on first
    access. Use it when you want eager loading / a count of loaded providers.
    Each provider is also mirrored into the dynamic model fetcher so it shows
    up in the ``/model`` picker and supports ``/model refresh``.
    """
    count = 0
    for info in _load_custom_provider_files():
        _custom_cache[info.slug] = info
        _file_provider_slugs.add(info.slug)
        _sync_dynamic_provider(info)
        count += 1
    if count:
        global _cache
        _cache = None
    return count


def reload_custom_providers() -> int:
    """Re-read the custom provider YAML files, replacing the file-derived ones.

    The file scan is deliberately one-shot: catalog lookups happen on every
    keystroke in the model picker and re-globbing the providers directory each
    time would be per-keystroke I/O. The cost of that choice is that an edit
    under ``~/.ctx/providers`` is invisible until something asks for a reload,
    and a *deleted* file's provider stays in the catalog forever. This is that
    something: it drops only the file-derived providers, re-reads the
    directories, and mirrors whatever changed into the dynamic fetcher.

    Providers registered from Python (an extension's ``register_custom_provider``
    call) survive: they are re-registered by a reload of the extension itself.
    """
    global _cache, _order_cache, _loaded_custom_files
    for slug in list(_file_provider_slugs):
        _unsync_dynamic_provider(slug)
        _custom_cache.pop(slug, None)
    _file_provider_slugs.clear()
    _cache = None
    _order_cache = None
    # Reset the one-shot latch so _ensure_custom_files_loaded actually scans.
    _loaded_custom_files = False
    return load_custom_providers()


def _unsync_dynamic_provider(slug: str) -> None:
    """Remove a custom provider from the dynamic model fetcher, if present."""
    try:
        from ctx.ai.dynamic_models import DYNAMIC_PROVIDERS

        DYNAMIC_PROVIDERS.pop(slug, None)
    except Exception:  # noqa: BLE001
        logger.debug("unsync dynamic provider failed", exc_info=True)


# Auto-load custom provider files on first catalog access (lazily).
_loaded_custom_files = False


def _ensure_custom_files_loaded() -> None:
    global _loaded_custom_files
    if _loaded_custom_files:
        return
    _loaded_custom_files = True
    load_custom_providers()


# Patch _load so file-based custom providers are merged in automatically.
def _load() -> dict[str, ProviderInfo]:
    _ensure_custom_files_loaded()
    # Copy: _load_builtin returns the shared _BUILTIN_CACHE dict, and
    # mutating it here would leak custom providers into the builtin cache
    # (a deleted provider file would resurrect on the next lookup).
    providers = dict(_load_builtin())
    providers.update(_custom_cache)
    return providers


def custom_provider_slugs() -> list[str]:
    """Slugs of every registered custom provider, for a count in a reload report."""
    return sorted(_custom_cache)


def find_model(model_id: str, provider: str | None = None) -> Model | None:
    from ctx.ai.model_fetcher import fetched_ids, get_fetched_models

    providers = _load()
    if provider:
        p = providers.get(provider)
        if p:
            if model_id in fetched_ids(p):
                for m in get_fetched_models(p):
                    if m.id == model_id:
                        return m
            if model_id in p.known_models:
                return _provider_info_to_model(p, model_id)

    for p in providers.values():
        # ``fetched_ids`` is a cache read per provider; materialising the models
        # themselves resolves limits for every entry, which is the difference
        # between a lookup that misses in ~2 s and one that misses in ~20 ms.
        if model_id in fetched_ids(p):
            for m in get_fetched_models(p):
                if m.id == model_id:
                    return m
        if model_id in p.known_models:
            return _provider_info_to_model(p, model_id)

    return None
