"""
Run the agent loop and stream events for the UI.

Each turn runs `run_single_turn()`, forwards turn/tool events immediately, persists assistant/tool
messages to the session, and decides whether to continue. After every turn, overflow compaction
may run and emit its own start/end events so the UI can reflect that state in real time.

The loop ends on stop/error/interruption, compaction pause mode, or max turns.
"""

import asyncio
import logging
import os
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any

from ctx.agent.agent_runner import AgentRunSpec
from ctx.agent.background import BACKGROUND_NOTIFICATION_TAG
from ctx.agent.inbox import LANE_NEXT_STEP, LANE_NEXT_TURN, Inbox
from ctx.agent.session import Session
from ctx.agent.skills_refresh import SkillsCatalogState
from ctx.agent.tools import BaseTool
from ctx.ai import BaseProvider
from ctx.core.events import (
    AgentEndEvent,
    AgentStartEvent,
    BackgroundTaskCompletedEvent,
    CompactionEndEvent,
    CompactionProgressEvent,
    CompactionStartEvent,
    ErrorEvent,
    Event,
    InterruptedEvent,
    TurnEndEvent,
    TurnStartEvent,
)
from ctx.core.harness_config import get_harness_config
from ctx.plugins.bus import EventBus
from ctx.plugins.event_contract import (
    AGENT_END,
    AGENT_INBOX_CLAIMED,
    AGENT_INBOX_INSERTED,
    AGENT_PRE_STEP,
    AGENT_SETTLED,
    AGENT_START,
    AGENT_TURN_STOPPING,
    STEP_END,
    STEP_START,
    TURN_END,
    TURN_START,
)
from ctx.protocol.errors import format_error
from ctx.protocol.types import (
    ImageContent,
    Message,
    StopReason,
    TextContent,
    ToolResultMessage,
    Usage,
    UserMessage,
)

# Re-exported so existing callers (runtime, tests) keep working.
__all__ = ["Agent", "AgentConfig"]

log = logging.getLogger("agent.loop")


@dataclass
class AgentConfig:
    context_window: int | None = None
    max_output_tokens: int | None = None


class Agent:
    def __init__(
        self,
        provider: BaseProvider,
        tools: list[BaseTool],
        session: Session,
        cwd: str | None = None,
        context: Any | None = None,
        system_prompt: str | None = None,
        config: AgentConfig | None = None,
        extensions: EventBus | None = None,
        background_manager: Any = None,
        hooks: list[Any] | None = None,
        context_loader: Any = None,
        prompt_builder: Any = None,
        depth: int = 0,
        plugin_ctx: Any | None = None,
    ):
        """Create an agent engine.

        The harness is product-agnostic: ``context`` is an opaque object
        produced by ``context_loader(cwd)`` and rendered by
        ``prompt_builder(cwd, context, tools=tools)``. Products (e.g. the
        coding agent) inject both; without them only a static
        ``system_prompt`` is used.

        ``depth`` is the sub-agent nesting level (0 for a top-level session).
        Only depth 0 delivers the skills catalog refresh: a child shares the
        parent's session, so it would duplicate an announcement the parent
        already made.
        """
        self.provider = provider
        self.tools = tools
        self.session = session
        self.config = config or AgentConfig()
        self._cwd = cwd or os.getcwd()
        self._depth = depth
        self._context_loader = context_loader
        self._prompt_builder = prompt_builder
        if context is None and context_loader is not None:
            context = context_loader(self._cwd)
        self._context = context
        if system_prompt is None and prompt_builder is not None:
            system_prompt = prompt_builder(self._cwd, self._context, tools=tools)
        self._system_prompt = system_prompt or ""
        self._extensions = extensions
        # The composition's plugin context, when this engine was built by a
        # ``ctx.agentLoop`` row. It is how the loop resolves its pluggable
        # stages (turn engine, tool executor, compaction, permissions); a
        # standalone engine (SDK, tests) has none and uses the defaults.
        self._plugin_ctx = plugin_ctx
        self._run_usage = Usage()
        self._background_manager = background_manager
        # In-process hooks (AgentHook). Wired into the engine in P6; unused
        # until then and default-empty so callers are unaffected.
        self._hooks: list[Any] = list(hooks or [])
        # Message inbox with two lanes (see ctx.agent.inbox): ``next_step``
        # is claimed mid-turn by the engine's injection callback, ``next_turn``
        # is claimed at turn boundaries by the loop itself.
        self._inbox = Inbox()
        # Compaction summary progress is owned by the compaction stage
        # (``ctx.agent.compaction_check``), which buffers deltas on its own.
        # Skills catalog slot. The system prompt carries a snapshot, and a
        # change is delivered as one swapped context message. See
        # :meth:`_ensure_skills_refresh_context`.
        self._skills_state = SkillsCatalogState()

    @property
    def context(self) -> Any:
        return self._context

    @property
    def system_prompt(self) -> str:
        return self._system_prompt

    def reload_context(self) -> None:
        if self._context_loader is not None:
            self._context = self._context_loader(self._cwd)
        if self._prompt_builder is not None:
            self._system_prompt = self._prompt_builder(self._cwd, self._context, tools=self.tools)

    def _ensure_skills_refresh_context(self) -> None:
        """Announce a skill catalog that changed since the last cold boundary.

        The catalog in the system prompt is a snapshot, and rebuilding the
        prompt to refresh it would invalidate the cached prefix on every
        boundary. So a change is delivered as its own context message, and a
        stale copy is swapped in place rather than appended again.

        Only a real change speaks: a boundary that re-ranks nothing, re-reads
        the same files, or finds the catalog unreadable stays silent. An
        unreadable catalog preserves the last known one rather than announcing
        that no skills exist, which is the same fail-closed rule the project
        trust store uses.
        """
        if self._depth != 0:
            return
        try:
            from ctx.agent.skills_refresh import (
                build_skills_refresh_message,
                render_removed,
                render_update,
            )

            catalog = self._load_skills_catalog_state()
            if catalog is None:
                return
            summaries, fingerprint = catalog

            if self._skills_state.fingerprint == "" and self._skills_state.summaries == ():
                # First boundary of the run: the system prompt already carries
                # this catalog, so announcing it would duplicate the block.
                self._skills_state.summaries = summaries
                self._skills_state.fingerprint = fingerprint
                return
            if fingerprint == self._skills_state.fingerprint:
                return

            previous = self._skills_state.summaries
            text = render_update(previous, summaries) if summaries else render_removed(previous)
            entry_id = self._adopt_skills_refresh_slot()
            message = build_skills_refresh_message(text)
            if entry_id is not None:
                self.session.replace_message(entry_id, message)
            else:
                entry_id = self.session.append_message(message)
            self._skills_state.summaries = summaries
            self._skills_state.fingerprint = fingerprint
        except Exception:
            log.exception("skills catalog refresh delivery failed")

    def _load_skills_catalog_state(self) -> tuple[tuple, str] | None:
        """Summarize the catalog, or None when it cannot be read."""
        from ctx.agent.context.skills import load_skills
        from ctx.agent.skills_refresh import fingerprint_summaries, summarize_skills

        loaded = load_skills(self._cwd)
        summaries = summarize_skills(loaded.skills)
        return summaries, fingerprint_summaries(summaries)

    def _adopt_skills_refresh_slot(self) -> str | None:
        """Reuse a skills-refresh slot already present in a resumed log."""
        from ctx.agent.skills_refresh import is_skills_refresh_message

        for entry in reversed(self.session.active_entries):
            message = getattr(entry, "message", None)
            if message is None or not is_skills_refresh_message(message):
                continue
            return entry.id
        return None

    @property
    def messages(self) -> list[Message]:
        return self.session.messages

    def _add_usage(self, usage: Usage | None) -> None:
        if usage:
            self._run_usage.input_tokens += usage.input_tokens
            self._run_usage.output_tokens += usage.output_tokens
            self._run_usage.cache_read_tokens += usage.cache_read_tokens
            self._run_usage.cache_write_tokens += usage.cache_write_tokens

    async def run(
        self,
        query: str,
        images: list[ImageContent] | None = None,
        cancel_event: asyncio.Event | None = None,
        steer_event: asyncio.Event | None = None,
    ) -> AsyncIterator[Event]:
        """Run the agent loop, streaming events.

        When an extension bus is installed, two dsh-style hooks wrap each
        turn. ``AGENT_PRE_STEP`` is a waterfall fired after ``TURN_START``
        and before the turn runs; handlers receive
        ``{"turn", "system_prompt", "inject"}`` and may return a decision
        dict: ``"reject": True`` stops the run like a normal stop,
        ``"system_prompt": str`` replaces the prompt for this and later
        turns, and ``"inject"`` appends ``UserMessage`` objects or
        ``{"role": "user", "content": ...}`` dicts to the session before
        the model call. ``AGENT_TURN_STOPPING`` is emitted once after the
        loop ends, before ``AgentEndEvent``. ``STEP_START``/``STEP_END`` are
        serial emits bracketing each turn's model steps, mirroring the turn
        payload (``turn``, plus ``stop_reason``/``tool_call_count`` on end).
        An ``agent_pre_step`` decision may also carry ``"compact": True`` to
        force a compaction before the model call.
        """
        self._run_usage = Usage()

        if images:
            # Images precede text (better grounding); text is optional for
            # image-only submissions.
            parts: list[TextContent | ImageContent] = []
            if query:
                parts.append(TextContent(text=query))
            parts.extend(images)
            user_message = UserMessage(content=parts)
        else:
            user_message = UserMessage(content=query)

        self._ensure_skills_refresh_context()
        self.session.append_message(user_message)

        # Resume from a checkpoint left by a previous cancelled (/stop) run in
        # this session. We surface the partial text/tool results as a
        # continuation prompt so the model picks up where it left off instead
        # of discarding in-flight work. Backward-compatible: only fires when a
        # stale active checkpoint exists.
        restored = self._restore_checkpoint()
        if restored is not None:
            self.session.append_message(restored)

        if self._extensions is not None:
            await self._extensions.emit(AGENT_START, cancel_event=cancel_event)

        yield AgentStartEvent()

        # Deliver anything that settled while the session was idle *before* the
        # first model call of this run. Draining only between turns meant a
        # sub-agent that finished after the parent went idle was appended to
        # the session but not shown to the model until the turn after next —
        # the "it ran, it finished, and I never got the answer" case.
        for evt in self._drain_background_notifications():
            yield evt

        # Deliver anything queued while the agent was idle before turn 1.
        await self._drain_next_turn_inbox()

        turn = 0
        stop_reason = StopReason.STOP
        was_interrupted = False

        system_prompt = self._system_prompt
        max_turns = self._effective_max_turns()

        try:
            while turn < max_turns:
                if cancel_event and cancel_event.is_set():
                    was_interrupted = True
                    stop_reason = StopReason.INTERRUPTED
                    yield InterruptedEvent(message="Interrupted by user")
                    break

                if steer_event and steer_event.is_set():
                    stop_reason = StopReason.STEER
                    break

                turn += 1
                yield TurnStartEvent(turn=turn)

                if self._extensions is not None:
                    await self._extensions.emit(TURN_START, cancel_event=cancel_event, turn=turn)
                    await self._extensions.emit(STEP_START, cancel_event=cancel_event, turn=turn)

                    decision = await self._extensions.waterfall(
                        AGENT_PRE_STEP,
                        {"turn": turn, "system_prompt": system_prompt, "inject": []},
                        turn=turn,
                    )
                    if not isinstance(decision, dict):
                        decision = {}
                    new_prompt = decision.get("system_prompt")
                    if isinstance(new_prompt, str):
                        system_prompt = new_prompt
                    for entry in decision.get("inject") or []:
                        self._inject_pre_step_message(entry)
                    if decision.get("compact"):
                        # Forced compaction before the model call: same event
                        # stream as the overflow path, minus the usage gate.
                        async for compaction_event in self._check_compaction(
                            stop_reason, system_prompt, cancel_event, force=True
                        ):
                            yield compaction_event
                    if decision.get("reject"):
                        stop_reason = StopReason.STOP
                        await self._extensions.emit(
                            TURN_END, cancel_event=cancel_event, turn=turn, tool_results=[]
                        )
                        break

                messages = self.session.messages
                tool_results: list[ToolResultMessage] = []
                turn_end_event: TurnEndEvent | None = None
                async for event in self._turn_engine().run(
                    AgentRunSpec(
                        provider=self.provider,
                        messages=messages,
                        tools=self.tools,
                        system_prompt=system_prompt,
                        turn=turn,
                        cancel_event=cancel_event,
                        extensions=self._extensions,
                        injection_callback=self._drain_injection_messages,
                        checkpoint_callback=self._persist_checkpoint,
                        hooks=self._hooks,
                    )
                ):
                    yield event

                    if isinstance(event, TurnEndEvent):
                        turn_end_event = event
                        if event.assistant_message:
                            self._add_usage(event.assistant_message.usage)
                            self.session.append_message(event.assistant_message)
                        tool_results = event.tool_results
                        stop_reason = event.stop_reason
                        for result in tool_results:
                            self.session.append_message(result)
                        # Turn completed normally — any stale checkpoint from a
                        # previous cancelled run is no longer relevant.
                        self.session.clear_runtime_checkpoint()
                    elif isinstance(event, InterruptedEvent):
                        was_interrupted = True

                if self._extensions is not None:
                    await self._extensions.emit(
                        TURN_END, cancel_event=cancel_event, turn=turn, tool_results=tool_results
                    )
                    await self._extensions.emit(
                        STEP_END,
                        cancel_event=cancel_event,
                        turn=turn,
                        stop_reason=(
                            getattr(turn_end_event, "stop_reason", stop_reason)
                            if turn_end_event is not None
                            else stop_reason
                        ),
                        tool_call_count=(
                            getattr(turn_end_event, "tool_call_count", 0)
                            if turn_end_event is not None
                            else 0
                        ),
                    )

                # Drain background-task completions and inject a synthetic
                # message into the next turn so the model sees the
                # notification. Done between turns (not mid-turn) so we
                # never interrupt an in-flight stream. ``drain_completed``
                # flips each record's ``notified`` flag, so each task is
                # delivered at most once.
                for evt in self._drain_background_notifications():
                    yield evt

                await self._drain_next_turn_inbox()

                if was_interrupted or stop_reason == StopReason.INTERRUPTED:
                    stop_reason = StopReason.INTERRUPTED
                    break

                if steer_event and steer_event.is_set():
                    stop_reason = StopReason.STEER
                    break

                # A turn that asks for compaction (e.g. the provider's context
                # was exhausted mid-turn) gets a forced compaction and another
                # turn, regardless of the harness overflow mode.
                if turn_end_event is not None and getattr(
                    turn_end_event, "compact_requested", False
                ):
                    compact_aborted = False
                    async for compaction_event in self._check_compaction(
                        stop_reason, system_prompt, cancel_event, force=True
                    ):
                        yield compaction_event
                        if isinstance(compaction_event, CompactionEndEvent):
                            compact_aborted = compaction_event.aborted
                    if not compact_aborted:
                        continue

                # Check for context overflow after each turn.
                # We iterate events instead of awaiting a single compaction result so
                # CompactionStartEvent can be forwarded immediately and the UI can
                # render a "compacting" state while summary generation is running.
                did_compact = False
                async for compaction_event in self._check_compaction(
                    stop_reason, system_prompt, cancel_event
                ):
                    yield compaction_event
                    if isinstance(compaction_event, CompactionEndEvent):
                        did_compact = True

                if did_compact:
                    if get_harness_config().compaction_on_overflow == "pause":
                        break
                    # Continue mode: synthetic user message was injected, continue loop
                    continue

                if stop_reason != StopReason.TOOL_USE:
                    break

            if turn >= max_turns and not was_interrupted:
                stop_reason = (
                    StopReason.LENGTH if stop_reason == StopReason.TOOL_USE else stop_reason
                )

        except Exception as e:  # intentionally broad — top-level boundary; crash = broken TUI  # noqa: BLE001
            yield ErrorEvent(error=format_error(e))
            stop_reason = StopReason.ERROR

        if self._extensions is not None:
            await self._extensions.emit(
                AGENT_TURN_STOPPING, turn=turn, stop_reason=stop_reason, total_turns=turn
            )

        yield AgentEndEvent(stop_reason=stop_reason, total_turns=turn, total_usage=self._run_usage)

        # Final drain in case a background task completed during the very
        # last turn. We yield both the structured event and the synthetic
        # message; the renderer is responsible for surface rendering.
        for evt in self._drain_background_notifications():
            yield evt

        if self._extensions is not None:
            await self._extensions.emit(
                AGENT_END,
                cancel_event=cancel_event,
                stop_reason=stop_reason,
                total_turns=turn,
                total_usage=self._run_usage,
            )

            await self._extensions.emit(AGENT_SETTLED, cancel_event=cancel_event)

    def _inject_pre_step_message(self, entry: Any) -> None:
        """Append one ``agent_pre_step`` inject entry to the session."""
        if isinstance(entry, UserMessage):
            self.session.append_message(entry)
            return
        if isinstance(entry, dict) and entry.get("role") == "user" and "content" in entry:
            self.session.append_message(UserMessage(content=entry["content"]))
            return
        log.warning("agent_pre_step inject entry skipped (malformed): %r", entry)

    def _effective_max_turns(self) -> int:
        return get_harness_config().max_turns

    def _drain_background_notifications(self) -> list[Event]:
        """Pull finished background tasks from the manager.

        Returns a list containing, for each newly-finished task:
        - one :class:`BackgroundTaskCompletedEvent` for the UI, and
        - one synthetic :class:`UserMessage` already appended to the
          session so the model sees it on the next turn.

        The synthetic message is wrapped in a marker tag
        (``ctx:background-task-completion``) and the system prompt
        instructs the model to treat it as a system event, not a user
        instruction (anthropics/claude-code#35610).

        ``drain_completed`` flips ``notified=True`` on each record
        before returning, so this list contains each task exactly
        once even if the parent does nothing in response
        (anthropics/claude-code#20679).
        """
        out: list[Event] = []

        if self._background_manager is None:
            return out

        try:
            drained = self._background_manager.drain_completed()
        except Exception:
            log.exception("BackgroundTaskManager.drain_completed failed")
            return out

        for record in drained:
            summary = self._format_bg_summary(record)
            out.append(
                BackgroundTaskCompletedEvent(
                    task_id=record.task_id,
                    description=record.description,
                    subagent_type=record.subagent_type,
                    status=record.status,
                    summary=summary,
                    turns=record.turns,
                    total_tokens=record.total_tokens,
                    notification_tag=BACKGROUND_NOTIFICATION_TAG,
                )
            )
            synthetic = UserMessage(
                content=(
                    f"<{BACKGROUND_NOTIFICATION_TAG}> "
                    f"Background task '{record.description}' "
                    f"({record.subagent_type}) finished with status "
                    f"{record.status} in {record.turns} turn(s).\n\n"
                    f"task_id={record.task_id}\n\n"
                    f"Final answer:\n{record.result_text or '(no result)'}"
                    f"</{BACKGROUND_NOTIFICATION_TAG}>"
                )
            )
            self.session.append_message(synthetic)
        return out

    def followup(self, message: str | UserMessage) -> None:
        """Queue a message delivered at the next turn boundary."""
        self._inbox_insert(LANE_NEXT_TURN, message)

    def steer(self, message: str | UserMessage) -> None:
        """Queue a message delivered mid-turn, before the next model call."""
        self._inbox_insert(LANE_NEXT_STEP, message)

    def inject(self, message: str | UserMessage) -> None:
        """Queue a next-turn message without waking anything.

        dsh's ``inject`` wakes a parked driver; ctx has no persistent agent
        process, so wake is moot — the message is delivered at the next turn
        boundary of the current or next run.
        """
        self._inbox_insert(LANE_NEXT_TURN, message)

    def interject(self, text: str) -> None:
        """Backward-compat alias for :meth:`steer`."""
        self.steer(text)

    def _inbox_insert(self, lane: str, message: Any) -> None:
        if isinstance(message, UserMessage):
            msg = message
        elif isinstance(message, str):
            if not message:
                log.debug("inbox insert skipped (empty message)")
                return
            msg = UserMessage(content=message)
        elif isinstance(message, dict) and message.get("role") == "user" and "content" in message:
            msg = UserMessage(content=message["content"])
        else:
            log.warning("inbox insert skipped (malformed message): %r", message)
            return
        self._inbox.insert(lane, msg)
        if self._extensions is not None:
            # Inserts come from sync callers, so the observational emit uses
            # the sync dispatch; async handlers are logged and dropped.
            self._extensions.emit_sync(AGENT_INBOX_INSERTED, lane=lane, message=msg)

    async def _drain_injection_messages(self) -> list[UserMessage]:
        """Claim next-step inbox messages for mid-turn delivery.

        Called by the engine between tool execution and the next model call.
        Keeping the claim inside the turn (rather than at turn boundaries)
        avoids double-delivering notifications.
        """
        claimed = self._inbox.claim(LANE_NEXT_STEP)
        for msg in claimed:
            if self._extensions is not None:
                await self._extensions.emit(AGENT_INBOX_CLAIMED, lane=LANE_NEXT_STEP, message=msg)
        return claimed

    async def _drain_next_turn_inbox(self) -> None:
        """Claim next-turn inbox messages into the session at a turn boundary."""
        for msg in self._inbox.claim(LANE_NEXT_TURN):
            self.session.append_message(msg)
            if self._extensions is not None:
                await self._extensions.emit(AGENT_INBOX_CLAIMED, lane=LANE_NEXT_TURN, message=msg)

    def _persist_checkpoint(self, snapshot: dict) -> None:
        """Persist a partial-turn checkpoint to the session for cancel/resume."""
        try:
            self.session.append_runtime_checkpoint(
                partial_content=snapshot.get("partial_content", []),
                tool_results=snapshot.get("tool_results", []),
                text_so_far=snapshot.get("text_so_far", ""),
            )
        except Exception:
            log.exception("failed to persist runtime checkpoint")

    def _restore_checkpoint(self) -> UserMessage | None:
        """Build a continuation prompt from a stale active checkpoint, if any."""
        checkpoint = self.session.load_runtime_checkpoint()
        if checkpoint is None:
            return None
        try:
            text = checkpoint.text_so_far or "(no text captured)"
            n_tools = len(checkpoint.tool_results)
            prompt = (
                "[System: a previous run was interrupted. Resume from the "
                f"partial state below rather than restarting.]\n\n"
                f"Partial assistant text so far:\n{text}\n"
            )
            if n_tools:
                prompt += f"\nTool results already produced this turn: {n_tools}."
            return UserMessage(content=prompt)
        except Exception:
            log.exception("failed to restore runtime checkpoint")
            return None
        finally:
            # The checkpoint is consumed by this resume; deactivate it so it
            # isn't restored again on a later turn.
            self.session.clear_runtime_checkpoint()

    @staticmethod
    def _format_bg_summary(record: Any) -> str:
        head = record.result_text or ""
        head = head.strip().splitlines()
        if head:
            first = head[0].strip()
            if len(first) > 160:
                first = first[:157] + "..."
            return first
        if record.error:
            return f"error: {record.error}"
        return "(no result)"

    # -- Pluggable stages -------------------------------------------------------

    def _plugin_service(self, key: str) -> Any | None:
        """The composition's service for ``key``, or None for a standalone engine."""
        ctx = self._plugin_ctx
        if ctx is None:
            return None
        try:
            return ctx.get(key)
        except Exception:  # noqa: BLE001
            return None

    def _turn_engine(self) -> Any:
        """The ``ctx.turnEngine`` service, or the default turn driver.

        The default driver resolves the sub-seams (``ctx.toolExecutor``,
        ``ctx.permissions``) from the same composition, so a profile that swaps
        only a sub-seam still gets the stock turn loop.
        """
        engine = self._plugin_service("turnEngine")
        if engine is not None:
            return engine
        from ctx.plugins.builtins.services.turn_engine import TurnEngineService

        return TurnEngineService(self._plugin_ctx)

    async def _check_compaction(
        self,
        stop_reason: StopReason,
        system_prompt: str,
        cancel_event: asyncio.Event | None,
        force: bool = False,
    ) -> AsyncIterator[CompactionStartEvent | CompactionProgressEvent | CompactionEndEvent]:
        if stop_reason == StopReason.ERROR:
            return

        # The composition's compaction service wins when it provides the
        # overflow check; otherwise the stock implementation runs.
        svc = self._plugin_service("compaction")
        check = getattr(svc, "check_overflow", None) if svc is not None else None
        if check is not None:
            async for event in check(
                session=self.session,
                provider=self.provider,
                system_prompt=system_prompt,
                context_window=self.config.context_window,
                cancel_event=cancel_event,
                extensions=self._extensions,
                force=force,
            ):
                yield event
            return

        from ctx.agent.compaction_check import check_overflow

        async for event in check_overflow(
            session=self.session,
            provider=self.provider,
            system_prompt=system_prompt,
            context_window=self.config.context_window,
            cancel_event=cancel_event,
            extensions=self._extensions,
            force=force,
        ):
            yield event
