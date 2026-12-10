"""``ctx.agentInstances`` — the registry of *live* agent engines.

``ctx.agents`` tracks agent *definitions* (profiles, markdown files). This
service tracks the engines those definitions were instantiated into: every
``Agent`` a composition creates registers here, and the handle it returns can
dispose of it. A host can then enumerate, find, or stop running agents without
reaching into the runtime that built them.

The service is deliberately dependency-free: it knows nothing about
``ctx.agent`` at import time and treats an "agent" as an opaque object. The
only contract it relies on is a best-effort ``cancel``/``stop``/``aclose``/
``close`` method on the registered object, each guarded so a misbehaving
engine cannot break teardown.
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import logging
import uuid
from typing import Any

from ctx.plugins.plugin import plugin

log = logging.getLogger("ctx.agent_instances")

#: Stop hooks tried, in order, when a handle is disposed. ``Agent`` ships none
#: of these today, so dispose is normally just an unregister; the hooks exist
#: for engines that do have a lifecycle.
_STOP_METHODS = ("cancel", "stop", "aclose", "close")


class AgentHandle:
    """A registered live agent: the engine plus the way to dispose of it."""

    __slots__ = ("_key", "_service", "agent")

    def __init__(self, service: AgentInstanceService, key: str, agent: Any) -> None:
        self._service = service
        self._key = key
        self.agent = agent

    @property
    def id(self) -> str:
        return self._key

    def dispose(self) -> None:
        """Stop the agent if it knows how, then unregister it."""
        self._service.dispose(self._key)

    def __repr__(self) -> str:  # pragma: no cover - diagnostics only
        return f"<AgentHandle {self._key} agent={type(self.agent).__name__}>"


class AgentInstanceService:
    """``ctx.agentInstances`` — register, find, and dispose live agents."""

    def __init__(self, ctx: Any = None) -> None:
        self._ctx = ctx
        self._entries: dict[str, tuple[Any, Any]] = {}
        self._pending: set[asyncio.Task] = set()

    # ---- factory ---------------------------------------------------------

    def create(self, provider: Any, tools: list[Any], session: Any, **kwargs: Any) -> AgentHandle:
        """Build an agent engine and register it, returning its handle.

        Goes through the composition's ``ctx.agentLoop`` service when the row
        that mounted this service can see one — that is the same seam
        ``ConversationRuntime._new_agent`` uses, so a composition that swaps
        the driver gets the same engine here. Otherwise the stock
        ``ctx.agent.loop.Agent`` is constructed directly. ``plugin_ctx`` is
        forwarded to the engine exactly as ``AgentLoopService.create`` does,
        and every extra kwarg (``cwd``, ``system_prompt``, ``extensions``,
        ``context``, ...) passes through to the engine constructor.
        """
        ctx = self._ctx
        loop = ctx.get("agentLoop") if ctx is not None else None
        if loop is not None:
            agent = loop.create(provider, tools, session, **kwargs)
        else:
            from ctx.agent.loop import Agent

            kwargs.setdefault("plugin_ctx", ctx)
            agent = Agent(provider=provider, tools=tools, session=session, **kwargs)
        key = str(getattr(session, "id", "") or "") or None
        return self.register(agent, owner=ctx, key=key)

    def resume(
        self, cwd: str, session_id: str, provider: Any, tools: list[Any], **kwargs: Any
    ) -> AgentHandle:
        """Load the session ``session_id`` from ``cwd`` and :meth:`create` an agent on it."""
        from ctx.agent.session import Session

        session = Session.continue_by_id(cwd, session_id)
        kwargs.setdefault("cwd", cwd)
        return self.create(provider, tools, session, **kwargs)

    # ---- registration ----------------------------------------------------

    def register(self, agent: Any, *, owner: Any = None, key: str | None = None) -> AgentHandle:
        """Register ``agent`` and return its handle.

        ``key`` is the lookup id callers use with :meth:`get`/:meth:`dispose`;
        it defaults to a fresh uuid. ``owner`` is recorded for diagnostics —
        the runtime that built the agent — and is never invoked. Registering
        under a key already in use replaces the previous entry.
        """
        resolved = key or f"agent-{uuid.uuid4().hex[:12]}"
        if resolved in self._entries:
            self.unregister(resolved)
        self._entries[resolved] = (agent, owner)
        return AgentHandle(self, resolved, agent)

    def unregister(self, agent_or_id: Any) -> bool:
        """Drop ``agent_or_id`` from the registry. Returns whether it was there."""
        key = self._key_for(agent_or_id)
        if key is None:
            return False
        self._entries.pop(key, None)
        return True

    # ---- lookup ----------------------------------------------------------

    def get(self, agent_id: str) -> Any | None:
        """The live agent registered under ``agent_id``, or ``None``."""
        entry = self._entries.get(agent_id)
        return entry[0] if entry is not None else None

    def active(self) -> list[Any]:
        """Every live agent currently registered, in registration order."""
        return [agent for agent, _owner in self._entries.values()]

    # ---- disposal --------------------------------------------------------

    def dispose(self, agent_or_id: Any) -> bool:
        """Stop ``agent_or_id`` if it exposes a stop hook, then unregister it.

        Safe to call twice and safe on agents with no lifecycle: every hook is
        invoked under ``try/except`` and an async hook is scheduled rather than
        awaited, so disposal never blocks or raises into the caller.
        """
        agent = self._resolve(agent_or_id)
        if agent is not None:
            self._stop(agent)
        return self.unregister(agent_or_id)

    def _stop(self, agent: Any) -> None:
        for name in _STOP_METHODS:
            method = getattr(agent, name, None)
            if not callable(method):
                continue
            try:
                result = method()
            except Exception:  # noqa: BLE001
                log.debug("agent %r %s() failed during dispose", agent, name, exc_info=True)
                continue
            if inspect.isawaitable(result):
                self._schedule(result)
            break

    def _schedule(self, awaitable: Any) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            with contextlib.suppress(Exception):
                awaitable.close()
            return
        task = loop.create_task(awaitable)
        self._pending.add(task)
        task.add_done_callback(self._pending.discard)

    # ---- internals -------------------------------------------------------

    def _key_for(self, agent_or_id: Any) -> str | None:
        if isinstance(agent_or_id, str):
            return agent_or_id if agent_or_id in self._entries else None
        if isinstance(agent_or_id, AgentHandle):
            return agent_or_id.id if agent_or_id.id in self._entries else None
        for key, (agent, _owner) in self._entries.items():
            if agent is agent_or_id:
                return key
        return None

    def _resolve(self, agent_or_id: Any) -> Any | None:
        key = self._key_for(agent_or_id)
        if key is None:
            return None
        return self._entries[key][0]


@plugin(name="agentInstances")
def apply(ctx, config):
    ctx.provide("agentInstances", AgentInstanceService(ctx))


PLUGIN = apply


__all__ = ["PLUGIN", "AgentHandle", "AgentInstanceService"]
