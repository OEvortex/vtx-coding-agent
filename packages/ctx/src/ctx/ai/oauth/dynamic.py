"""
API-key storage for dynamic OpenAI-compatible providers.

The dynamic providers (``airouter``, ``opencode``, ``kilo``, ``tokenrouter``) do
not need an OAuth flow — they just need an API key. Users can set one of three
ways, in priority order:

1. The provider's ``<NAME>_API_KEY`` environment variable (e.g. ``KILO_API_KEY``).
2. The plaintext key file at the configured location (mode 0600, no
   encryption), written by the in-app ``/login`` command.
3. None — for providers that support a free tier (airouter, kilo), ctx will
   fall back to a placeholder key.

This module owns path #2: it reads/writes the key file and exposes a small
helper, :func:`get_dynamic_api_key`, that already implements the env-var-first
priority so the rest of ctx does not have to.

The storage location and format can be configured via the ctx-api-key-storage skill.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
from dataclasses import dataclass
from pathlib import Path

from ctx.core.paths import get_config_dir

logger = logging.getLogger(__name__)

# Default configuration
AUTH_FILENAME = "dynamic_auth.json"


@dataclass
class DynamicProviderStatus:
    """Status of a dynamic provider's credentials."""

    provider: str
    env_var: str | None
    has_env_key: bool
    has_stored_key: bool
    api_key_optional: bool

    @property
    def is_configured(self) -> bool:
        """True if we have any way to authenticate (key or no-auth provider)."""
        return self.has_env_key or self.has_stored_key or self.api_key_optional


def _legacy_yml_path() -> Path:
    # Older installs (and the api-key-storage skill) keep keys in
    # ~/ctx/dynamic_auth.yml, beside ~/.ctx. Computed per call so a
    # changed $HOME is honoured, unlike an import-time constant.
    return Path.home() / "ctx" / "dynamic_auth.yml"


def get_dynamic_auth_path() -> Path:
    """Get the path to the API key storage file.

    Checks for a YAML key file first (config dir, then the legacy
    ``~/ctx`` location), then the JSON file in the config dir, then --
    for keys written while ``XDG_CONFIG_HOME`` still redirected the
    config dir -- the JSON file under ``$XDG_CONFIG_HOME/ctx``.
    """
    config_dir = get_config_dir()
    candidates = [config_dir / "dynamic_auth.yml", _legacy_yml_path(), config_dir / AUTH_FILENAME]
    xdg = os.environ.get("XDG_CONFIG_HOME")
    if xdg and Path(xdg).is_absolute():
        candidates.append(Path(xdg) / "ctx" / AUTH_FILENAME)
    for candidate in candidates:
        if candidate.exists():
            return candidate
    return config_dir / AUTH_FILENAME


def _read_all() -> dict[str, str]:
    path = get_dynamic_auth_path()
    if not path.exists():
        return {}

    try:
        content = path.read_text(encoding="utf-8")

        # Determine format based on file extension
        if path.suffix.lower() == ".yml" or path.suffix.lower() == ".yaml":
            import yaml

            data = yaml.safe_load(content) or {}
        elif path.suffix.lower() == ".json":
            data = json.loads(content)
        else:
            # Default to JSON for backward compatibility
            data = json.loads(content)

    except (OSError, json.JSONDecodeError, ImportError):
        return {}
    except Exception:  # noqa: BLE001
        return {}

    if not isinstance(data, dict):
        return {}
    # Only keep str→str entries; ignore anything weird.
    return {k: v for k, v in data.items() if isinstance(k, str) and isinstance(v, str)}


def _write_all(keys: dict[str, str]) -> None:
    path = get_dynamic_auth_path()
    path.parent.mkdir(parents=True, exist_ok=True)

    # Determine format based on file extension
    if path.suffix.lower() == ".yml" or path.suffix.lower() == ".yaml":
        tmp = path.with_suffix(".yml.tmp")
        try:
            import yaml

            tmp.write_text(yaml.dump(keys, default_flow_style=False), encoding="utf-8")
        except ImportError:
            # Fallback to JSON if yaml not available
            tmp = path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(keys, indent=2), encoding="utf-8")
    else:
        # Default to JSON
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(keys, indent=2), encoding="utf-8")

    with contextlib.suppress(OSError):
        # Non-POSIX filesystems (e.g. Windows) don't support chmod; ignore.
        os.chmod(tmp, 0o600)
    tmp.replace(path)
    with contextlib.suppress(OSError):
        os.chmod(path, 0o600)


def load_api_key(provider: str) -> str | None:
    """Return the API key stored on disk for a provider, if any."""
    return _read_all().get(provider)


def save_api_key(provider: str, key: str) -> None:
    """Persist an API key for a provider."""
    from ctx.ai.provider_catalog import get as get_provider_info

    key = key.strip()
    if not key:
        raise ValueError("API key must not be empty")
    # Lazy import avoids circular import (dynamic_models imports provider_catalog at init)
    try:
        from ctx.ai.dynamic_models import DYNAMIC_PROVIDERS

        in_dynamic = provider in DYNAMIC_PROVIDERS
    except Exception:  # noqa: BLE001
        in_dynamic = False
    if not in_dynamic and get_provider_info(provider) is None:
        raise ValueError(f"Unknown provider: {provider}")
    keys = _read_all()
    keys[provider] = key
    _write_all(keys)


def clear_api_key(provider: str) -> bool:
    """Remove a stored API key. Returns True if one was removed."""
    keys = _read_all()
    if provider not in keys:
        return False
    del keys[provider]
    _write_all(keys)
    return True


def has_api_key(provider: str) -> bool:
    """True if a stored key exists for the provider."""
    return provider in _read_all()


def _env_var_for(provider: str) -> str | None:
    try:
        from ctx.ai.dynamic_models import DYNAMIC_PROVIDERS

        config = DYNAMIC_PROVIDERS.get(provider)
        if config is not None:
            return config.env_var
    except Exception:  # noqa: BLE001
        logger.debug("dynamic provider env var lookup failed", exc_info=True)
    from ctx.ai.provider_catalog import get as get_provider_info

    p = get_provider_info(provider)
    return p.api_key_env if p else None


def get_dynamic_api_key(provider: str) -> str | None:
    """Return the best available API key for a dynamic provider.

    Priority:
    1. ``<NAME>_API_KEY`` env var
    2. Stored ``dynamic_auth.json`` entry
    3. Provider-specific OAuth token file (e.g. ``~/.better-auth/token.json``)
    """
    # Codex's backend rejects plain API keys, so its OAuth token must win over
    # a generic OPENAI_API_KEY env var (mirrors get_valid_codex_token_sync).
    if provider == "codex":
        try:
            from ctx.ai.oauth.codex import get_valid_codex_token_sync, load_codex_credentials

            token = get_valid_codex_token_sync()
            if token:
                return token
            creds = load_codex_credentials()
            if creds is not None and creds.access:
                return creds.access
        except Exception:  # noqa: BLE001
            logger.debug("codex token lookup failed", exc_info=True)

    env_var = _env_var_for(provider)
    if env_var:
        env_value = os.environ.get(env_var)
        if env_value and env_value.strip():
            return env_value.strip()

    stored = load_api_key(provider)
    if stored:
        return stored

    if provider in ("github-copilot", "copilot"):
        try:
            from ctx.ai.oauth.copilot import get_valid_copilot_token_sync, load_credentials

            token = get_valid_copilot_token_sync()
            if token:
                return token
            creds = load_credentials()
            if creds is not None and creds.copilot_token:
                return creds.copilot_token
        except Exception:  # noqa: BLE001
            logger.debug("copilot token lookup failed", exc_info=True)

    if provider == "cline":
        try:
            from ctx.ai.oauth.cline import get_valid_cline_token_sync, load_cline_credentials

            token = get_valid_cline_token_sync()
            if token:
                return token
            creds = load_cline_credentials()
            if creds is not None and creds.access:
                return creds.access
        except Exception:  # noqa: BLE001
            logger.debug("cline token lookup failed", exc_info=True)

    if provider == "devin":
        try:
            from ctx.ai.oauth.devin import get_valid_devin_token_sync, load_devin_credentials

            token = get_valid_devin_token_sync()
            if token:
                return token
            creds = load_devin_credentials()
            if creds is not None and creds.token:
                return creds.token
        except Exception:  # noqa: BLE001
            logger.debug("devin token lookup failed", exc_info=True)
    if provider == "freepi":
        try:
            from ctx.ai.oauth.freepi import get_valid_freepi_token_sync, load_freepi_credentials

            token = get_valid_freepi_token_sync()
            if token:
                return token
            creds = load_freepi_credentials()
            if creds is not None and creds.token:
                return creds.token
        except Exception:  # noqa: BLE001
            logger.debug("freepi token lookup failed", exc_info=True)

    if provider == "junie":
        try:
            from ctx.ai.oauth.junie import get_valid_junie_token_sync, load_junie_credentials

            token = get_valid_junie_token_sync()
            if token:
                return token
            creds = load_junie_credentials()
            if creds is not None and creds.token:
                return creds.token
        except Exception:  # noqa: BLE001
            logger.debug("junie token lookup failed", exc_info=True)

    if provider == "deepai":
        try:
            from ctx.ai.oauth.deepai import get_valid_deepai_token_sync, load_deepai_credentials

            token = get_valid_deepai_token_sync()
            if token:
                return token
            creds = load_deepai_credentials()
            if creds is not None and creds.api_key:
                return creds.api_key
        except Exception:  # noqa: BLE001
            logger.debug("deepai token lookup failed", exc_info=True)

    return None


def _check_oauth_stored(provider: str) -> bool:
    if provider in ("github-copilot", "copilot"):
        try:
            from ctx.ai.oauth.copilot import is_copilot_logged_in

            return is_copilot_logged_in()
        except Exception:  # noqa: BLE001
            return False
    if provider == "cline":
        try:
            from ctx.ai.oauth.cline import is_cline_logged_in

            return is_cline_logged_in()
        except Exception:  # noqa: BLE001
            return False
    if provider == "codex":
        try:
            from ctx.ai.oauth.codex import is_codex_logged_in

            return is_codex_logged_in()
        except Exception:  # noqa: BLE001
            return False
    if provider == "devin":
        try:
            from ctx.ai.oauth.devin import is_devin_logged_in

            return is_devin_logged_in()
        except Exception:  # noqa: BLE001
            return False
    if provider == "freepi":
        try:
            from ctx.ai.oauth.freepi import is_freepi_logged_in

            return is_freepi_logged_in()
        except Exception:  # noqa: BLE001
            return False
    if provider == "junie":
        try:
            from ctx.ai.oauth.junie import is_junie_logged_in

            return is_junie_logged_in()
        except Exception:  # noqa: BLE001
            return False
    if provider == "deepai":
        try:
            from ctx.ai.oauth.deepai import is_deepai_logged_in

            return is_deepai_logged_in()
        except Exception:  # noqa: BLE001
            return False
    return False


def get_provider_status(provider: str) -> DynamicProviderStatus | None:
    """Return credential status for a provider, or ``None`` if unknown.

    Works for both the built-in ``DYNAMIC_PROVIDERS`` (airouter, opencode,
    kilo, tokenrouter) and any provider defined in ``provider.yaml``.
    """
    try:
        from ctx.ai.dynamic_models import DYNAMIC_PROVIDERS

        config = DYNAMIC_PROVIDERS.get(provider)
    except Exception:  # noqa: BLE001
        config = None
    if config is not None:
        env_var = config.env_var
        has_env = bool(env_var and os.environ.get(env_var, "").strip())
        has_stored = has_api_key(provider) or _check_oauth_stored(provider)
        return DynamicProviderStatus(
            provider=provider,
            env_var=env_var,
            has_env_key=has_env,
            has_stored_key=has_stored,
            api_key_optional=config.api_key_optional,
        )

    from ctx.ai.provider_catalog import get as get_provider_info

    p = get_provider_info(provider)
    if p is None or not p.base_url:
        return None
    env_var = p.api_key_env
    has_env = bool(env_var and os.environ.get(env_var, "").strip())
    has_stored = has_api_key(provider) or _check_oauth_stored(provider)

    return DynamicProviderStatus(
        provider=provider,
        env_var=env_var,
        has_env_key=has_env,
        has_stored_key=has_stored,
        api_key_optional=p.api_key_optional,
    )


__all__ = [
    "AUTH_FILENAME",
    "DynamicProviderStatus",
    "clear_api_key",
    "get_dynamic_api_key",
    "get_dynamic_auth_path",
    "get_provider_status",
    "has_api_key",
    "load_api_key",
    "save_api_key",
]
