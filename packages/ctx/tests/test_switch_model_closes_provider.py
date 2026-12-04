"""Switching model must close the provider it replaces.

Otherwise the old provider's lazily-created aiohttp session is dropped without
``aclose()`` and aiohttp emits an "Unclosed connector" ResourceWarning
(``connections: [deque([(<aiohttp.client_proto.ResponseHandler ...``).
"""

from __future__ import annotations

import ctx.agent.runtime as runtime_mod
import pytest
from ctx.agent.runtime import ConversationRuntime
from ctx.ai.base import BaseProvider, ProviderConfig
from ctx.ai.models import ApiType, Model


class _FakeProvider(BaseProvider):
    name = "fake"

    def __init__(self, api_type: str = "openai-completions", provider: str = "p") -> None:
        super().__init__(ProviderConfig(provider=provider, model="m", base_url="http://x"))
        self.api_type = api_type
        self.closed = False

    async def _stream_impl(self, *args, **kwargs): ...

    def should_retry_for_error(self, error: Exception) -> bool:
        return False

    async def aclose(self) -> None:
        self.closed = True


def _model(provider: str, api: str, base_url: str = "http://new") -> Model:
    return Model(
        id="m2",
        provider=provider,
        api=ApiType(api),
        base_url=base_url,
        max_tokens=None,
        supports_images=False,
        supports_thinking=False,
    )


@pytest.mark.asyncio
async def test_switch_model_acloses_replaced_provider(monkeypatch, tmp_path):
    rt = ConversationRuntime(cwd=str(tmp_path), model="m", model_provider="old", tools=[])
    old = _FakeProvider(api_type="anthropic", provider="anthropic")
    rt.provider = old
    rt.model_provider = "anthropic"

    new = _FakeProvider(api_type="openai-completions", provider="openai")
    monkeypatch.setattr(runtime_mod, "create_provider", lambda api, cfg: new)

    rt.switch_model(_model("openai", "openai-sdk"))
    assert rt.provider is new

    # aclose is scheduled on the running loop; let it run.
    await rt.close()  # drains scheduled + current provider closes
    assert old.closed, "replaced provider was never aclose()d"


@pytest.mark.asyncio
async def test_switch_model_keeps_same_provider_open(monkeypatch, tmp_path):
    rt = ConversationRuntime(cwd=str(tmp_path), model="m", model_provider="openai", tools=[])
    prov = _FakeProvider(api_type="openai-completions", provider="openai")
    rt.provider = prov
    rt.model_provider = "openai"

    def _no_new_provider(api, cfg):
        raise AssertionError("should not create a replacement provider")

    monkeypatch.setattr(runtime_mod, "create_provider", _no_new_provider)

    # Same provider/api/base_url: model change in place must NOT close it.
    rt.switch_model(_model("openai", "openai-sdk", base_url="http://x"))
    assert rt.provider is prov
    assert not prov.closed
    await rt.close()
