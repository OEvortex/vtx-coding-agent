"""Hook ``if_condition`` runs through a whitelist, never ``eval``.

A condition comes from a hooks YAML a project or user supplies, so it is
untrusted. It must only read context keys and compare them -- a ``__subclasses__``
or ``__import__`` chain cannot reach the interpreter.
"""

from __future__ import annotations

from types import SimpleNamespace

from ctx.agent.hooks.runtime import HookRuntime


def met(condition: str, **context: object) -> bool:
    return HookRuntime._condition_met(SimpleNamespace(if_condition=condition), context)


def test_plain_comparisons():
    assert met('tool_name == "bash"', tool_name="bash")
    assert not met('tool_name == "bash"', tool_name="read")
    assert met("count > 3 and ok", count=5, ok=True)
    assert met('permission not in ("fs.write", "net")', permission="fs.read")


def test_missing_name_defaults_to_running_the_hook():
    assert met("unknown == 1")


def test_no_condition_always_runs():
    assert HookRuntime._condition_met(SimpleNamespace(if_condition=None), {})


def test_a_call_or_attribute_chain_is_refused_not_executed():
    # Both parse, but every node past a plain name/comparison is rejected, so
    # the condition errors out into the safe "run" default instead of running.
    assert met("__import__('os').system('true')")
    assert met("().__class__.__bases__[0].__subclasses__()")
