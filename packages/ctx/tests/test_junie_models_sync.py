"""list_junie_models_sync must be safe to call inside a running event loop.

Regression: the wrapper evaluated ``list_junie_models()`` before
``asyncio.run`` raised ``RuntimeError`` on a loop thread, leaking a
never-awaited coroutine (``RuntimeWarning``), and its urllib fallback
returned the *unfiltered* listings whenever the probe cache was cold.
"""

from __future__ import annotations

import asyncio
import gc
import warnings

from ctx.ai.oauth import junie


def _stub(monkeypatch):
    calls = []

    async def fake_list() -> list[dict]:
        calls.append(1)
        return [{"id": "gpt-6-luna", "vendor": "openai"}]

    monkeypatch.setattr(junie, "list_junie_models", fake_list)
    return calls


class TestListJunieModelsSync:
    def test_plain_sync_context(self, monkeypatch):
        calls = _stub(monkeypatch)
        assert junie.list_junie_models_sync() == [{"id": "gpt-6-luna", "vendor": "openai"}]
        assert calls == [1]

    def test_inside_running_loop_no_leaked_coroutine(self, monkeypatch):
        calls = _stub(monkeypatch)

        async def main() -> list[dict]:
            return junie.list_junie_models_sync()

        with warnings.catch_warnings():
            warnings.simplefilter("error", RuntimeWarning)
            result = asyncio.run(main())
            gc.collect()  # a leaked coroutine would warn here, at collection
        assert result == [{"id": "gpt-6-luna", "vendor": "openai"}]
        assert calls == [1]
