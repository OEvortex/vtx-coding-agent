"""Stored API keys must be found wherever the provider config came from.

Regression: picking a kilo model raised "No API key found for openai. Set
KILO_API_KEY..." even with a key stored by /login, because the OpenAI-compat
provider only consulted the stored-key file when a base_url was set, the
Anthropic provider never consulted it at all, and the error named the
provider class instead of the selected provider.
"""

from __future__ import annotations

import pytest
from ctx.ai.base import ProviderConfig
from ctx.ai.oauth import dynamic as dyn
from ctx.ai.providers.anthropic_sdk import AnthropicSDKProvider
from ctx.ai.providers.openai_sdk import OpenAISDKProvider


@pytest.fixture(autouse=True)
def _no_env_keys(monkeypatch):
    for var in ("KILO_API_KEY", "ANTHROPIC_API_KEY", "OPENAI_API_KEY"):
        monkeypatch.delenv(var, raising=False)


def _stored(monkeypatch, key: str | None):
    monkeypatch.setattr(dyn, "get_dynamic_api_key", lambda slug: key)


class TestOpenAICompat:
    def test_stored_key_used_without_base_url(self, monkeypatch):
        _stored(monkeypatch, "stored-key")
        provider = OpenAISDKProvider(
            ProviderConfig(
                api_key=None,
                provider="kilo",
                model="m",
                base_url=None,
                openai_compat_auth_mode="required",
            )
        )
        assert provider is not None

    def test_error_names_the_selected_provider(self, monkeypatch):
        _stored(monkeypatch, None)
        with pytest.raises(ValueError) as excinfo:
            OpenAISDKProvider(
                ProviderConfig(
                    api_key=None,
                    provider="kilo",
                    model="m",
                    base_url="https://api.kilo.ai/api/gateway",
                    openai_compat_auth_mode="required",
                )
            )
        message = str(excinfo.value)
        assert "for kilo." in message
        assert "KILO_API_KEY" in message
        assert "for openai" not in message


class TestAnthropic:
    def test_stored_key_used_when_env_missing(self, monkeypatch):
        _stored(monkeypatch, "stored-key")
        provider = AnthropicSDKProvider(
            ProviderConfig(
                api_key=None,
                provider="anthropic",
                model="m",
                base_url="https://api.anthropic.com",
                anthropic_compat_auth_mode="required",
            )
        )
        assert provider is not None


class TestAuthPath:
    def test_defaults_to_config_dir_json(self, monkeypatch, tmp_path):
        cfg = tmp_path / "cfg"
        monkeypatch.setattr(dyn, "get_config_dir", lambda: cfg)
        monkeypatch.setattr(dyn, "_legacy_yml_path", lambda: tmp_path / "nope.yml")
        assert dyn.get_dynamic_auth_path() == cfg / "dynamic_auth.json"

    def test_config_dir_yml_wins(self, monkeypatch, tmp_path):
        cfg = tmp_path / "cfg"
        cfg.mkdir()
        (cfg / "dynamic_auth.yml").write_text("kilo: x\n")
        monkeypatch.setattr(dyn, "get_config_dir", lambda: cfg)
        monkeypatch.setattr(dyn, "_legacy_yml_path", lambda: tmp_path / "nope.yml")
        assert dyn.get_dynamic_auth_path() == cfg / "dynamic_auth.yml"

    def test_legacy_yml_used_when_only_it_exists(self, monkeypatch, tmp_path):
        cfg = tmp_path / "cfg"
        legacy = tmp_path / "home" / "ctx" / "dynamic_auth.yml"
        legacy.parent.mkdir(parents=True)
        legacy.write_text("kilo: x\n")
        monkeypatch.setattr(dyn, "get_config_dir", lambda: cfg)
        monkeypatch.setattr(dyn, "_legacy_yml_path", lambda: legacy)
        assert dyn.get_dynamic_auth_path() == legacy

    def test_save_load_roundtrip_in_config_dir(self, monkeypatch, tmp_path):
        cfg = tmp_path / "cfg"
        monkeypatch.setattr(dyn, "get_config_dir", lambda: cfg)
        monkeypatch.setattr(dyn, "_legacy_yml_path", lambda: tmp_path / "nope.yml")
        dyn.save_api_key("kilo", "secret-key")
        assert dyn.load_api_key("kilo") == "secret-key"
        assert (cfg / "dynamic_auth.json").exists()

    def test_xdg_stored_key_still_read(self, monkeypatch, tmp_path):
        # Keys written while XDG_CONFIG_HOME redirected the config dir
        # live under $XDG_CONFIG_HOME/ctx; canonical ~/.ctx is empty.
        cfg = tmp_path / "cfg"
        xdg = tmp_path / "xdg"
        (xdg / "ctx").mkdir(parents=True)
        (xdg / "ctx" / "dynamic_auth.json").write_text('{"kilo": "xdg-key"}')
        monkeypatch.setattr(dyn, "get_config_dir", lambda: cfg)
        monkeypatch.setattr(dyn, "_legacy_yml_path", lambda: tmp_path / "nope.yml")
        monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg))
        assert dyn.load_api_key("kilo") == "xdg-key"


class TestConfigDir:
    def test_home_wins_over_xdg(self, monkeypatch, tmp_path):
        from ctx.core.paths import get_config_dir

        home = tmp_path / "home"
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
        assert get_config_dir() == home / ".ctx"
