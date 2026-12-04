"""``ctx.agentInstances`` — the registry of live agent engines.

``ctx.agents`` tracks agent *definitions*; this service tracks the engines
those definitions were instantiated into. These tests boot the shipped
``headless`` composition so the real row is what gets exercised.
"""

from __future__ import annotations

import pytest
from ctx.agent.runtime import ConversationRuntime
from ctx.agent.session import Session
from ctx.ai.providers.mock import MockProvider
from ctx.plugins import boot, reset


@pytest.fixture
def composition():
    host = boot("headless")
    try:
        yield host
    finally:
        reset()


class _DummyAgent:
    """Stand-in engine: records whether a stop hook was invoked."""

    def __init__(self) -> None:
        self.stopped = False

    def cancel(self) -> None:
        self.stopped = True


def test_service_round_trip(composition):
    service = composition.base.agentInstances
    agent = _DummyAgent()

    handle = service.register(agent, owner=object(), key="dummy-1")
    assert handle.agent is agent
    assert service.get("dummy-1") is agent
    assert service.active() == [agent]

    service.unregister(agent)
    assert service.get("dummy-1") is None
    assert service.active() == []

    service.register(agent, key="dummy-2")
    assert service.dispose("dummy-2") is True
    assert agent.stopped is True
    assert service.active() == []
    # Disposal is idempotent: the second call finds nothing to stop or drop.
    assert service.dispose("dummy-2") is False
    assert service.dispose(agent) is False


@pytest.mark.asyncio
async def test_runtime_registers_agent_and_close_unregisters(composition, tmp_path):
    runtime = ConversationRuntime(
        cwd=str(tmp_path), tools=[], plugins=composition, warm_model_catalog=False
    )
    provider = MockProvider(scenario="simple_text")
    session = Session.create(cwd=str(tmp_path), persist=False)

    agent = runtime._new_agent(provider, session)

    service = composition.base.agentInstances
    assert agent in service.active()
    key = runtime._agent_instance_key
    assert key is not None
    assert service.get(key) is agent

    await runtime.close()

    assert agent not in service.active()
    assert service.get(key) is None
