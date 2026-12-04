"""The token-limit table: correct, and cheap until something needs it.

The fuzzy 2-gram index is ~300 ms of pure Python for the full catalog, and it
is only ever read by the contains-match fallback — a path a normal session
never takes. It used to be built during ``ensure_loaded()``, which runs on the
event loop the moment the first model is looked up, so every session paid it
before it could answer anything.
"""

from __future__ import annotations

from ctx.ai.context_length import ContextLengthManager

CATALOG = {
    "openai": {
        "models": {
            "gpt-4o": {
                "limit": {"context": 128000, "output": 16384},
                "tool_call": True,
                "modalities": {"input": ["text", "image"]},
            }
        }
    }
}


def manager() -> ContextLengthManager:
    mgr = ContextLengthManager()
    mgr._parse_limits(CATALOG)
    return mgr


def test_the_contains_index_is_not_built_while_loading():
    assert manager()._gram_postings is None


def test_an_exact_hit_never_builds_it():
    mgr = manager()
    limits = mgr.get_limits("gpt-4o", "openai")
    assert limits.context == 128000
    assert limits.output == 16384
    assert mgr._gram_postings is None


def test_a_prefix_hit_never_builds_it():
    mgr = manager()
    assert mgr.get_limits("gpt-4o-latest", "openai").context > 0
    assert mgr._gram_postings is None


def test_a_real_miss_builds_it_and_still_answers_zero():
    mgr = manager()
    assert mgr.get_limits("definitely-not-a-model", "openai").context == 0
    assert mgr._gram_postings is not None
    # Built once, then reused: the second miss must not rebuild it.
    built = mgr._gram_postings
    assert mgr.get_limits("another-unknown-model", "openai").context == 0
    assert mgr._gram_postings is built


def test_modality_flags_survive_the_lazy_index():
    limits = manager().get_limits("gpt-4o", "openai")
    assert limits.supports_vision is True
    assert limits.supports_tools is True
