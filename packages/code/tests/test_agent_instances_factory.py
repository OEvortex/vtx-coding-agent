"""``ctx.agentInstances`` factory API and runtime inbox passthroughs.

``create``/``resume`` build a live ``Agent`` through the composition's
``agentLoop`` seam (or the stock ``Agent`` directly) and register it, the way
``ConversationRuntime._new_agent`` does. The runtime's ``followup``/``steer``/
``inject`` forward to the live engine's inbox lanes.
"""

from __future__ import annotations

import pytest
from ctx.agent.inbox import LANE_NEXT_STEP, LANE_NEXT_TURN
from ctx.agent.loop import Agent
from ctx.agent.runtime import ConversationRuntime
from ctx.agent.session import Session
from ctx.ai.providers.mock import MockProvider
from ctx.plugins import boot, reset


@pytest.fixture
def composition(tmp_path, monkeypatch):
    # Keep session persistence inside the test's tmp dir.
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    host = boot("headless")
    try:
        yield host
    finally:
        reset()


def _runtime(composition, tmp_path) -> ConversationRuntime:
    return ConversationRuntime(
        cwd=str(tmp_path), tools=[], plugins=composition, warm_model_catalog=False
    )


def test_create_registers_live_agent(composition, tmp_path):
    service = composition.base.agentInstances
    provider = MockProvider(scenario="simple_text")
    session = Session.create(cwd=str(tmp_path), persist=False)

    handle = service.create(provider, [], session, cwd=str(tmp_path), system_prompt="sys")

    assert isinstance(handle.agent, Agent)
    assert handle.agent.session is session
    assert handle.agent.provider is provider
    assert handle.id == session.id
    assert service.get(session.id) is handle.agent
    assert handle.agent in service.active()

    handle.dispose()
    assert service.get(session.id) is None
    assert handle.agent not in service.active()
    # Disposal is idempotent.
    assert service.dispose(handle) is False


def test_create_forwards_kwargs(composition, tmp_path):
    service = composition.base.agentInstances
    provider = MockProvider(scenario="simple_text")
    session = Session.create(cwd=str(tmp_path), persist=False)

    handle = service.create(
        provider, [], session, cwd=str(tmp_path), system_prompt="custom prompt", extensions=None
    )

    assert handle.agent.system_prompt == "custom prompt"
    handle.dispose()


def test_resume_loads_persisted_session(composition, tmp_path):
    service = composition.base.agentInstances
    cwd = str(tmp_path)
    session = Session.create(cwd=cwd, persist=True, system_prompt="resumed")
    session.ensure_persisted()

    provider = MockProvider(scenario="simple_text")
    handle = service.resume(cwd, session.id, provider, [], system_prompt="override")

    assert isinstance(handle.agent, Agent)
    assert handle.agent.session.id == session.id
    assert service.get(session.id) is handle.agent
    handle.dispose()


def test_resume_unknown_session_raises(composition, tmp_path):
    service = composition.base.agentInstances
    provider = MockProvider(scenario="simple_text")

    with pytest.raises(FileNotFoundError):
        service.resume(str(tmp_path), "no-such-session", provider, [])


def test_runtime_inbox_passthroughs_no_agent(composition, tmp_path):
    runtime = _runtime(composition, tmp_path)

    # No live agent: every lane call is a safe no-op.
    runtime.followup("later")
    runtime.steer("now")
    runtime.inject("queued")
    runtime.interject("old api")


def test_runtime_inbox_passthroughs_reach_agent(composition, tmp_path):
    runtime = _runtime(composition, tmp_path)
    provider = MockProvider(scenario="simple_text")
    session = Session.create(cwd=str(tmp_path), persist=False)
    runtime.agent = runtime._new_agent(provider, session)

    runtime.followup("next turn")
    runtime.inject("also next turn")
    runtime.steer("mid turn")
    runtime.interject("via alias")

    agent = runtime.agent
    assert agent._inbox.pending(LANE_NEXT_TURN)
    assert agent._inbox.pending(LANE_NEXT_STEP)
    next_turn = agent._inbox.claim(LANE_NEXT_TURN)
    next_step = agent._inbox.claim(LANE_NEXT_STEP)
    assert [m.content for m in next_turn] == ["next turn", "also next turn"]
    assert [m.content for m in next_step] == ["mid turn", "via alias"]

    runtime.agent = None
    runtime.followup("dropped")
