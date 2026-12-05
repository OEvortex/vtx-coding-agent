"""A provider refreshed through the dynamic fetcher must show up in the
legacy-fetcher readers (the model pickers).

``/model refresh kilo`` writes the ``dynamic:kilo`` catalog row; the legacy
fetcher behind ``get_catalog_models_for`` only read its own ``fetch:kilo``
row (or the old JSON files). Gateways the legacy fetcher cannot talk to
(kilo wants its banner headers) left the picker empty even after a
successful refresh in the same session.
"""

from __future__ import annotations

import time

import pytest
from ctx.ai import dynamic_models, model_fetcher
from ctx.ai import models as models_mod
from ctx.ai.model_fetcher import get_fetched_models
from ctx.ai.provider_catalog import get as get_provider
from ctx.ai.provider_catalog import get_catalog_models_for
from ctx.core import store


@pytest.fixture
def fake_store(monkeypatch, tmp_path):
    rows: dict[str, dict] = {}
    monkeypatch.setattr(store, "get_catalog", lambda name, conn=None: rows.get(name))
    monkeypatch.setattr(
        store,
        "put_catalog",
        lambda name, payload, fetched_at=None, conn=None: rows.__setitem__(name, payload),
    )
    monkeypatch.setattr(model_fetcher, "_cache_path", lambda slug: tmp_path / f"{slug}.json")
    for memo in (model_fetcher._MODELS_CACHE, model_fetcher._LITE_CACHE, model_fetcher._IDS_CACHE):
        memo.clear()
    yield rows
    for memo in (model_fetcher._MODELS_CACHE, model_fetcher._LITE_CACHE, model_fetcher._IDS_CACHE):
        memo.clear()


def _dynamic_write():
    dynamic_models._write_cache(
        dynamic_models.CachedCatalog(
            provider="kilo",
            fetched_at=time.time(),
            models=[
                dynamic_models.DynamicModelEntry(
                    id="kilo-model", name="Kilo Model", context_window=128_000
                )
            ],
        )
    )


class TestDynamicFallback:
    def test_scoped_picker_sees_dynamic_only_cache(self, fake_store):
        _dynamic_write()
        models = get_catalog_models_for("kilo", enrich=False)
        assert models is not None
        assert [m.id for m in models] == ["kilo-model"]

    def test_dynamic_write_clears_legacy_memo_of_empty_list(self, fake_store):
        provider = get_provider("kilo")
        assert get_fetched_models(provider, enrich=False) == []
        _dynamic_write()
        assert [m.id for m in get_fetched_models(provider, enrich=False)] == ["kilo-model"]

    def test_writes_invalidate_all_models_memo(self, fake_store, monkeypatch):
        sentinel = []
        monkeypatch.setattr(models_mod, "_ALL_MODELS_CACHE", sentinel)
        monkeypatch.setattr(models_mod, "_ALL_MODELS_LITE_CACHE", sentinel)
        _dynamic_write()
        assert models_mod._ALL_MODELS_CACHE is None
        assert models_mod._ALL_MODELS_LITE_CACHE is None

        monkeypatch.setattr(models_mod, "_ALL_MODELS_CACHE", sentinel)
        model_fetcher._write_cache("kilo", [], 60)
        assert models_mod._ALL_MODELS_CACHE is None
