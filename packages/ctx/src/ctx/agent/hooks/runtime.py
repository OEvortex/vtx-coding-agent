"""Runtime hook bridge."""

from __future__ import annotations

import ast
import logging
from typing import Any

from ctx.agent.hooks.registry import HookRegistry, run_hook_handlers

log = logging.getLogger("agent.hooks")

#: Comparisons a hook condition may use. Anything else (calls, attributes,
#: subscripts, arithmetic) is rejected and treats the hook as "run".
_COMPARE_OPS: dict[type[ast.cmpop], Any] = {
    ast.Eq: lambda a, b: a == b,
    ast.NotEq: lambda a, b: a != b,
    ast.In: lambda a, b: a in b,
    ast.NotIn: lambda a, b: a not in b,
    ast.Lt: lambda a, b: a < b,
    ast.LtE: lambda a, b: a <= b,
    ast.Gt: lambda a, b: a > b,
    ast.GtE: lambda a, b: a >= b,
    ast.Is: lambda a, b: a is b,
    ast.IsNot: lambda a, b: a is not b,
}


def _eval_condition(node: ast.AST, context: dict[str, Any]) -> Any:
    """Evaluate a whitelisted boolean expression over ``context`` names.

    Only literals, names found in ``context``, ``and``/``or``/``not`` and the
    comparison operators in :data:`_COMPARE_OPS` are allowed. There is no
    builtin, no attribute access and no call, so a hostile condition (e.g. a
    ``__subclasses__`` chain) cannot reach anything the context does not hold.
    """
    if isinstance(node, ast.Expression):
        return _eval_condition(node.body, context)
    if isinstance(node, ast.Constant):
        return node.value
    if isinstance(node, ast.Name):
        if node.id in context:
            return context[node.id]
        raise NameError(node.id)
    if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
        return [_eval_condition(elt, context) for elt in node.elts]
    if isinstance(node, ast.BoolOp):
        values = node.values
        if isinstance(node.op, ast.And):
            return all(_eval_condition(value, context) for value in values)
        if isinstance(node.op, ast.Or):
            return any(_eval_condition(value, context) for value in values)
        raise ValueError("unsupported boolean operator")
    if isinstance(node, ast.UnaryOp):
        if isinstance(node.op, ast.Not):
            return not _eval_condition(node.operand, context)
        raise ValueError("unsupported unary operator")
    if isinstance(node, ast.Compare):
        left = _eval_condition(node.left, context)
        for op, comparator in zip(node.ops, node.comparators, strict=True):
            right = _eval_condition(comparator, context)
            apply = _COMPARE_OPS.get(type(op))
            if apply is None:
                raise ValueError(f"unsupported comparison: {type(op).__name__}")
            if not apply(left, right):
                return False
            left = right
        return True
    raise ValueError(f"unsupported expression: {type(node).__name__}")


class HookRuntime:
    def __init__(self, registry: HookRegistry) -> None:
        self.registry = registry

    async def emit(
        self,
        event: str,
        context: dict[str, Any],
        *,
        tool_name: str | None = None,
        fail_safe: bool = True,
    ) -> dict[str, Any]:
        hooks = await self.registry.get_hooks(event, tool_name=tool_name)
        hooks = [h for h in hooks if self._condition_met(h.config, context)]
        if not hooks:
            return {}
        return await run_hook_handlers(hooks, context, fail_safe=fail_safe)

    async def emit_claim_once(
        self,
        event: str,
        context: dict[str, Any],
        *,
        tool_name: str | None = None,
        fail_safe: bool = True,
    ) -> tuple[dict[str, Any], list[Any]]:
        hooks = await self.registry.claim_once_hooks(event, tool_name=tool_name)
        hooks = [h for h in hooks if self._condition_met(h.config, context)]
        results: dict[str, Any] = {}
        if hooks:
            results = await run_hook_handlers(hooks, context, fail_safe=fail_safe)
        return results, hooks

    async def has_hooks(self, event: str, tool_name: str | None = None) -> bool:
        return await self.registry.has_hooks(event, tool_name=tool_name)

    @staticmethod
    def _condition_met(config: Any, context: dict[str, Any]) -> bool:
        """Evaluate a hook's ``if_condition`` against the context.

        The condition is a Python boolean expression over context keys. It is
        parsed to an AST and walked against a whitelist (literals, context
        names, ``and``/``or``/``not`` and comparisons) -- no builtins, no calls,
        no attribute access -- so a misconfigured or hostile condition cannot
        escape. Absent/empty/erroring conditions are treated as "run" (safe
        default).
        """
        condition = getattr(config, "if_condition", None)
        if not condition:
            return True
        try:
            tree = ast.parse(condition, mode="eval")
            return bool(_eval_condition(tree, dict(context)))
        except Exception:  # noqa: BLE001
            log.warning("hook if_condition failed to evaluate; running hook: %r", condition)
            return True


class HookContextBuilder:
    @staticmethod
    def for_permission_event(
        event: str,
        *,
        permission: str,
        tool_name: str | None = None,
        arguments: dict[str, Any] | None = None,
        session_id: str | None = None,
        cwd: str | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "event": event,
            "permission": permission,
            "tool_name": tool_name,
            "arguments": arguments,
            "session_id": session_id,
            "cwd": cwd,
            "timestamp": _now(),
        }
        return payload

    @staticmethod
    def for_session_event(
        event: str, session_id: str | None, cwd: str | None = None
    ) -> dict[str, Any]:
        return {"event": event, "session_id": session_id, "cwd": cwd, "timestamp": _now()}

    @staticmethod
    def for_tool_event(
        event: str,
        *,
        tool_name: str,
        arguments: dict[str, Any] | None = None,
        tool_call_id: str | None = None,
        session_id: str | None = None,
        cwd: str | None = None,
        result: Any = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "event": event,
            "tool_name": tool_name,
            "arguments": arguments,
            "tool_call_id": tool_call_id,
            "session_id": session_id,
            "cwd": cwd,
            "timestamp": _now(),
        }
        if result is not None:
            payload["result"] = result
        return payload

    @staticmethod
    def for_prompt_event(
        event: str, prompt: str, *, session_id: str | None = None, cwd: str | None = None
    ) -> dict[str, Any]:
        return {
            "event": event,
            "prompt": prompt,
            "session_id": session_id,
            "cwd": cwd,
            "timestamp": _now(),
        }

    @staticmethod
    def for_session_setup_event(
        event: str,
        *,
        session_id: str | None,
        cwd: str | None,
        model: str | None = None,
        provider: str | None = None,
        config: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return {
            "event": event,
            "session_id": session_id,
            "cwd": cwd,
            "model": model,
            "provider": provider,
            "config": config,
            "timestamp": _now(),
        }


def _now() -> float:
    import time

    return time.time()
