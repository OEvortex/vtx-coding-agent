"""Volatile prompt sections (git/env) freeze at the session snapshot.

Regression: every ``build_system_prompt`` re-rendered the git section
(live ``git status`` subprocesses) and the env section (wall-clock
timestamp), so any rebuild trigger — tool promotion, model switch — also
churned those bytes and busted the provider prompt-cache prefix for the
whole history. With a shared ``section_snapshot`` the git/env sections
render once and replay verbatim until the caller clears the snapshot at
a session boundary.
"""

from __future__ import annotations

import pytest
from ctx.agent.prompts import builder
from ctx.agent.runtime import ConversationRuntime


@pytest.fixture
def volatile_sections(monkeypatch):
    calls = {"git": 0, "env": 0}

    def fake_git(cwd: str) -> str:
        calls["git"] += 1
        return f"Status: v{calls['git']}"

    def fake_env(cwd: str) -> str:
        calls["env"] += 1
        return f"Date and time: fake-{calls['env']}"

    monkeypatch.setattr(builder, "formatted_git_context", fake_git)
    monkeypatch.setattr(builder, "build_env_section", fake_env)
    return calls


def _build(tmp_path, snapshot=None, **kwargs):
    return builder.build_system_prompt(
        str(tmp_path), include_git_context=True, section_snapshot=snapshot, **kwargs
    )


class TestSectionSnapshot:
    def test_shared_snapshot_freezes_git_and_env(self, monkeypatch, volatile_sections, tmp_path):
        snapshot: dict[str, str] = {}
        first = _build(tmp_path, snapshot)
        second = _build(tmp_path, snapshot)

        assert "Status: v1" in first and "fake-1" in first
        assert "Status: v1" in second and "fake-1" in second
        assert volatile_sections == {"git": 1, "env": 1}
        assert set(snapshot) == {"git", "env"}

    def test_no_snapshot_renders_fresh_each_build(self, monkeypatch, volatile_sections, tmp_path):
        first = _build(tmp_path)
        second = _build(tmp_path)

        assert "Status: v1" in first and "fake-1" in first
        assert "Status: v2" in second and "fake-2" in second
        assert volatile_sections == {"git": 2, "env": 2}

    def test_cleared_snapshot_resnapshots(self, monkeypatch, volatile_sections, tmp_path):
        snapshot: dict[str, str] = {}
        _build(tmp_path, snapshot)
        snapshot.clear()  # session boundary: runtime clears via its helper
        third = _build(tmp_path, snapshot)

        assert "Status: v2" in third and "fake-2" in third


class TestRuntimeReset:
    def test_reload_context_clears_snapshot(self, tmp_path):
        rt = ConversationRuntime(cwd=str(tmp_path), tools=[], warm_model_catalog=False)
        rt._prompt_section_snapshot.update({"git": "Status: v1", "env": "fake-1"})

        rt.reload_context()

        assert rt._prompt_section_snapshot == {}
