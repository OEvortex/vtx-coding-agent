"""``ctx.permissions`` owner-policy guards (the dsh ``tools.guard()`` pattern).

Guards see the tool object and can only ever tighten the base/rule decision:
the most restrictive verdict across base, rules, and guards wins.
"""

from __future__ import annotations

import pytest
from ctx.agent.tools import define_tool
from ctx.plugins.services import PermissionService

PARAMS = {"type": "object", "properties": {}}


def make_tool(name: str, *, mutating: bool):
    return define_tool(
        name=name,
        description="test tool",
        parameters=PARAMS,
        execute=lambda args, ctx: "ok",
        mutating=mutating,
    )


def test_guard_deny_tightens_an_allowed_tool():
    svc = PermissionService()
    svc.guard(lambda tool, args: "deny" if tool.name == "bash" else None)
    assert svc.decide(make_tool("bash", mutating=False), {}) == "deny"
    assert svc.decide(make_tool("read", mutating=False), {}) == "allow"


def test_guard_prompt_tightens_an_allowed_tool():
    svc = PermissionService()
    svc.guard(lambda tool, args: "prompt")
    assert svc.decide(make_tool("read", mutating=False), {}) == "prompt"


def test_guard_cannot_loosen_a_stricter_decision():
    svc = PermissionService()
    # Base for a mutating non-bash tool is already "prompt" under prompt mode;
    # an "allow" guard must not downgrade it. (The ambient config may be
    # mode=auto, so pin the config explicitly.)
    from types import SimpleNamespace

    prompt_config = SimpleNamespace(permissions=SimpleNamespace(mode="prompt"))
    svc.guard(lambda tool, args: "allow")
    assert (
        svc.decide(make_tool("write", mutating=True), {"path": "/tmp/x"}, prompt_config)
        == "prompt"
    )


def test_rule_deny_beats_guard_allow():
    svc = PermissionService()
    svc.add_rule(lambda name, args: "deny" if name == "bash" else None)
    svc.guard(lambda tool, args: "allow")
    assert svc.decide(make_tool("bash", mutating=True), {"command": "ls"}) == "deny"


def test_most_restrictive_guard_wins():
    svc = PermissionService()
    svc.guard(lambda tool, args: "prompt")
    svc.guard(lambda tool, args: "deny" if tool.name == "bash" else None)
    assert svc.decide(make_tool("bash", mutating=False), {}) == "deny"
    assert svc.decide(make_tool("read", mutating=False), {}) == "prompt"


def test_unguard_removes_the_guard():
    svc = PermissionService()

    def deny_all(tool, args):
        return "deny"

    svc.guard(deny_all)
    assert svc.decide(make_tool("read", mutating=False), {}) == "deny"
    svc.unguard(deny_all)
    assert svc.decide(make_tool("read", mutating=False), {}) == "allow"
    svc.unguard(deny_all)  # no-op, must not raise


def test_raising_guard_fails_closed_to_prompt():
    svc = PermissionService()

    def broken(tool, args):
        raise RuntimeError("boom")

    svc.guard(broken)
    assert svc.decide(make_tool("read", mutating=False), {}) == "prompt"


@pytest.mark.asyncio
async def test_guard_receives_the_tool_object_not_just_the_name():
    svc = PermissionService()
    seen: list[str] = []
    svc.guard(lambda tool, args: seen.append(tool.name) or None)
    svc.decide(make_tool("grep", mutating=False), {})
    assert seen == ["grep"]
