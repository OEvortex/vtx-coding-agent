from __future__ import annotations

import asyncio
import contextlib
import logging
import os
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ctx.agent.agents import AgentRegistry, LoadedAgent
from ctx.agent.agents.activate import _filter as _agent_tool_filter
from ctx.agent.agents.activate import compose_active_commands
from ctx.agent.context import Context
from ctx.agent.loop import Agent
from ctx.agent.prompts import build_system_prompt
from ctx.agent.session import CompactionEntry, CustomMessageEntry, MessageEntry, Session
from ctx.agent.tools import CODEMODE_TOOL_NAME, TOOL_SEARCH_TOOL_NAME, BaseTool, get_tool
from ctx.agent.tools.base import CodemodeWiredTool, ToolSearchWiredTool
from ctx.ai import (
    ApiType,
    BaseProvider,
    Model,
    ProviderConfig,
    get_max_tokens,
    get_model,
    get_provider_class,
    resolve_provider_api_type,
)
from ctx.ai.base import AuthMode
from ctx.ai.dynamic_models import find_dynamic_model, get_dynamic_provider_headers
from ctx.ai.thinking import clamp_thinking_level
from ctx.core.compaction import (
    SummaryProgress,
    estimate_messages_tokens,
    generate_summary,
    prepare_summary_messages,
    rough_token_count,
)
from ctx.core.config import add_recent_model, get_last_selected, set_last_selected
from ctx.core.config import config as ctx_config
from ctx.core.handoff import generate_handoff_prompt
from ctx.core.harness_config import get_harness_config
from ctx.plugins.bus import EventBus
from ctx.plugins.event_contract import MODEL_SELECT, THINKING_LEVEL_SELECT
from ctx.protocol.types import AssistantMessage, TextContent, UserMessage

log = logging.getLogger("agent.runtime")


def _warm_model_catalog() -> None:
    """Build the memoized model catalog in the background; never raises."""
    try:
        from ctx.ai.models import get_all_models

        get_all_models()
    except Exception:
        log.debug("model catalog warm-up failed", exc_info=True)


def _active_plugin_host() -> Any:
    """The composition the process booted, or ``None``.

    Imported lazily and defensively: ``ctx.agent`` must stay usable without a
    composition mounted, which is how the SDK and the tests drive it.
    """
    try:
        from ctx.plugins.bootstrap import active_host

        return active_host()
    except Exception:  # pragma: no cover - a broken composition must not brick the runtime
        return None


def default_base_url_for_api(api_type: ApiType) -> str | None:
    if api_type == ApiType.OPENAI_SDK:
        return os.environ.get("CTX_BASE_URL", "https://api.openai.com/v1")
    return None


def default_base_url_for_provider(provider: str | None) -> str | None:
    """Return the canonical base URL for a known provider, if any."""
    if not provider:
        return None
    from ctx.ai.dynamic_models import DYNAMIC_PROVIDERS

    config = DYNAMIC_PROVIDERS.get(provider)
    if config is not None:
        return config.base_url
    return None


def create_provider(api_type: ApiType, config: ProviderConfig) -> BaseProvider:
    """Instantiate a provider, attaching any dynamic-provider default headers."""
    merged_headers = dict(config.default_headers or {})
    merged_headers.update(get_dynamic_provider_headers(config.provider or ""))
    final_config = (
        config
        if not merged_headers
        else ProviderConfig(
            api_key=config.api_key,
            base_url=config.base_url,
            model=config.model,
            max_tokens=config.max_tokens,
            temperature=config.temperature,
            thinking_level=config.thinking_level,
            provider=config.provider,
            session_id=config.session_id,
            openai_compat_auth_mode=config.openai_compat_auth_mode,
            anthropic_compat_auth_mode=config.anthropic_compat_auth_mode,
            default_headers=merged_headers,
            thinking_level_map=config.thinking_level_map,
        )
    )
    return get_provider_class(api_type)(final_config)


@dataclass
class RuntimeInitResult:
    provider_error: str | None = None


@dataclass
class CompactionResult:
    tokens_before: int
    tokens_after: int = 0
    summary: str = ""


@dataclass
class HandoffResult:
    prompt: str
    source_session: Session
    new_session: Session


@dataclass
class TreeNavigationResult:
    editor_text: str | None = None


def _script_callable(tool: BaseTool) -> bool:
    """Whether an MCP tool is reachable at all, i.e. its exposure is not `hidden`.

    A built-in has no exposure and is always reachable. A tool that a
    configuration calls unreachable should not be carried in the session's list
    at all: every consumer already excludes it, but leaving it in place means
    the next consumer has to remember.
    """
    try:
        from ctx.mcp.exposure import SCRIPT_CALLABLE  # ty: ignore[import-not-found]
    except ImportError:
        # ctx.mcp ships in ctx-agent; without it there are no exposure-tagged
        # tools, so nothing is script-callable.
        SCRIPT_CALLABLE: frozenset[str] = frozenset()  # noqa: N806

    exposure = getattr(tool, "exposure", None)
    return exposure is None or exposure in SCRIPT_CALLABLE


def _harness_codemode() -> Any:
    """The harness's own ``codemode`` tool, or ``None``.

    Narrowed by wiring surface rather than by name lookup. The registry is
    global, so an extension can register something also called ``codemode``;
    handing *it* this session's tool list and permission config would wire an
    unrelated tool into the agent's governance. The surface is declared in
    :mod:`ctx.agent.tools.base` because the tool itself ships in the product
    package, which the harness must not import.
    """
    tool = get_tool(CODEMODE_TOOL_NAME)
    return tool if isinstance(tool, CodemodeWiredTool) else None


def _harness_tool_search() -> Any:
    """The harness's own ``tool_search`` tool, or ``None``. See :func:`_harness_codemode`."""
    tool = get_tool(TOOL_SEARCH_TOOL_NAME)
    return tool if isinstance(tool, ToolSearchWiredTool) else None


class ConversationRuntime:
    def __init__(
        self,
        *,
        cwd: str,
        model: str | None = None,
        model_provider: str | None = None,
        api_key: str | None = None,
        base_url: str | None = None,
        thinking_level: str | None = None,
        tools: list[BaseTool],
        openai_compat_auth_mode: AuthMode = "auto",
        anthropic_compat_auth_mode: AuthMode = "auto",
        extensions: EventBus | None = None,
        agent_registry: AgentRegistry | None = None,
        active_agent: LoadedAgent | None = None,
        progress_callback: Callable[[str, dict], None] | None = None,
        plugins: Any = None,
        warm_model_catalog: bool = True,
    ) -> None:
        self.cwd = cwd
        self._progress_callback = progress_callback
        self._background_manager = None  # installed via ensure_background_manager
        self._background_manager_token = None
        self.agent: Agent | None = None
        #: Lookup key this runtime registered ``self.agent`` under in
        #: ``ctx.agentInstances``, when the composition provides it.
        self._agent_instance_key: str | None = None
        #: The plugin composition this runtime reads its seams from. Falls back
        #: to whatever the process booted, so an embedder that passes nothing
        #: still gets the composed tool set.
        self.plugins = plugins if plugins is not None else _active_plugin_host()

        # Resolve the initial agent (CLI > env > config > none). The CLI and
        # the launch path may pass an explicit ``active_agent``; otherwise we
        # use the registry's default.
        self.agent_registry = agent_registry or AgentRegistry()
        if active_agent is not None:
            self.agent_registry.set_active(active_agent.definition.name)

        # Use last selected settings if not explicitly provided
        if model is None or model_provider is None or thinking_level is None:
            last_selected = get_last_selected()
            if model is None:
                self.model = last_selected.model_id or ctx_config.llm.default_model or ""
            else:
                self.model = model

            if model_provider is None:
                self.model_provider = last_selected.provider or (
                    ctx_config.llm.default_provider
                    if model is None and not last_selected.model_id
                    else None
                )
            else:
                self.model_provider = model_provider

            if thinking_level is None:
                self.thinking_level = (
                    last_selected.thinking_level or ctx_config.llm.default_thinking_level or "high"
                )
            else:
                self.thinking_level = thinking_level
        else:
            self.model = model
            self.model_provider = model_provider
            self.thinking_level = thinking_level

        self.api_key = api_key
        self.base_url = base_url
        self.tools = tools
        # MCP tools are held apart from `tools` because they arrive after the
        # tool set is built and must survive a reload. See `_sync_mcp_tools`.
        self._mcp_tools: list[BaseTool] = []
        self._mcp_tool_names: set[str] = set()
        self._mcp_manager: Any = None
        self.openai_compat_auth_mode: AuthMode = openai_compat_auth_mode
        self.anthropic_compat_auth_mode: AuthMode = anthropic_compat_auth_mode
        self.extensions = extensions
        #: Whether this runtime currently owns the `codemode` singleton's wiring.
        self._codemode_wired = False

        self._sync_mcp_tools()

        self.provider: BaseProvider | None = None
        #: Providers replaced by ``switch_model`` whose ``aclose()`` hasn't run
        #: yet. Holding the reference keeps a replaced provider's aiohttp
        #: session from being GC'd as "Unclosed connector"; it's closed on
        #: replacement (scheduled) and finally in ``close()``.
        self._retired_providers: list[BaseProvider] = []
        #: Scheduled ``aclose()`` tasks for retired providers (kept referenced).
        self._provider_close_tasks: list[asyncio.Task] = []
        self.session: Session | None = None
        self.context: Context | None = None

        # The system prompt can carry the live todo list; the todo tool fires
        # this callback after every mutation so the next turn sees it fresh.
        # The todo tool ships in the coding-agent product (ctx-agent); a bare
        # ``ctx`` install simply has no todo list to refresh.
        try:
            from ctx.code.tools.todo import (
                register_todo_refresh,  # ty: ignore[missing-module-member]
            )
        except ImportError:
            pass
        else:
            register_todo_refresh(self._on_todos_changed)

        # Warm the model catalog off the UI thread: building it cold costs
        # ~1.5s (limits-DB parse + fuzzy enrichment), and /model reads the
        # memoized result, so pre-building here makes the picker open in ms.
        # A host whose picker is provider-scoped opts out and warms only the
        # slice it can show (see ``vx.app``), which is seconds cheaper.
        import threading

        if warm_model_catalog:
            threading.Thread(target=_warm_model_catalog, daemon=True).start()

    # ---- agent lifecycle ------------------------------------------------

    @property
    def active_agent(self) -> LoadedAgent | None:
        return self.agent_registry.active

    def set_active_agent(self, name: str | None) -> LoadedAgent | None:
        """Switch the active agent. Returns the new active agent (or None)."""
        previous = self.agent_registry.active
        resolved = self.agent_registry.set_active(name)
        if resolved is None and name is not None:
            return None
        # Persist last-selected.
        set_last_selected(
            self.model,
            self.model_provider,
            self.thinking_level,
            agent=resolved.definition.name if resolved else None,
        )
        # Wire the agent's event handlers into the extensions bus (if any).
        if resolved is not None and self.extensions is not None:
            resolved.wire_handlers(self.extensions)
        # Rebuild the tool/command set and re-render the system prompt.
        self._apply_active_agent_to_runtime()
        # Fire AGENT_ACTIVATED for the first activation, AGENT_CHANGED for
        # subsequent switches. Done in fire-and-forget style so the UI
        # event loop is not blocked.
        if self.extensions is not None:
            try:
                loop = asyncio.get_event_loop()
                if loop.is_running():
                    tasks: list[asyncio.Task] = []
                    if resolved is not None:
                        tasks.append(
                            loop.create_task(
                                self.extensions.emit(
                                    "agent_activated", agent=resolved.definition.name
                                )
                            )
                        )
                    if previous is not resolved:
                        tasks.append(
                            loop.create_task(
                                self.extensions.emit(
                                    "agent_changed",
                                    previous=previous.definition.name if previous else None,
                                    current=resolved.definition.name if resolved else None,
                                )
                            )
                        )
                    # Keep references so the tasks aren't GC'd before they run.
                    self._pending_agent_event_tasks = tasks
            except RuntimeError:
                # No running loop (tests, headless pre-init); skip.
                pass
        return resolved

    def cycle_active_agent(self) -> LoadedAgent | None:
        """Cycle to the next agent (Shift+Tab). Returns the new active one."""
        new = self.agent_registry.cycle()
        set_last_selected(
            self.model,
            self.model_provider,
            self.thinking_level,
            agent=new.definition.name if new else None,
        )
        if new is not None and self.extensions is not None:
            new.wire_handlers(self.extensions)
        self._apply_active_agent_to_runtime()
        if self.extensions is not None and new is not None:
            try:
                loop = asyncio.get_event_loop()
                if loop.is_running():
                    self._pending_agent_event_tasks = [
                        loop.create_task(
                            self.extensions.emit("agent_activated", agent=new.definition.name)
                        )
                    ]
            except RuntimeError:
                pass
        return new

    def cycle_active_tool_group(self) -> str | None:
        """Cycle to the next tool group for the active agent. Returns the new group."""
        group = self.agent_registry.cycle_tool_group()
        self._apply_active_agent_to_runtime()
        if self.extensions is not None and group is not None:
            with contextlib.suppress(Exception):
                loop = asyncio.get_event_loop()
                if loop.is_running():
                    self._pending_agent_event_tasks = [
                        loop.create_task(
                            self.extensions.emit(
                                "tool_group_changed",
                                agent=(
                                    self.agent_registry.active.definition.name
                                    if self.agent_registry.active
                                    else None
                                ),
                                group=group,
                            )
                        )
                    ]
        return group

    def _apply_active_agent_to_runtime(self) -> None:
        """Recompute the active tool set + system prompt for the new agent."""
        active = self.active_agent
        from ctx.agent.tools import get_all_tools, get_default_tools

        base_pool: dict[str, BaseTool] = get_all_tools()
        base_names: list[str] = get_default_tools()

        # The active agent's local tools are the only session-level extras.
        ext_tools: list[BaseTool] = list(active.local_tools.values()) if active else []

        # Determine the effective allow list: profile-level tool groups win
        # over ``tools_allow``.
        allow = None
        if active is not None:
            group = active.definition.active_tool_group
            if group and active.definition.tool_groups:
                group_tools = active.definition.tool_groups.get(group)
                if group_tools:
                    allow = list(group_tools)
            if allow is None and active.definition.tools_allow:
                allow = list(active.definition.tools_allow)
        deny = active.definition.tools_deny if active else []
        # The agent's own local tools are exempt from its allow/deny filters:
        # they were explicitly contributed by the agent, not pulled from the
        # base pool. This lets a profile ship local tools while still
        # restricting the built-in set.
        always_keep = set(active.local_tools.keys()) if active else set()

        new_tools = _agent_tool_filter(
            base_names,
            base_pool,
            {t.name: t for t in ext_tools},
            allow,
            deny,
            always_keep=always_keep,
        )
        self.tools = new_tools
        # The filter rebuilt the set from the built-in pool, so the MCP tools
        # have to be merged back in.
        self._sync_mcp_tools()

        # Apply the agent's model/provider/thinking overrides.
        if active is not None:
            d = active.definition
            if d.model is not None:
                self.model = d.model
            if d.provider is not None:
                self.model_provider = d.provider
            if d.thinking_level is not None:
                self.thinking_level = d.thinking_level

        # Keep the delegate_subagent tool's parent context in sync with the active
        # tool/agent/model state so sub-agents dispatched via ``Task``
        # see fresh data. (TUI also installs its own progress_callback
        # in ConversationRuntime; this call only refreshes the static
        # fields and is safe to repeat.)
        self._refresh_dispatcher_context()

        # Recompute the system prompt (if the agent is initialized).
        if self.agent is not None and self.context is not None:
            self._rebuild_system_prompt()

    def _on_todos_changed(self) -> None:
        """Rebuild the system prompt when the todo list mutates.

        Only worth the rebuild when the todo section is enabled; otherwise the
        prompt cannot contain it and rebuilding would bust the cached prefix
        for nothing.
        """
        if ctx_config.llm.system_prompt.todo_context:
            self._rebuild_system_prompt()

    def _rebuild_system_prompt(self) -> None:
        """Re-render the system prompt against the active agent.

        Called after a tool/model change that should be visible to the
        model on the next turn.
        """
        active = self.active_agent
        extra = active.definition.instructions if active is not None else None
        mode = active.definition.instructions_mode if active is not None else "append"
        # Filter skills to the ones explicitly listed by the active agent, if any.
        agent_skills: list[Any] | None = None
        if active is not None and active.definition.skills and self.context is not None:
            names = set(active.definition.skills)
            agent_skills = [s for s in self.context.skills if s.name in names or s.path in names]
        prompts = self._prompt_service()
        if prompts is None:
            new_prompt = build_system_prompt(
                self.cwd,
                context=self.context,
                tools=self.declared_tools(),
                extra_instructions=extra,
                extra_instructions_mode=mode,
                skills=agent_skills,
            )
        else:
            new_prompt = prompts.build(
                self.cwd,
                self.declared_tools(),
                context=None,
                extra_instructions=extra,
                extra_instructions_mode=mode,
                skills=agent_skills,
            )
        # Agent._system_prompt is intentionally a private attribute we
        # rebuild on activation; the type checker doesn't know that.
        if self.agent is not None:
            self.agent._system_prompt = new_prompt

    def set_progress_callback(self, cb: Callable[[str, dict], None] | None) -> None:
        self._progress_callback = cb
        self._refresh_dispatcher_context()

    def _refresh_dispatcher_context(self) -> None:
        """Re-install the dispatcher context used by sub-agent tools.

        Generic ctx infrastructure: any tool that wants to dispatch a
        sub-agent (e.g. the example ``Task`` tool shipped in
        ``examples/extensions/``) reads from this slot. Idempotent —
        keeps the existing ``progress_callback`` if one was installed
        (typically by the TUI). Called on initialize, agent change,
        model change, and thinking-level change.
        """
        from ctx.agent.dispatcher import DispatcherContext, get_context, set_context

        if self.provider is None or self.agent is None:
            return
        existing = get_context()
        set_context(
            DispatcherContext(
                provider=self.provider,
                model=self.model,
                model_provider=self.model_provider,
                base_url=self.base_url,
                thinking_level=self.thinking_level,
                agent_registry=self.agent_registry,
                cwd=self.cwd,
                system_prompt=self.agent._system_prompt,
                progress_callback=self._progress_callback
                or (existing.progress_callback if existing else None),
                background_manager=self._background_manager,
                session=self.session,
            )
        )

    def ensure_background_manager(self) -> Any:
        """Lazily construct the :class:`BackgroundTaskManager`.

        Idempotent: a second call returns the same instance. Installs
        the manager into the dispatcher context (via the contextvar)
        so the :class:`TaskTool` can schedule background sub-agents.
        """
        if self._background_manager is None:
            from ctx.agent.background import BackgroundTaskManager, set_manager

            self._background_manager = BackgroundTaskManager()
            self._background_manager_token = set_manager(self._background_manager)
            # Refresh the dispatcher context so the new manager is
            # visible to tools dispatched in this process.
            self._refresh_dispatcher_context()
            if self.agent is not None:
                self.agent._background_manager = self._background_manager
        return self._background_manager

    async def close(self) -> None:
        """Tear down the runtime, cancelling any background sub-agents.

        Called by both the TUI's ``on_unmount`` and the headless
        ``finally`` to ensure no background tasks outlive the parent
        session. Restores the previous dispatcher-contextvar value
        so a second runtime in the same process starts clean.
        """
        if self._background_manager is not None:
            try:
                await self._background_manager.close()
            except Exception:
                log.exception("BackgroundTaskManager.close failed")
            self._background_manager = None
            if self.agent is not None:
                self.agent._background_manager = None
        if self._background_manager_token is not None:
            from ctx.agent.background import reset_manager

            try:
                reset_manager(self._background_manager_token)
            except Exception:
                log.exception("Failed to reset background manager contextvar")
            self._background_manager_token = None
        # A stdio MCP server is a child process holding a pipe. Closing the
        # manager is the only thing that takes it down; leaking one orphans
        # the process for as long as it decides to live.
        if self._mcp_manager is not None:
            try:
                await self._mcp_manager.close()
            except Exception:
                log.exception("MCP manager close failed")
            self._mcp_manager = None
            self._mcp_tools = []
            self._mcp_tool_names = set()

        # Hand the codemode singleton back before the tool list goes stale, so a
        # later session does not inherit this one's tools and permission config.
        if self.provider is not None:
            try:
                await self.provider.aclose()
            except Exception:
                log.exception("Provider aclose failed")
            self.provider = None
        # Providers replaced by switch_model whose scheduled close hasn't run
        # (or wasn't possible without a loop) still hold sessions; close them.
        if self._provider_close_tasks:
            await asyncio.gather(*list(self._provider_close_tasks), return_exceptions=True)
            self._provider_close_tasks.clear()
        retired = self._retired_providers
        self._retired_providers = []
        for provider in retired:
            try:
                await provider.aclose()
            except Exception:
                log.exception("Retired provider aclose failed")
        self._unwire_codemode()
        self._unregister_agent_instance()

        try:
            from ctx.code.tools.todo import (
                unregister_todo_refresh,  # ty: ignore[missing-module-member]
            )
        except ImportError:
            pass
        else:
            unregister_todo_refresh(self._on_todos_changed)

    def active_commands(self) -> dict:
        """The current slash-command dict (the active agent's local commands).

        Used by the TUI to route ``/foo`` invocations the built-ins did not
        claim.
        """
        return compose_active_commands(base_commands={}, active_agent=self.active_agent)

    @property
    def plugin_ctx(self) -> Any:
        """The composition's root context, or ``None`` when none is mounted."""
        host = self.plugins
        return host.base if host is not None else None

    def _prompt_service(self) -> Any:
        """``ctx.prompts`` when the composition provides one, else ``None``."""
        ctx = self.plugin_ctx
        if ctx is not None and "prompts" in ctx:
            return ctx.prompts
        return None

    def _agent_instances(self) -> Any:
        """``ctx.agentInstances`` when the composition provides one, else ``None``."""
        ctx = self.plugin_ctx
        if ctx is not None and "agentInstances" in ctx:
            return ctx.agentInstances
        return None

    def _register_agent_instance(self, agent: Agent, session: Session) -> None:
        """Publish ``agent`` to ``ctx.agentInstances`` so hosts can find live engines."""
        service = self._agent_instances()
        if service is None:
            return
        try:
            key = str(getattr(session, "id", "") or "") or f"agent-{id(agent)}"
            service.register(agent, owner=self, key=key)
            self._agent_instance_key = key
        except Exception:
            log.debug("agentInstances registration failed", exc_info=True)

    def _unregister_agent_instance(self) -> None:
        """Drop the current agent's ``ctx.agentInstances`` entry, if any."""
        key = self._agent_instance_key
        self._agent_instance_key = None
        service = self._agent_instances()
        if service is None or key is None:
            return
        try:
            service.unregister(key)
        except Exception:
            log.debug("agentInstances unregister failed", exc_info=True)

    def resolve_system_prompt(
        self, session: Session | None = None, context: Context | None = None
    ) -> str:
        active = self.active_agent
        extra = active.definition.instructions if active is not None else None
        mode = active.definition.instructions_mode if active is not None else "append"
        skills = self._agent_skills(active, context)
        prompts = self._prompt_service()
        if prompts is None:
            built = build_system_prompt(
                self.cwd,
                context=context,
                tools=self.declared_tools(),
                extra_instructions=extra,
                extra_instructions_mode=mode,
                skills=skills,
            )
        else:
            built = prompts.build(
                self.cwd,
                self.declared_tools(),
                context=None,
                extra_instructions=extra,
                extra_instructions_mode=mode,
                skills=skills,
            )
        # An active agent's instructions are per-session state, so a cached
        # prompt from a different agent would be wrong; without one, the session
        # header's prompt is authoritative and cheaper than a rebuild.
        if active is not None:
            return built
        return (session.system_prompt if session else None) or built

    def _agent_skills(self, active: Any, context: Any) -> list[Any] | None:
        """The skill subset the active agent lists, or ``None`` for all of them."""
        if active is None or not getattr(active.definition, "skills", None) or context is None:
            return None
        names = set(active.definition.skills)
        return [s for s in context.skills if s.name in names or s.path in names]

    # ---- MCP -------------------------------------------------------------

    @property
    def mcp_manager(self) -> Any:
        return self._mcp_manager

    def ensure_mcp_manager(self) -> Any:
        """Build the MCP manager on first use.

        Lazy, for the same reason extensions are: a session with no
        ``mcp.json`` should pay nothing for the integration.
        """
        if self._mcp_manager is None:
            # Imported here rather than at module scope: ctx.mcp builds on the
            # harness tool contract in ctx.agent.tools, so a top-level
            # import would close the dependency loop. The package ships in
            # ctx-agent; a bare ctx-sdk install simply has no MCP integration.
            try:
                from ctx.mcp.manager import McpManager  # ty: ignore[import-not-found]
            except ImportError:
                return None

            self._mcp_manager = McpManager(cwd=self.cwd)
            self._mcp_manager.on_tools_changed(self._on_mcp_tools_changed)
        return self._mcp_manager

    async def connect_mcp(self, startup_wait_seconds: float | None = None) -> list[BaseTool]:
        """Connect the configured servers and add their tools.

        Bounded and non-fatal: a slow or broken server reports itself on
        ``/mcp`` rather than holding up or failing the session.
        """
        manager = self.ensure_mcp_manager()
        if manager is None:
            return []
        if startup_wait_seconds is not None:
            manager.startup_wait_seconds = startup_wait_seconds
        for message in manager.errors:
            log.warning("MCP config: %s", message)
        try:
            tools = await manager.connect_all()
        except Exception as exc:
            # A broken integration must not stop the agent from starting.
            log.warning("MCP startup failed: %s", exc)
            return []
        self._mcp_tools = list(tools)
        self._sync_mcp_tools()
        return self._mcp_tools

    async def reload_mcp(self) -> list[BaseTool]:
        """Re-read ``mcp.json``, reconnect, and swap in the new tool set."""
        manager = self.ensure_mcp_manager()
        if manager is None:
            return []
        self._mcp_tools = await manager.reload()
        self._sync_mcp_tools()
        return self._mcp_tools

    def _on_mcp_tools_changed(self, tools: list[BaseTool]) -> None:
        """A server added, removed, or renamed a tool."""
        self.sync_mcp_tools(tools)

    def sync_mcp_tools(self, tools: list[BaseTool]) -> None:
        """Replace the live MCP tool set and re-derive the active tools."""
        self._mcp_tools = list(tools)
        self._sync_mcp_tools()

    def _sync_mcp_tools(self) -> None:
        """Merge the current MCP tools into the active tool set.

        MCP tools are appended *after* an agent profile's allow/deny filter
        rather than put through it. A profile pinning an explicit
        ``tools_allow`` is describing the built-in surface; silently deleting
        every MCP tool because of it would be surprising and hard to diagnose.

        What *is* filtered here is exposure, and it is the whole reason the
        taxonomy exists. A ``codemode`` or ``deferred`` tool is not declared to
        the model as an ordinary tool call -- it is reachable only by writing a
        script, or by finding it with ``tool_search``. Leaving those declared
        would mean a two-hundred-tool server still costs two hundred tool
        definitions every turn, which is precisely the cost the setting was
        introduced to avoid. Only ``direct`` (and a built-in, which has no
        exposure) stays in the declared set.

        A ``hidden`` tool is dropped from ``self.tools`` outright rather than
        filtered by each consumer. Every consumer -- the declared set, the
        sandbox, ``tool_search`` -- already excludes it, but a tool this
        configuration calls unreachable should not be sitting in the session's
        tool list for some future consumer to forget to check.
        """

        kept = [t for t in self.tools if t.name not in self._mcp_tool_names]
        # `SCRIPT_CALLABLE` covers every exposure except `hidden`, `direct`
        # included: a tool the model can call directly can also be composed into
        # a script.
        reachable = [t for t in self._mcp_tools if _script_callable(t)]
        self.tools = kept + reachable
        # Names of *all* the server's tools, reachable or not, so that a tool
        # which becomes hidden later is still cleaned out of the live set.
        self._mcp_tool_names = {t.name for t in self._mcp_tools}
        self._wire_codemode()
        # Wired here rather than from inside ``_wire_codemode``: the search tool
        # does not need the sandbox, and a profile that mounts ``tool_search``
        # without ``codemode`` (``minimal``) still has to be able to load a
        # ``deferred`` tool it finds.
        self._wire_tool_search()
        if self.agent is not None:
            self.agent.tools = self.declared_tools()
        if self.agent is not None and self.context is not None:
            self._rebuild_system_prompt()

    def declared_tools(self) -> list[BaseTool]:
        """The tools sent to the provider, which is not the same as the pool.

        Every tool this session can reach, minus the ones whose exposure says the
        model should not be offered them directly. A ``codemode`` tool is still
        in ``self.tools`` -- a script can call it, ``tool_search`` can find it,
        and ``codemode`` lists it -- it is simply not a tool the model may invoke
        by name.
        """
        try:
            from ctx.mcp.exposure import declared_to_model  # ty: ignore[import-not-found]
        except ImportError:
            # No ctx.mcp: nothing carries an exposure tag, so every tool is
            # model-declared.
            declared = list(self.tools)
        else:
            declared = [t for t in self.tools if declared_to_model(getattr(t, "exposure", None))]
        search = self._tool_search_if_useful()
        if search is not None and not any(t.name == search.name for t in declared):
            declared.append(search)
        return declared

    def _tool_search_if_useful(self) -> BaseTool | None:
        """``tool_search``, but only when there is something for it to find.

        The tool is registered rather than default-on, so a session that has
        nothing to search never pays for it: a declaration is sent on every turn,
        and the tool's entire job is finding tools this session has *not* been
        offered. A session with a ``codemode``, ``codemode-deferred`` or
        ``deferred`` MCP server is exactly the case it exists for, which is the
        only case it appears in -- the rule pi-mono uses, activating
        ``tool_search`` for a server with ``deferred`` exposure.

        An agent profile that denies it by name keeps it denied. The pool the
        search draws from is built by that profile's filter, and re-adding a
        tool a profile named would be the same un-deny ``_activate_tools`` was
        fixed to close.
        """
        try:
            from ctx.mcp.exposure import SCRIPT_DISCOVERABLE  # ty: ignore[import-not-found]
        except ImportError:
            SCRIPT_DISCOVERABLE: frozenset[str] = frozenset()  # noqa: N806

        if not any(getattr(t, "exposure", None) in SCRIPT_DISCOVERABLE for t in self.tools):
            return None
        active = self.active_agent
        if active is not None and TOOL_SEARCH_TOOL_NAME in (active.definition.tools_deny or []):
            return None
        return get_tool(TOOL_SEARCH_TOOL_NAME)

    def _wire_codemode(self) -> None:
        """Point the ``codemode`` tool at this session's live tool set.

        Without this the sandbox builds its catalog from the global tool
        registry, which by construction contains no MCP tools -- a connected
        server's tools would be reachable by the model as ordinary tool calls
        and invisible to every script, which is backwards: code mode is the
        mechanism that makes a large MCP tool set affordable at all.

        Also supplies the permission gate and the extension bus, so a tool called
        from inside a script is governed exactly like one the model called
        directly. Omitting them would leave a script as a way around both.

        The ``codemode`` tool is a registry singleton, so a second runtime in the
        same process takes the wiring over from the first. :meth:`_unwire_codemode`
        on shutdown gives it back, or a closed session would keep answering with
        its tool list and its permission config.
        """
        tool = _harness_codemode()
        if tool is None:
            return
        # A bound method, not a lambda: ``_unwire_codemode`` identifies the owner
        # by ``__self__``, and a plain function has no owner to compare.
        tool.tool_source = self._codemode_tool_source
        tool.extensions = self.extensions
        tool.permission = self._codemode_permission
        self._codemode_wired = True
        refresh = getattr(tool, "refresh", None)
        if callable(refresh):
            # Rebuild now rather than waiting for the next fingerprint check, so
            # the description rebuilt alongside the system prompt already reflects
            # the new tool set.
            refresh()

    def _codemode_tool_source(self) -> list[BaseTool]:
        return list(self.tools)

    def _wire_tool_search(self) -> None:
        """Let ``tool_search`` promote a match into the model's tool list.

        Without the activate callback the tool would find a tool and tell the
        model about it, and the model's next attempt to call it would fail as an
        unknown name. Reporting a capability it cannot reach is worse than
        staying quiet about it, so finding and loading are one operation or the
        search is not worth having.

        Called from ``_sync_mcp_tools`` rather than from ``_wire_codemode``,
        because the tool is declared on its own terms and a composition with no
        ``codemode`` row still has MCP servers to search.
        """
        tool = _harness_tool_search()
        if tool is None:
            return
        tool.tool_source = self._codemode_tool_source
        tool.activate = self._activate_tools

    def _activate_tools(self, names: Sequence[str]) -> None:
        """Declare the named tools and rebuild the prompt.

        The prompt is rebuilt because the newly-loaded tool's description has to
        be in the *next* request, not the one that searched for it.

        Only a tool already in ``self.tools`` is promoted. This used to widen the
        lookup to every registered tool, which meant a search could pull back one
        the active agent profile had denied by name -- the model asking for it by
        description was enough to un-deny it. The pool a search draws from is
        already this set, so a match is by construction something this session is
        allowed to have.

        Promotion re-exposes the tool as ``direct``, and that is where the load
        actually happens. ``declared_tools`` filters on exposure, so appending a
        ``deferred`` tool to the pool left it exactly as unreachable as before:
        the search would say "available from your next call" and the next request
        would not offer it. ``direct`` is still script-callable, so a script keeps
        composing what a search found, and the tool drops out of
        ``searchable()`` -- it is declared now, so there is nothing left to find.

        A match is in the pool by construction, so there is no append: it used to
        add every match a second time, which became a duplicate tool definition
        the moment a promoted tool was declared.
        """
        allowed = {t.name: t for t in self.tools}
        fresh = [allowed[name] for name in names if name in allowed]
        if not fresh:
            return
        for tool in fresh:
            if getattr(tool, "exposure", None) is not None:
                # `exposure` is an MCP-tool attribute the harness never imports,
                # so it is set dynamically rather than assigned.
                setattr(tool, "exposure", None)  # noqa: B010
        if self.agent is not None:
            self.agent.tools = self.declared_tools()
        if self.agent is not None and self.context is not None:
            self._rebuild_system_prompt()

    def _unwire_codemode(self) -> None:
        """Release the ``codemode`` tool's wiring, if this runtime still holds it.

        Checked by identity rather than done unconditionally: a runtime that
        has already been replaced must not strip the wiring the live one just
        installed, or the next script would fall back to the bare registry and
        silently lose every MCP tool.
        """
        if not getattr(self, "_codemode_wired", False):
            return
        tool = _harness_codemode()
        if tool is None or tool.tool_source is None:
            return
        if getattr(tool.tool_source, "__self__", None) is not self:
            # A newer runtime already took the wiring. Stripping it here would
            # drop the live session's tool list and silently lose every MCP tool.
            return
        tool.tool_source = None
        tool.extensions = None
        tool.permission = None
        self._codemode_wired = False
        search = _harness_tool_search()
        if search is not None:
            search.tool_source = None
            search.activate = None
        refresh = getattr(tool, "refresh", None)
        if callable(refresh):
            refresh()

    def _codemode_permission(self, tool: BaseTool, arguments: dict) -> Any:
        """The session's permission decision, for a call made inside a script.

        ``PROMPT`` reaches the script as a refusal rather than an auto-approve,
        and the model is told to call the tool directly instead. A script is a way
        to do the ungated calls together, not a way to get a gated one done
        without the user seeing it.
        """
        from ctx.core.permissions import check_permission

        return check_permission(tool, arguments, ctx_config)

    def _provider_config(
        self,
        *,
        model: str,
        provider: str | None,
        base_url: str | None,
        thinking_level: str | None = None,
        session_id: str | None = None,
    ) -> ProviderConfig:
        info = get_model(model, provider)
        return ProviderConfig(
            api_key=self.api_key,
            base_url=base_url,
            model=model,
            max_tokens=get_max_tokens(model),
            thinking_level=thinking_level or self.thinking_level,
            provider=provider,
            session_id=session_id,
            openai_compat_auth_mode=self.openai_compat_auth_mode,
            anthropic_compat_auth_mode=self.anthropic_compat_auth_mode,
            thinking_level_map=getattr(info, "thinking_level_map", None)
            if info is not None
            else None,
        )

    def _model_api_and_base_url(
        self, model: str, provider: str | None
    ) -> tuple[ApiType, str | None]:
        model_info = get_model(model, provider)
        if model_info:
            return model_info.api, self.base_url or model_info.base_url
        # Fall back to the dynamic catalog (cache-only) so `--model foo --provider kilo`
        # at startup resolves to the right endpoint without a network call.
        dynamic = find_dynamic_model(model, provider)
        if dynamic is not None:
            return dynamic.api, self.base_url or dynamic.base_url
        api_type = resolve_provider_api_type(provider)
        provider_default = default_base_url_for_provider(provider)
        return api_type, self.base_url or provider_default or default_base_url_for_api(api_type)

    def _new_agent(
        self, provider: BaseProvider, session: Session, context: Context | None = None
    ) -> Agent:
        context = context or Context.load(self.cwd)
        # The declared set, not the pool: `Agent` is what sends the request.
        tools = self.declared_tools()
        system_prompt = self.resolve_system_prompt(session, context=context)
        loop = self.plugin_ctx.agentLoop if "agentLoop" in (self.plugin_ctx or {}) else None
        if loop is not None:
            # The composition's driver, not the built-in one.
            agent = loop.create(
                provider,
                tools,
                session,
                cwd=self.cwd,
                context=context,
                system_prompt=system_prompt,
                extensions=self.extensions,
            )
        else:
            agent = Agent(
                provider=provider,
                tools=tools,
                session=session,
                cwd=self.cwd,
                context=context,
                system_prompt=system_prompt,
                extensions=self.extensions,
            )
        self._apply_model_info(agent)
        # Publish the live engine last: a replaced agent is unregistered only
        # once its successor exists, so the registry never goes empty mid-swap.
        self._unregister_agent_instance()
        self._register_agent_instance(agent, session)
        return agent

    def _lookup_model_info(self) -> Model | None:
        """Resolve the active model, tolerating stale provider labels.

        Resumed sessions can carry a provider name recorded under legacy
        resolution (e.g. ``openai`` for a custom gateway). Retry without
        the provider filter before giving up so the model's real context
        window is not silently replaced by the harness default.
        """
        info = get_model(self.model, self.model_provider)
        if info is None and self.model_provider:
            info = find_dynamic_model(self.model, None)
            if info is not None:
                log.warning(
                    "Model %r not found under provider %r; matched via catalog as %r",
                    self.model,
                    self.model_provider,
                    info.provider,
                )
        return info

    def _apply_model_info(self, agent: Agent) -> None:
        """Push the active model's limits onto the agent engine config.

        Called on every agent creation/reuse path so overflow compaction
        always sees the model's true context window instead of falling
        back to ``agent.default_context_window``.
        """
        info = self._lookup_model_info()
        if info is None:
            log.warning(
                "No catalog entry for model %r (provider %r); using default "
                "context window %s for compaction",
                self.model,
                self.model_provider,
                agent.config.context_window or "unset",
            )
            return
        agent.config.context_window = info.context_window
        agent.config.max_output_tokens = info.max_tokens

    def initialize(
        self, *, resume_session: str | None = None, continue_recent: bool = False
    ) -> RuntimeInitResult:
        session: Session | None = None
        context = Context.load(self.cwd)
        self.context = context
        model = self.model
        model_provider = self.model_provider
        base_url_override = self.base_url
        thinking_level = self.thinking_level

        if resume_session:
            session = Session.continue_by_id(self.cwd, resume_session)
            if session.entries:
                model_info = session.model
                if model_info:
                    model_provider, model, session_base_url = model_info
                    if base_url_override is None and session_base_url:
                        base_url_override = session_base_url
                thinking_level = session.thinking_level
        elif continue_recent:
            session = Session.continue_recent(
                self.cwd,
                provider=model_provider,
                model_id=model,
                thinking_level=thinking_level,
                system_prompt=self.resolve_system_prompt(None, context=context),
            )
            if session.entries:
                model_info = session.model
                if model_info:
                    model_provider, model, session_base_url = model_info
                    if base_url_override is None and session_base_url:
                        base_url_override = session_base_url
                thinking_level = session.thinking_level

        self.base_url = base_url_override
        # Self-heal stale provider labels: older sessions could record an
        # engine class name (e.g. "openai") for a custom gateway. If the
        # labeled provider does not know this model but the catalog does,
        # adopt the catalog's canonical provider so lookups, pricing, and
        # context-window resolution all target the right entry.
        if model_provider and get_model(model, model_provider) is None:
            healed = get_model(model) or find_dynamic_model(model, None)
            if healed is not None and healed.provider != model_provider:
                log.warning(
                    "Provider %r has no model %r; using catalog provider %r instead",
                    model_provider,
                    model,
                    healed.provider,
                )
                model_provider = healed.provider
        api_type, effective_base_url = self._model_api_and_base_url(model, model_provider)
        provider_config = self._provider_config(
            model=model,
            provider=model_provider,
            base_url=effective_base_url,
            thinking_level=thinking_level,
            session_id=session.id if session else None,
        )

        provider: BaseProvider | None = None
        provider_error: str | None = None
        try:
            provider = create_provider(api_type, provider_config)
        except ValueError as e:
            provider_error = str(e)

        if provider:
            # Validate against what *this model* can express, not the
            # provider's full enum: a saved level (config default, or a
            # session recorded against a different model) can be a tier the
            # model has no wire spelling for, and keeping it would leave the
            # UI showing e.g. "max" while the request silently omits the
            # reasoning parameter and the model falls back to its own default.
            thinking_level = self._clamp_to_supported(
                thinking_level, model=model, model_provider=model_provider, provider=provider
            )
            provider.set_thinking_level(thinking_level)

        if not continue_recent and not resume_session:
            selected_model = get_model(model, model_provider) or find_dynamic_model(
                model, model_provider
            )
            if selected_model:
                model_provider = selected_model.provider
            elif not model_provider and provider is not None:
                # Last resort only: ``provider.name`` is the engine class name
                # ("openai" for every OpenAI-SDK-compatible gateway), NOT a
                # catalog provider. Never let it overwrite a real label.
                log.warning(
                    "Model %r not found in catalog; keeping unlabeled provider "
                    "as %r (engine class name)",
                    model,
                    provider.name,
                )
                model_provider = provider.name
            session = Session.create(
                self.cwd,
                provider=model_provider,
                model_id=model,
                thinking_level=thinking_level,
                system_prompt=self.resolve_system_prompt(None, context=context),
                tools=[t.name for t in self.tools],
            )
            if model_provider:
                session.append_model_change(model_provider, model, effective_base_url)

        self.model = model
        self.model_provider = model_provider
        self.thinking_level = thinking_level
        self.provider = provider
        self.session = session
        self.agent = self._new_agent(provider, session, context) if provider and session else None
        self._sync_provider_session_id()

        # Install the background-task manager before the dispatcher
        # context so delegate_subagent sees it. The TUI later overwrites
        # ``progress_callback`` with its chat-log forwarder.
        if provider and session:
            self.ensure_background_manager()
        self._refresh_dispatcher_context()

        set_last_selected(
            self.model,
            self.model_provider,
            self.thinking_level,
            agent=self.active_agent.definition.name if self.active_agent else None,
        )
        if self.model_provider and self.model:
            add_recent_model(self.model_provider, self.model)

        return RuntimeInitResult(provider_error=provider_error)

    def _sync_provider_session_id(self) -> None:
        if self.provider and self.session:
            self.provider.config.session_id = self.session.id

    def _current_provider_api_type(self) -> ApiType | None:
        if self.provider is None:
            return None
        if (model_info := get_model(self.model, self.model_provider)) is not None:
            return model_info.api
        try:
            return resolve_provider_api_type(self.model_provider)
        except ValueError:
            return ApiType(ApiType.OPENAI_SDK)

    def apply_provider_settings(
        self,
        *,
        base_url: str | None,
        openai_compat_auth_mode: AuthMode,
        anthropic_compat_auth_mode: AuthMode,
    ) -> list[str]:
        """Re-apply the provider settings config owns, rebuilding the provider.

        ``reload_config()`` updates the in-memory config, but the live provider
        was built from the *old* values: an edited ``default_base_url`` or auth
        mode would change nothing until the provider happened to be recreated
        by a model switch. This swaps the settings in place and rebuilds only
        when something actually moved, so a reload that touched no provider
        settings costs nothing and keeps the session's provider identity.

        The api key is deliberately not touched: it comes from the CLI, the
        environment, or an OAuth login rather than from ``config.yml``.
        """
        changed: list[str] = []
        if self.base_url != base_url:
            self.base_url = base_url
            changed.append("base_url")
        if self.openai_compat_auth_mode != openai_compat_auth_mode:
            self.openai_compat_auth_mode = openai_compat_auth_mode
            changed.append("openai_compat auth")
        if self.anthropic_compat_auth_mode != anthropic_compat_auth_mode:
            self.anthropic_compat_auth_mode = anthropic_compat_auth_mode
            changed.append("anthropic_compat auth")
        if not changed or self.provider is None:
            return changed

        provider_config = self._provider_config(
            model=self.model,
            provider=self.model_provider,
            base_url=self.base_url,
            session_id=self.session.id if self.session else None,
        )
        try:
            api_type = self._current_provider_api_type() or resolve_provider_api_type(
                self.model_provider or ""
            )
            replacement = create_provider(api_type, provider_config)
        except (ValueError, KeyError) as exc:
            # The old provider keeps working; an unrecoverable gateway config
            # surfaces on the next turn as its own error, which is a better
            # story than a reload that bricks the session.
            log.warning("Could not rebuild provider from reloaded settings: %s", exc)
            return changed

        replacement.set_thinking_level(self.thinking_level)
        self.provider = replacement
        if self.agent is not None:
            # The loop reads the provider off itself, so swapping only the
            # runtime's slot would leave the next turn using the old one.
            self.agent.provider = replacement
        self._sync_provider_session_id()
        return changed

    def create_session(self) -> Session:
        selected_model = get_model(self.model, self.model_provider)
        model_provider = (
            selected_model.provider
            if selected_model
            else (self.provider.name if self.provider else self.model_provider or "openai")
        )
        model_base_url = selected_model.base_url if selected_model else None
        if model_base_url is None and self.provider:
            model_base_url = self.provider.config.base_url

        session = Session.create(
            self.cwd,
            provider=model_provider,
            model_id=self.model,
            thinking_level=self.thinking_level,
            system_prompt=self.resolve_system_prompt(),
            tools=[t.name for t in self.tools],
        )
        session.append_model_change(model_provider, self.model, model_base_url)
        return session

    def new_session(self, *, reload_context: bool = False) -> Session:
        session = self.create_session()
        self.session = session
        self.model_provider = session.model[0] if session.model else self.model_provider
        self._sync_provider_session_id()
        if self.agent is not None:
            self.agent.session = session
            # The registry key follows the session, so a session swap re-keys.
            self._unregister_agent_instance()
            self._register_agent_instance(self.agent, session)
            if reload_context:
                self.agent.reload_context()
        elif self.provider is not None:
            self.agent = self._new_agent(self.provider, session)
        return session

    def _retire_provider(self, provider: BaseProvider) -> None:
        """Close a provider replaced by ``switch_model`` without blocking.

        ``switch_model`` is synchronous, but ``aclose`` is async; schedule it
        on the running loop (mirroring ``_pending_agent_event_tasks``) and keep
        the provider referenced so it isn't GC'd before its session is closed.
        With no running loop, defer closing to ``close()``.
        """
        if provider not in self._retired_providers:
            self._retired_providers.append(provider)
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        task = loop.create_task(self._aclose_retired(provider))
        self._provider_close_tasks.append(task)

        def _done(
            done_task: asyncio.Task, tasks: list[asyncio.Task] = self._provider_close_tasks
        ) -> None:
            with contextlib.suppress(ValueError):
                tasks.remove(done_task)

        task.add_done_callback(_done)

    async def _aclose_retired(self, provider: BaseProvider) -> None:
        try:
            await provider.aclose()
        except Exception:
            log.exception("Retired provider aclose failed")
        finally:
            with contextlib.suppress(ValueError):
                self._retired_providers.remove(provider)

    def switch_model(self, model: Model) -> None:
        previous_model = self.model
        old_provider = self.provider
        current_api_type = self._current_provider_api_type()
        current_provider = (
            self.provider.config.provider or self.model_provider
            if self.provider
            else self.model_provider
        )
        current_base_url = self.provider.config.base_url if self.provider else None
        base_url_changed = (current_base_url or "").rstrip("/") != (model.base_url or "").rstrip(
            "/"
        )
        provider_changed = current_provider != model.provider
        replacement_provider: BaseProvider | None = None

        if model.api != current_api_type or provider_changed or base_url_changed:
            provider_config = self._provider_config(
                model=model.id,
                provider=model.provider,
                base_url=model.base_url,
                session_id=self.session.id if self.session else None,
            )
            replacement_provider = create_provider(model.api, provider_config)

        if replacement_provider is not None:
            self.provider = replacement_provider
            # The replaced provider may hold an open aiohttp session; dropping
            # it without aclose() surfaces as aiohttp's "Unclosed connector"
            # ResourceWarning. Close it without blocking this sync call.
            if old_provider is not None and old_provider is not replacement_provider:
                self._retire_provider(old_provider)
        elif self.provider:
            self.provider.config.model = model.effective_id
            self.provider.config.base_url = model.base_url
            self.provider.config.max_tokens = get_max_tokens(model.id)
            self.provider.config.provider = model.provider
            self.provider.config.thinking_level_map = getattr(model, "thinking_level_map", None)

        self.model = model.id
        self.model_provider = model.provider

        # Reconcile the carried-over level with what the new model can express.
        # initialize() does this, but a model switch did not: the level from the
        # previous model survived, so a model that offers only low..max kept
        # showing "none" — a level it cannot send — and the info bar and the
        # provider disagreed about what was in effect.
        if self.provider is not None:
            levels = self.effective_thinking_levels
            if levels and self.thinking_level not in levels:
                clamped = clamp_thinking_level(self.thinking_level, levels)
                self.thinking_level = clamped
                self.provider.set_thinking_level(clamped)
                if self.session:
                    self.session.set_thinking_level(clamped)

        if self.session:
            self.session.set_model(model.provider, model.id, model.base_url)
        if self.agent and self.provider:
            self.agent.provider = self.provider
            # Keep the engine's limits in sync immediately (not just on the
            # next prepare_for_run) so overflow compaction never runs with
            # the previous model's context window.
            self._apply_model_info(self.agent)

        if self.extensions is not None:
            try:
                loop = asyncio.get_event_loop()
                if loop.is_running():
                    self._pending_agent_event_tasks = [
                        loop.create_task(
                            self.extensions.emit(
                                MODEL_SELECT,
                                model=model.id,
                                previous_model=previous_model,
                                source="set",
                            )
                        )
                    ]
            except RuntimeError:
                pass

        # The delegate_subagent tool's parent context needs a fresh snapshot whenever
        # the model changes.
        self._refresh_dispatcher_context()

        set_last_selected(
            self.model,
            self.model_provider,
            self.thinking_level,
            agent=self.active_agent.definition.name if self.active_agent else None,
        )
        add_recent_model(model.provider, model.id)

    def set_thinking_level(self, level: str) -> None:
        previous_level = self.thinking_level
        if self.provider is None:
            return
        # Clamp into the offered set: a restored session or a model switch can
        # hand us a level this model doesn't support, and the picker/cycle are
        # the only places allowed to change it. Anything else is a no-op rather
        # than an error escaping into the TUI.
        levels = self.effective_thinking_levels
        if levels and level not in levels:
            level = clamp_thinking_level(level, levels)
        self.thinking_level = level
        self.provider.set_thinking_level(level)
        if self.session:
            self.session.set_thinking_level(level)

        if self.extensions is not None:
            try:
                loop = asyncio.get_event_loop()
                if loop.is_running():
                    self._pending_agent_event_tasks = [
                        loop.create_task(
                            self.extensions.emit(
                                THINKING_LEVEL_SELECT, level=level, previous_level=previous_level
                            )
                        )
                    ]
            except RuntimeError:
                pass

        # Refresh the delegate_subagent tool's parent context so sub-agents inherit
        # the new thinking level on the next dispatch.
        self._refresh_dispatcher_context()

        set_last_selected(
            self.model,
            self.model_provider,
            self.thinking_level,
            agent=self.active_agent.definition.name if self.active_agent else None,
        )

    def set_session_name(self, name: str) -> None:
        if self.session is not None:
            self.session.set_name(name)

    # ---- agent inbox passthroughs -----------------------------------------
    #
    # The live engine owns the inbox lanes (see ctx.agent.loop.Agent); the
    # runtime forwards so hosts holding only the runtime can still steer a
    # running conversation. With no agent yet there is nothing to queue into,
    # so the calls are a logged no-op rather than an error.

    def followup(self, message: str | UserMessage) -> None:
        """Queue ``message`` for delivery at the agent's next turn boundary."""
        self._agent_inbox("followup", message)

    def steer(self, message: str | UserMessage) -> None:
        """Queue ``message`` for delivery mid-turn, before the next model call."""
        self._agent_inbox("steer", message)

    def inject(self, message: str | UserMessage) -> None:
        """Queue ``message`` for the next turn boundary without waking anything."""
        self._agent_inbox("inject", message)

    def interject(self, text: str) -> None:
        """Backward-compat alias for :meth:`steer`."""
        self.steer(text)

    def _agent_inbox(self, method: str, message: Any) -> None:
        agent = self.agent
        if agent is None:
            log.debug("agent %s() dropped: no live agent", method)
            return
        getattr(agent, method)(message)

    def get_session_name(self) -> str | None:
        if self.session is not None:
            return self.session.name
        return None

    def set_model(self, model: str) -> None:
        self.model = model

    @property
    def model_supports_thinking(self) -> bool:
        """Whether the currently selected model advertises reasoning/thinking
        support. Models without it should not show a multi-level picker; the
        only meaningful level is ``"none"`` (i.e. just don't think).
        """
        info = get_model(self.model, self.model_provider)
        if info is None:
            # Unknown model: assume it might support thinking so the user
            # can still attempt to set a level. Providers that don't
            # accept the param will 400 and the user sees the error.
            return True
        return bool(info.supports_thinking)

    @property
    def effective_thinking_levels(self) -> list[str]:
        """The levels the picker, the ``ctrl+t`` cycle and every other selector
        offer for the current model + provider.

        Delegates to :func:`ctx.ai.thinking.resolve_thinking_levels` so every
        caller sees the same list, derived from the models.dev-verified
        ``thinking_level_map`` and intersected with what the provider can
        express. An unknown model (custom endpoint, not in the catalog) keeps
        the provider's full effort enum so it stays adjustable.
        """
        if self.provider is None:
            return []

        from ctx.ai.thinking import resolve_thinking_levels

        info = get_model(self.model, self.model_provider)
        if info is None:
            return list(self.provider.thinking_levels)
        return resolve_thinking_levels(
            reasoning=info.supports_thinking,
            thinking_level_map=info.thinking_level_map,
            provider_levels=self.provider.thinking_levels,
            style=getattr(self.provider, "reasoning_style", None),
        )

    def _clamp_to_supported(
        self, level: str, *, model: str, model_provider: str | None, provider: BaseProvider
    ) -> str:
        """Clamp a restored/configured level to what this model can express.

        Startup and session restore used to validate only against
        ``provider.thinking_levels`` (the transport's full enum), so a level
        like ``"max"`` survived a switch to a model whose catalog advertises
        no ``max`` tier. The wire layer then dropped the unsupported level and
        the request fell back to the model's own default, leaving the UI
        showing a level that was not in effect. Clamp against the same set the
        picker offers so the displayed level is always the one that is sent.
        """
        from ctx.ai.thinking import resolve_thinking_levels

        info = get_model(model, model_provider)
        if info is None:
            levels = list(provider.thinking_levels)
        else:
            levels = resolve_thinking_levels(
                reasoning=info.supports_thinking,
                thinking_level_map=info.thinking_level_map,
                provider_levels=provider.thinking_levels,
                style=getattr(provider, "reasoning_style", None),
            )
        if not levels or level in levels:
            return level
        return clamp_thinking_level(level, levels)

    def load_session(self, session_path: str | Path) -> Session:
        session = Session.load(session_path)
        model = self.model
        model_provider = self.model_provider
        provider = self.provider
        thinking_level = session.thinking_level

        model_info = session.model
        if model_info:
            model_provider, model, session_base_url = model_info
            restored_model = get_model(model, model_provider)
            restored_base_url = session_base_url or (
                restored_model.base_url if restored_model else None
            )

            if restored_model:
                current_api_type = self._current_provider_api_type()
                if provider is None or restored_model.api != current_api_type:
                    provider_config = self._provider_config(
                        model=model,
                        provider=model_provider,
                        base_url=restored_base_url,
                        thinking_level=thinking_level,
                        session_id=session.id,
                    )
                    provider = create_provider(restored_model.api, provider_config)
            elif provider is None:
                api_type = resolve_provider_api_type(model_provider)
                provider_config = self._provider_config(
                    model=model,
                    provider=model_provider,
                    base_url=restored_base_url or default_base_url_for_api(api_type),
                    thinking_level=thinking_level,
                    session_id=session.id,
                )
                provider = create_provider(api_type, provider_config)
        else:
            restored_base_url = None

        if provider:
            # Same reason as initialize(): a session's saved level can be a
            # tier the restored model cannot express.
            thinking_level = self._clamp_to_supported(
                thinking_level, model=model, model_provider=model_provider, provider=provider
            )

        # Commit only after all provider construction/validation above has succeeded.
        self.session = session
        self.model = model
        self.model_provider = model_provider
        self.thinking_level = thinking_level
        self.provider = provider

        if model_info and self.provider:
            self.provider.config.model = model
            if restored_base_url:
                self.provider.config.base_url = restored_base_url
            self.provider.config.max_tokens = get_max_tokens(model)
            self.provider.config.provider = model_provider
            self.provider.config.session_id = session.id
            self.provider.config.thinking_level_map = getattr(
                model_info, "thinking_level_map", None
            )

        if self.provider:
            self.provider.set_thinking_level(thinking_level)
            self.agent = self._new_agent(self.provider, session)
        elif self.agent is not None:
            self.agent.session = session

        set_last_selected(
            self.model,
            self.model_provider,
            self.thinking_level,
            agent=self.active_agent.definition.name if self.active_agent else None,
        )

        return session

    def navigate_tree(self, entry_id: str) -> TreeNavigationResult:
        if self.session is None:
            raise RuntimeError("Agent not initialized")
        entry = self.session.get_entry(entry_id)
        if entry is None:
            raise ValueError(f"Entry not found: {entry_id}")

        editor_text: str | None = None
        if isinstance(entry, MessageEntry) and isinstance(entry.message, UserMessage):
            self.session.move_to(entry.parent_id)
            content = entry.message.content
            if isinstance(content, str):
                editor_text = content
            else:
                editor_text = "".join(
                    part.text for part in content if isinstance(part, TextContent)
                )
        elif isinstance(entry, CustomMessageEntry):
            self.session.move_to(entry.parent_id)
            editor_text = entry.content
        else:
            self.session.move_to(entry_id)

        if self.agent is not None:
            self.agent.session = self.session
        self._sync_provider_session_id()
        return TreeNavigationResult(editor_text=editor_text)

    def prepare_for_run(self) -> Agent | None:
        if self.provider is None or self.session is None:
            return None
        if self.agent is None:
            self.agent = self._new_agent(self.provider, self.session)

        self.agent.provider = self.provider
        self.agent.session = self.session
        self.agent.tools = self.declared_tools()
        self._apply_model_info(self.agent)
        return self.agent

    def reload_context(self) -> None:
        if self.agent is not None:
            self.agent.reload_context()
            self.context = self.agent.context
        else:
            self.context = Context.load(self.cwd)

    def rebind_resources(
        self,
        *,
        tools: list[BaseTool] | None = None,
        extensions: EventBus | None = None,
        agent_registry: AgentRegistry | None = None,
        active_agent: LoadedAgent | None = None,
    ) -> None:
        """Re-point the runtime at freshly loaded resources, keeping the session.

        This is the runtime half of a hot reload. The conversation, provider,
        model, and permission state are deliberately untouched — a reload
        changes what the agent *is made of*, not what it has already said — so
        the whole runtime is never rebuilt, only rebound.

        Order matters twice over. The tool list has to be settled before
        :meth:`reload_context`, because the prompt builder is called with the
        active tool set and a stale list would be baked into the new system
        prompt. And the header prompt is dropped afterwards, because it is
        preferred over a fresh build and would otherwise keep being sent.
        """
        if tools is not None:
            self.tools = tools
            if self.agent is not None:
                self.agent.tools = self.declared_tools()
            self._wire_codemode()
        if extensions is not None:
            self.extensions = extensions
        if agent_registry is not None:
            self.agent_registry = agent_registry
            self.agent_registry.set_active(
                active_agent.definition.name if active_agent is not None else ""
            )
        elif active_agent is not None:
            self.agent_registry.set_active(active_agent.definition.name)
        # A reload rebuilds the tool set from the built-in pool; MCP tools are
        # in neither, so put them back.
        self._sync_mcp_tools()
        self.reload_context()
        # The header prompt is preferred over a fresh build, so a reload has to
        # drop it or the pre-reload prompt keeps being sent.
        if self.session is not None:
            self.session.set_system_prompt(None)
            self.session.set_header_tools([t.name for t in self.tools])

    def latest_assistant_usage_tokens(self) -> int:
        if self.session is None:
            return 0
        for entry in reversed(self.session.active_entries):
            if isinstance(entry, CompactionEntry):
                return entry.tokens_after or 0
            if isinstance(entry, MessageEntry) and isinstance(entry.message, AssistantMessage):
                usage = entry.message.usage
                if usage is None:
                    continue
                return (
                    usage.input_tokens
                    + usage.output_tokens
                    + usage.cache_read_tokens
                    + usage.cache_write_tokens
                )
        return 0

    def _estimate_all_messages_tokens(self) -> int:
        """Rough char/4 estimate used when the provider reports no usage."""
        if self.session is None:
            return 0
        total_chars = 0
        for msg in self.session.all_messages:
            content = getattr(msg, "content", None)
            if isinstance(content, str):
                total_chars += len(content)
            elif isinstance(content, list):
                for part in content:
                    text = getattr(part, "text", None)
                    if isinstance(text, str):
                        total_chars += len(text)
                    else:
                        thinking = getattr(part, "thinking", None)
                        if isinstance(thinking, str):
                            total_chars += len(thinking)
        return total_chars // 4

    async def compact_now(
        self,
        instructions: str | None = None,
        on_progress: Callable[[SummaryProgress], None] | None = None,
    ) -> CompactionResult:
        if self.provider is None or self.session is None or self.agent is None:
            raise RuntimeError("Agent not initialized")

        tokens_before = self.latest_assistant_usage_tokens()
        if not tokens_before:
            with contextlib.suppress(Exception):
                tokens_before = int(self.session.token_totals().context_tokens)
        if not tokens_before:
            tokens_before = self._estimate_all_messages_tokens()
        cfg = get_harness_config()
        all_messages = self.session.all_messages
        preserved_from, preserved, preserved_tokens = self.session.select_preservation_tail(
            min_tokens=cfg.compaction_keep_recent_tokens,
            max_tokens=cfg.compaction_keep_max_tokens,
            min_text_messages=cfg.compaction_min_text_messages,
        )
        summary_input = prepare_summary_messages(
            all_messages,
            prune_tool_results=cfg.compaction_prune_tool_results,
            tool_results_to_keep=cfg.compaction_tool_results_to_keep,
        )
        summary = await generate_summary(
            summary_input,
            self.provider,
            system_prompt=self.agent.system_prompt,
            on_delta=on_progress,
            focus_instructions=instructions,
            max_tokens=cfg.compaction_summary_max_tokens,
        )

        user_msg = (
            "[Context compacted — conversation history summarized above."
            " Continue working on the task.]"
        )
        # Count what the next request really carries, not just the summary:
        # fixed system prompt, the summary, the preserved tail and framing.
        tokens_after = estimate_messages_tokens(preserved) + rough_token_count(summary)
        tokens_after += rough_token_count(user_msg)
        tokens_after += rough_token_count(self.agent.system_prompt or "")

        self.session.append_compaction(
            summary=summary,
            first_kept_entry_id=self.session.leaf_id or "",
            tokens_before=tokens_before,
            tokens_after=tokens_after,
            preserved_from_id=preserved_from,
            preserved_tokens=preserved_tokens,
        )
        return CompactionResult(
            tokens_before=tokens_before, tokens_after=tokens_after, summary=summary
        )

    async def create_handoff(self, query: str) -> HandoffResult:
        if self.provider is None or self.session is None or self.agent is None:
            raise RuntimeError("Agent not initialized")

        source_session = self.session
        prompt = await generate_handoff_prompt(
            source_session.all_messages,
            self.provider,
            system_prompt=self.agent.system_prompt,
            query=query,
        )

        source_session_id = source_session.id
        new_session = self.create_session()
        new_session.append_custom_message(
            "handoff_backlink",
            f"Handoff from {source_session_id[:8]}",
            display=False,
            details={"target_session_id": source_session_id, "query": query, "prompt": prompt},
        )
        source_session.append_custom_message(
            "handoff_forward_link",
            f"Handoff to {new_session.id[:8]}",
            display=False,
            details={"target_session_id": new_session.id, "query": query, "prompt": prompt},
        )

        new_session.ensure_persisted()
        source_session.ensure_persisted()

        self.session = new_session
        self._sync_provider_session_id()
        if self.agent is not None:
            self.agent.session = new_session
            self._unregister_agent_instance()
            self._register_agent_instance(self.agent, new_session)

        return HandoffResult(prompt=prompt, source_session=source_session, new_session=new_session)
