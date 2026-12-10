"""
Single turn execution - one LLM request/response cycle with streaming.

Streams chunks from the LLM and yields typed events as they arrive:
- ThinkingStartEvent/DeltaEvent/EndEvent - model's reasoning
- TextStartEvent/DeltaEvent/EndEvent - response text
- ToolStartEvent/ArgsDeltaEvent/EndEvent - tool calls being built
- ToolApprovalEvent - when a tool requires user approval
- ToolResultEvent - after each tool execution
- TurnEndEvent - final event with complete AssistantMessage

Tool execution strategy:
- All tool calls are collected during streaming
- After streaming completes, all ToolEndEvents are yielded first (UI shows pending state)
- Each tool is permission-checked; safe read-only tools auto-approve while
  mutating tools yield ToolApprovalEvent and await user approval before executing
- Then ToolResultEvent is yielded with the result (or denial reason)

Cancellation handling:
- Races each stream chunk against cancel_event using asyncio.wait(FIRST_COMPLETED)
- ESC takes effect immediately, not just when the next chunk arrives
- Finalizes any partial content (thinking/text/tool call in progress)
- Skips remaining tool executions with "Interrupted by user" placeholder
"""

import asyncio
import contextlib
import json
import logging
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from enum import Enum, StrEnum, auto
from typing import Any

from pydantic import ValidationError

from ctx.agent.async_utils import OperationCancelledError, await_or_cancel
from ctx.agent.context_governance import prepare_for_model
from ctx.agent.hooks.agent_hook import AgentHook, AgentHookContext, AgentRunHookContext
from ctx.agent.tools import BaseTool, get_tool_definitions, lookup_default_tool
from ctx.ai import BaseProvider
from ctx.ai.base import LLMStream
from ctx.ai.streaming_json import ToolCallArgumentsStream
from ctx.core.config import config
from ctx.core.events import (
    AskUserEvent,
    ErrorEvent,
    InterruptedEvent,
    RetryEvent,
    StreamEvent,
    TextDeltaEvent,
    TextEndEvent,
    TextStartEvent,
    ThinkingDeltaEvent,
    ThinkingEndEvent,
    ThinkingStartEvent,
    ToolApprovalEvent,
    ToolArgsDeltaEvent,
    ToolArgsTokenUpdateEvent,
    ToolEndEvent,
    ToolOutputDeltaEvent,
    ToolResultEvent,
    ToolStartEvent,
    TurnEndEvent,
    WarningEvent,
)
from ctx.core.harness_config import get_harness_config
from ctx.core.permissions import (
    ApprovalResponse,
    AskUserOption,
    AskUserQuestion,
    AskUserResponse,
    PermissionDecision,
    check_permission,
)
from ctx.plugins.bus import EventBus
from ctx.plugins.event_contract import (
    AGENT_REQUEST,
    AGENT_REQUEST_ERROR,
    MESSAGE_END,
    MESSAGE_START,
    PERMISSION_DENIED,
    PERMISSION_REQUEST,
    TOOL_CALL,
    TOOL_EXECUTION_END,
    TOOL_EXECUTION_START,
    TOOL_RESULT,
    TOOLS_POST_EXECUTE,
    TOOLS_PRE_EXECUTE,
    TOOLS_RESULT,
)
from ctx.protocol.errors import format_error
from ctx.protocol.types import (
    AssistantMessage,
    FileChanges,
    ImageContent,
    Message,
    StopReason,
    StreamDone,
    StreamError,
    TextContent,
    TextPart,
    ThinkingContent,
    ThinkPart,
    ToolCall,
    ToolCallDelta,
    ToolCallEnd,
    ToolCallStart,
    ToolResultMessage,
    UserMessage,
)

_STREAM_EXHAUSTED = object()
_TOOL_ARGS_TOKEN_DISPLAY_THRESHOLD = 20

log = logging.getLogger("agent.turn")
_TOOL_ARGS_TOKEN_CHUNK_UPDATE_INTERVAL = 4


def _count_tokens(text: str) -> int:
    return len(text) // 4


def _hook_rewritten_output(hook_result: dict | None) -> str | None:
    """Extract a PostToolUse output rewrite from a hook dispatch result.

    The bridge returns ``{"results": [HookResult, ...], **merged}``. For a
    command hook, the rewritten text lives in ``results[].output`` (top-level
    ``output`` is only populated by dict-returning handlers), so check both.
    """
    if not hook_result:
        return None
    output = hook_result.get("output")
    if output is not None:
        return output
    for r in hook_result.get("results", []):
        result_output = getattr(r, "output", None)
        if result_output is not None:
            return result_output
    return None


class StreamState(StrEnum):
    THINK = "think"
    TEXT = "text"
    TOOL_CALL = "tool_call"


@dataclass
class PendingToolCall:
    tool_call: ToolCall
    tool: BaseTool | None
    display: str
    approval_preview: str = ""
    preflight_error: str | None = None


async def _safe_anext(aiter):
    """
    Get next item, returning _STREAM_EXHAUSTED on StopAsyncIteration.

    StopAsyncIteration cannot propagate out of an asyncio task,
    so we catch it and return a sentinel instead.
    """
    try:
        return await aiter.__anext__()
    except StopAsyncIteration:
        return _STREAM_EXHAUSTED


async def _cancel_and_reap(task: asyncio.Task) -> None:
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task


async def _close_stream(stream: LLMStream) -> None:
    with contextlib.suppress(BaseException):
        await stream.aclose()


def tool_call_idle_timeout_seconds() -> float | None:
    timeout = get_harness_config().tool_call_idle_timeout_seconds
    return None if timeout <= 0 else timeout


def request_idle_timeout_seconds() -> float | None:
    """How long any stream phase may sit silent before it is treated as cut.

    The HTTP client runs without a socket read timeout, so a connection that
    goes quiet mid-answer (a proxy resetting the body, a gateway closing at a
    byte budget) would otherwise wait forever with the partial reply on screen
    and the spinner still turning. The request clock is the ceiling for text
    and thinking; tool calls are watched on the shorter clock above.
    """
    timeout = get_harness_config().request_timeout_seconds
    return None if timeout <= 0 else timeout


def _create_skipped_tool_result(
    tool_call: ToolCall, reason: str = "Interrupted by user"
) -> ToolResultMessage:
    return ToolResultMessage(
        tool_call_id=tool_call.id,
        tool_name=tool_call.name,
        content=[TextContent(text=reason)],
        is_error=True,
    )


def _finalize_tool_call_data(tool_call_data: dict, tools: list[BaseTool]) -> PendingToolCall:
    arguments_raw = tool_call_data["arguments"]
    initial_arguments = tool_call_data.get("initial_arguments")
    initial_arguments_dict = initial_arguments if isinstance(initial_arguments, dict) else {}
    stalled = tool_call_data.get("stalled", False)
    preflight_error: str | None = None

    stripped_args = arguments_raw.strip()
    if tool_call_data.get("ended"):
        # The provider already ran its full parse (with repair) over the
        # complete arguments text; its result — or its parse error — wins
        # over re-parsing the raw delta accumulator here.
        if tool_call_data.get("arguments_error"):
            arguments = {}
            preflight_error = tool_call_data["arguments_error"]
        else:
            arguments = tool_call_data.get("final_arguments") or {}
    elif stripped_args:
        try:
            arguments = json.loads(arguments_raw)
        except json.JSONDecodeError:
            if stalled:
                # The stream timed out mid-arguments, so whatever we collected is
                # truncated and initial_arguments is a stale snapshot from the
                # start of the call. Refuse to execute rather than guess.
                arguments = {}
                preflight_error = (
                    "Tool call arguments were cut off when the stream stalled; "
                    "skipping execution instead of running with truncated arguments."
                )
            elif initial_arguments_dict:
                arguments = initial_arguments_dict
            else:
                arguments = {}
                preflight_error = (
                    "Tool call arguments were incomplete or invalid JSON; "
                    "skipping execution instead of running with empty arguments."
                )
    else:
        arguments = initial_arguments_dict

    tool_call = ToolCall(id=tool_call_data["id"], name=tool_call_data["name"], arguments=arguments)

    # Look up the tool from the agent's tool list first, then fall back
    # to the global built-in registry. The runner passes agent-specific
    # tools (e.g. ``@tool``-decorated functions) via ``self._tools``; the
    # global registry only knows about the built-in tools. Without the
    # primary lookup, every @tool call would surface as "Unknown tool".
    _by_name = {t.name: t for t in tools}
    tool = _by_name.get(tool_call.name) or lookup_default_tool(tool_call.name)
    display = ""
    approval_preview = ""
    if tool and preflight_error is None:
        try:
            params = tool.params(**arguments)
            display = tool.format_call(params)
            approval_preview = tool.format_preview(params) or ""
        except (TypeError, KeyError, ValueError, ValidationError) as exc:
            if stalled:
                preflight_error = (
                    "Tool call arguments failed validation after the stream stalled "
                    f"mid-call, so they are likely incomplete; skipping execution: {exc}"
                )
            else:
                preflight_error = (
                    "Tool call arguments failed validation before execution; "
                    f"skipping execution: {exc}"
                )

    return PendingToolCall(
        tool_call=tool_call,
        tool=tool,
        display=display,
        approval_preview=approval_preview,
        preflight_error=preflight_error,
    )


async def _execute_tool(
    tool_call: ToolCall,
    tool: BaseTool | None,
    cancel_event: asyncio.Event | None = None,
    on_output: Callable[[str], None] | None = None,
) -> tuple[ToolResultMessage, list[FileChanges] | None]:
    if not tool:
        return ToolResultMessage(
            tool_call_id=tool_call.id,
            tool_name=tool_call.name,
            content=[TextContent(text=f"Unknown tool: {tool_call.name}")],
            is_error=True,
        ), None

    try:
        params = tool.params(**tool_call.arguments)
        execute_fn: Any = tool.execute
        call_kwargs: dict[str, Any] = {}
        if cancel_event is not None:
            call_kwargs["cancel_event"] = cancel_event
        if tool_call.id:
            call_kwargs["tool_call_id"] = tool_call.id
        if on_output is not None:
            call_kwargs["on_output"] = on_output

        import inspect

        sig = inspect.signature(execute_fn)
        filtered_kwargs = {k: v for k, v in call_kwargs.items() if k in sig.parameters}

        try:
            result = await execute_fn(params, **filtered_kwargs)
        except TypeError:
            try:
                result = await execute_fn(
                    params, cancel_event=cancel_event, tool_call_id=tool_call.id
                )
            except TypeError:
                result = await execute_fn(params, cancel_event=cancel_event)

        content: list[TextContent | ImageContent] = []
        if result.result:
            content.append(TextContent(text=result.result))
        if result.images:
            content.extend(result.images)
        if not content:
            content.append(TextContent(text="(no output)"))

        return ToolResultMessage(
            tool_call_id=tool_call.id,
            tool_name=tool_call.name,
            content=content,
            ui_summary=result.ui_summary,
            ui_details=result.ui_details,
            ui_details_full=result.ui_details_full,
            ui_data=result.ui_data,
            is_error=not result.success,
            file_changes=result.file_changes,
        ), result.file_changes
    except Exception as e:  # noqa: BLE001
        return ToolResultMessage(
            tool_call_id=tool_call.id,
            tool_name=tool_call.name,
            content=[TextContent(text=f"Error executing tool: {e}")],
            is_error=True,
        ), None


async def _await_approval(
    future: asyncio.Future[ApprovalResponse], cancel_event: asyncio.Event | None
) -> ApprovalResponse | None:
    try:
        return await await_or_cancel(future, cancel_event)
    except OperationCancelledError:
        return None


async def _await_ask_user(
    future: asyncio.Future[AskUserResponse], cancel_event: asyncio.Event | None
) -> AskUserResponse | None:
    try:
        return await await_or_cancel(future, cancel_event)
    except OperationCancelledError:
        return None


def _build_ask_user_result(tool_call: ToolCall, response: AskUserResponse) -> ToolResultMessage:
    return ToolResultMessage(
        tool_call_id=tool_call.id,
        tool_name=tool_call.name,
        content=[TextContent(text=response.format_for_llm())],
        ui_summary=response.ui_summary(),
    )


async def _sleep_or_cancel(delay: float, cancel_event: asyncio.Event | None) -> bool:
    try:
        await await_or_cancel(asyncio.create_task(asyncio.sleep(delay)), cancel_event)
        return False
    except OperationCancelledError:
        return True


class _ChunkOutcome(Enum):
    CHUNK = auto()
    EXHAUSTED = auto()
    CANCELLED = auto()
    STALLED = auto()


# Engine-grade recovery around a single provider request. Kept small and
# config-free for now.
_MAX_EMPTY_RETRIES = 2
_MAX_LENGTH_RECOVERIES = 3
#: How many times a cut connection is resumed. Two is enough for a flaky link
#: to settle and few enough that a dead one fails fast instead of looping.
_MAX_TRUNCATION_RECOVERIES = 2
# Cap mid-turn injection cycles so a misbehaving callback can't loop forever.
_MAX_INJECTION_CYCLES = 8
_RECOVERY_HINT_EMPTY = (
    "[system: your previous response was empty. Provide a concrete reply or "
    "a tool call — do not return nothing.]"
)
_RECOVERY_HINT_LENGTH = (
    "[system: your previous response was truncated by the output token limit. "
    "Continue from where you left off; do not repeat what you already produced.]"
)
_RECOVERY_HINT_TRUNCATED = (
    "[system: the connection dropped while your previous response was still "
    "streaming, so it was cut off mid-sentence. Continue from exactly where it "
    "stopped; do not repeat what you already said.]"
)


class _TurnRunner:
    """
    State for one streaming turn, split into phases:

    1. _open_stream() - request the stream, retrying transient failures
    2. _consume_stream() - drain chunks, buffering content and tool calls
    3. _run_pending_tools() - permission-check and execute collected tool calls

    run() orchestrates the phases and emits the final TurnEndEvent.
    """

    def __init__(
        self,
        provider: BaseProvider,
        messages: list[Message],
        tools: list[BaseTool],
        system_prompt: str | None,
        turn: int,
        cancel_event: asyncio.Event | None,
        retry_delays: list[int] | None,
        extensions: EventBus | None = None,
        injection_callback: Callable[[], Any] | None = None,
        checkpoint_callback: Callable[[dict[str, Any]], Any] | None = None,
        hooks: "AgentHook | None" = None,
        tool_executor: Any | None = None,
        permission_gate: Any | None = None,
    ):
        self._provider = provider
        self._messages = messages
        self._tools = tools
        self._system_prompt = system_prompt
        self._turn = turn
        self._cancel_event = cancel_event
        self._retry_delays = retry_delays if retry_delays is not None else [2, 4, 8]
        self._extensions = extensions
        self._injection_callback = injection_callback
        self._checkpoint_callback = checkpoint_callback
        self._hooks = hooks
        # Pluggable stages from the composition: ``ctx.toolExecutor`` replaces
        # one tool call's execution, ``ctx.permissions`` replaces the approval
        # decision. Both are None for a standalone turn (SDK, tests), which
        # keeps the stock behaviour.
        self._tool_executor = tool_executor
        self._permission_gate = permission_gate

        self._stream: LLMStream | None = None

        self._content: list[TextContent | ThinkingContent | ToolCall] = []
        self._tool_results: list[ToolResultMessage] = []
        self._tool_call_count = 0

        self._think_buffer: list[str] = []
        self._think_signature: str | None = None
        self._text_buffer: list[str] = []

        # Collect tool calls during streaming, execute after stream completes
        self._pending_tool_calls: list[dict] = []
        self._active_tool_calls: dict[int, dict] = {}

        # Token counting for tool argument streaming
        self._tool_arg_counters: dict[int, tuple[int, int]] = {}

        self._current_state: StreamState | None = None
        self._stop_reason: StopReason = StopReason.STOP
        #: The transport reported a cut body (see StreamTruncatedError): the turn
        #: is not over, the answer is just unfinished.
        self._truncated = False
        self._truncation_error = ""
        self._interrupted = False
        self._hook_tasks: list[asyncio.Task] = []

    async def run(self) -> AsyncIterator[StreamEvent]:
        run_ctx = AgentRunHookContext(session_key=getattr(self._provider, "session_id", None))
        await self._fire("before_run", run_ctx)
        try:
            if self._is_cancelled():
                for event in self._interrupted_turn_end():
                    yield event
                return

            async for event in self._run_with_recovery():
                yield event

            if self._stream is None:
                return

            if self._interrupted:
                yield InterruptedEvent(message="Interrupted by user")

            # Emit message_start for the assistant message about to be finalized.
            assistant_message = AssistantMessage(
                content=self._content, usage=self._stream.usage, stop_reason=self._stop_reason
            )
            # finalize_content is the one flow-affecting hook: it may rewrite
            # the final assistant text.
            assistant_message = self._apply_finalize(assistant_message)

            if self._extensions is not None:
                await self._extensions.emit(
                    MESSAGE_START, cancel_event=self._cancel_event, message=assistant_message
                )
                await self._extensions.emit(
                    MESSAGE_END, cancel_event=self._cancel_event, message=assistant_message
                )

            yield TurnEndEvent(
                turn=self._turn,
                assistant_message=assistant_message,
                tool_results=self._tool_results,
                stop_reason=self._stop_reason,
                tool_call_count=self._tool_call_count,
            )
        except Exception as exc:  # surface to hooks, then propagate
            run_ctx.exception = exc
            run_ctx.error = str(exc)
            await self._fire("on_error", run_ctx)
            raise
        else:
            run_ctx.stop_reason = self._stop_reason
            run_ctx.usage = self._stream.usage if self._stream else None
            await self._fire("after_run", run_ctx)
        finally:
            await self._fire("on_finally", run_ctx)

    async def _fire(self, method: str, *args: Any) -> None:
        """Fire a hook method on the composite hook, if any (isolated)."""
        if self._hooks is None:
            return
        try:
            await getattr(self._hooks, method)(*args)
        except Exception:
            log.exception("hook %s failed", method)

    def _apply_finalize(self, message: AssistantMessage) -> AssistantMessage:
        """Apply the finalize_content hook to the assistant's text, if any."""
        if self._hooks is None:
            return message
        text = "".join(c.text for c in message.content if isinstance(c, TextContent))
        if not text:
            return message
        try:
            rewritten = self._hooks.finalize_content(
                AgentHookContext(turn=self._turn, iteration=0), text
            )
        except Exception:
            log.exception("finalize_content failed")
            return message
        if not rewritten or rewritten == text:
            return message
        new_content: list[TextContent | ThinkingContent | ToolCall] = []
        for c in message.content:
            if isinstance(c, TextContent):
                new_content.append(TextContent(text=rewritten))
            else:
                new_content.append(c)
        return AssistantMessage(
            content=new_content, usage=message.usage, stop_reason=message.stop_reason
        )

    def _queue_hook(self, method: str, *args: Any) -> None:
        """Schedule a stream/reasoning hook fire without blocking the chunk loop."""
        if self._hooks is None:
            return
        self._hook_tasks.append(asyncio.create_task(self._fire(method, *args)))

    async def _run_with_recovery(self) -> AsyncIterator[StreamEvent]:
        """Run one request, then retry/continue on empty/length finishes.

        Wraps the open→consume→tools phases. On a degenerate finish
        (``STOP`` with no content and no tool calls, or ``LENGTH`` truncation)
        we append a recovery hint and re-request, up to a capped number of
        times. Arrearage/quota errors surface earlier as ``ErrorEvent`` from
        ``_open_stream`` and are not retried here (ponytail: arrearage
        detection needs the provider's raw error response, not exposed on
        ``LLMStream``; add it in the provider error path if needed).
        """
        empty_retries = 0
        length_recoveries = 0
        truncation_recoveries = 0
        injection_cycles = 0

        while True:
            # Per-iteration governance: drop orphan tool results / budget
            # oversized outputs before the model sees the conversation.
            self._messages = prepare_for_model(self._messages)

            iter_ctx = AgentHookContext(turn=self._turn, iteration=len(self._content))
            await self._fire("before_iteration", iter_ctx)

            # Where this attempt's output starts, so a cut attempt hands back
            # only what it produced itself and never re-sends an earlier
            # iteration's text or tool calls (whose results are not in messages).
            attempt_start = len(self._content)

            async for event in self._open_stream():
                yield event
            if self._stream is None:
                return

            async for event in self._consume_stream():
                yield event

            # A cut connection is not the end of the answer. The text already
            # shown is real, so the cheapest honest recovery is to hand it back
            # as the assistant's partial reply and ask for the rest. Half a tool
            # call, on the other hand, is not something to guess at: that case
            # keeps the hard error.
            if self._truncated and not self._interrupted:
                tool_in_flight = bool(self._pending_tool_calls or self._active_tool_calls)
                if tool_in_flight or truncation_recoveries >= _MAX_TRUNCATION_RECOVERIES:
                    yield ErrorEvent(error=self._truncation_error)
                    return
                truncation_recoveries += 1
                partial = [
                    part
                    for part in self._content[attempt_start:]
                    if isinstance(part, (TextContent, ThinkingContent))
                ]
                if partial:
                    self._messages = [*self._messages, AssistantMessage(content=partial)]
                self._messages = [*self._messages, UserMessage(content=_RECOVERY_HINT_TRUNCATED)]
                self._truncated = False
                self._truncation_error = ""
                self._stop_reason = StopReason.STOP
                continue

            await self._fire("before_execute_tools", iter_ctx)
            async for event in self._run_pending_tools():
                yield event

            await self._fire("after_iteration", iter_ctx)

            # Persist partial turn state so a /stop (cancel) mid-turn can be
            # resumed without losing tool results produced so far.
            await self._emit_checkpoint()

            # Mid-turn injection: a follow-up user message (sub-agent
            # completion, queued prompt) arrived while we were running tools.
            # Feed it back into the conversation and continue the turn instead
            # of ending — mirrors the injection callback pattern.
            injected = await self._drain_injections()
            if injected:
                injection_cycles += 1
                if injection_cycles > _MAX_INJECTION_CYCLES:
                    log.warning("mid-turn injection cap reached; ending turn")
                    return
                self._messages = [*self._messages, *injected]
                self._reset_buffers()
                continue

            # The turn produced tool calls — that's a valid, actionable result.
            if self._tool_results or self._pending_tool_calls:
                self._promote_tool_use_stop_reason()
                return

            has_text = any(
                (getattr(c, "text", None) or getattr(c, "thinking", None)) for c in self._content
            )
            length_truncated = self._stop_reason == StopReason.LENGTH
            if length_truncated and length_recoveries < _MAX_LENGTH_RECOVERIES:
                length_recoveries += 1
                self._messages = [*self._messages, UserMessage(content=_RECOVERY_HINT_LENGTH)]
                self._reset_buffers()
                continue
            if not has_text and empty_retries < _MAX_EMPTY_RETRIES:
                empty_retries += 1
                self._messages = [*self._messages, UserMessage(content=_RECOVERY_HINT_EMPTY)]
                self._reset_buffers()
                continue

            return

    async def _drain_injections(self) -> list[Message]:
        """Poll the injection callback for mid-turn follow-up messages.

        Returns messages to append before the next model call. A missing or
        failing callback yields nothing (ponytail: single global poll point,
        not a per-phase drain loop — enough for sub-agent/queue injection).
        """
        if self._injection_callback is None:
            return []
        try:
            result = self._injection_callback()
            if hasattr(result, "__await__"):
                result = await result
        except Exception:
            log.exception("injection_callback raised; ignoring")
            return []
        if not result:
            return []
        return [m for m in result if isinstance(m, Message)]

    async def _emit_checkpoint(self) -> None:
        """Persist partial turn state via the checkpoint callback (if any)."""
        if self._checkpoint_callback is None:
            return
        try:
            snapshot = {
                "partial_content": [c.model_dump() for c in self._content],
                "tool_results": [r.model_dump() for r in self._tool_results],
                "text_so_far": "".join(
                    getattr(c, "text", "") for c in self._content if hasattr(c, "text")
                ),
            }
            result = self._checkpoint_callback(snapshot)
            if hasattr(result, "__await__"):
                await result
        except Exception:
            log.exception("checkpoint_callback raised; ignoring")

    def _reset_buffers(self) -> None:
        """Clear per-request buffers between recovery attempts.

        The collected content/tool state from a degenerate attempt is dropped;
        the model re-responds from the appended hint. Tool results are never
        kept because a degenerate turn produced none.
        """
        self._content = []
        self._tool_results = []
        self._pending_tool_calls = []
        self._active_tool_calls = {}
        self._tool_arg_counters = {}
        self._think_buffer = []
        self._think_signature = None
        self._text_buffer = []
        self._current_state = None
        self._stop_reason = StopReason.STOP

    # -- Phase 1: open the stream, retrying transient failures ----------------

    async def _open_stream(self) -> AsyncIterator[StreamEvent]:
        """Request the LLM stream. Leaves self._stream as None on terminal failure."""
        tool_defs = get_tool_definitions(self._tools) if self._tools else None

        for attempt_num, delay in enumerate([*self._retry_delays, None]):
            if self._is_cancelled():
                for event in self._interrupted_turn_end():
                    yield event
                return

            request_messages = self._messages
            request_system_prompt = self._system_prompt
            request_tools = tool_defs
            if self._extensions is not None:
                # Dispatched outside the provider try/except below: a raising
                # handler is an extension bug, not a provider failure, so it
                # must not be routed through AGENT_REQUEST_ERROR/retry.
                try:
                    request = await self._extensions.waterfall(
                        AGENT_REQUEST,
                        {
                            "turn": self._turn,
                            "system_prompt": self._system_prompt,
                            "messages": self._messages,
                            "tools": tool_defs,
                        },
                        turn=self._turn,
                    )
                except Exception:
                    log.exception("agent_request waterfall failed; using default request")
                else:
                    if isinstance(request, dict):
                        if isinstance(request.get("system_prompt"), str):
                            request_system_prompt = request["system_prompt"]
                        if isinstance(request.get("messages"), list):
                            request_messages = request["messages"]
                        if isinstance(request.get("tools"), list):
                            request_tools = request["tools"]

            try:
                self._stream = await self._provider.stream(
                    request_messages, system_prompt=request_system_prompt, tools=request_tools
                )
                return
            except Exception as e:  # noqa: BLE001
                extension_retry: float | int | bool | None = None
                extension_abort = False
                extension_compact = False
                if self._extensions is not None:
                    decision = await self._extensions.waterfall(
                        AGENT_REQUEST_ERROR,
                        {"turn": self._turn, "error": str(e), "attempt": attempt_num},
                        turn=self._turn,
                    )
                    if isinstance(decision, dict):
                        if decision.get("abort"):
                            extension_abort = True
                        elif decision.get("compact"):
                            extension_compact = True
                        elif decision.get("retry") is not None:
                            extension_retry = decision["retry"]
                if extension_abort:
                    yield ErrorEvent(error=format_error(e))
                    yield TurnEndEvent(
                        turn=self._turn,
                        assistant_message=None,
                        tool_results=[],
                        stop_reason=StopReason.ERROR,
                    )
                    return
                if extension_compact:
                    # {"compact": True}: end the turn gracefully — no retry, no
                    # error — so the loop can run forced compaction and continue.
                    # Clear any stale stream from a prior recovery iteration so
                    # run() does not emit a second TurnEndEvent.
                    self._stream = None
                    for event in self._compact_turn_end():
                        yield event
                    return
                effective_delay = delay
                extension_forced = False
                if extension_retry is True:
                    extension_forced = True
                    if effective_delay is None:
                        effective_delay = self._retry_delays[-1] if self._retry_delays else 1
                elif isinstance(extension_retry, (int, float)) and not isinstance(
                    extension_retry, bool
                ):
                    extension_forced = True
                    effective_delay = extension_retry
                if (
                    self._provider.should_retry_for_error(e) or extension_forced
                ) and effective_delay is not None:
                    yield RetryEvent(
                        attempt=attempt_num + 1,
                        total_attempts=len(self._retry_delays),
                        delay=effective_delay,
                        error=format_error(e),
                    )
                    if await _sleep_or_cancel(effective_delay, self._cancel_event):
                        for event in self._interrupted_turn_end():
                            yield event
                        return
                    continue
                yield ErrorEvent(error=format_error(e))  # Not retryable or retries exhausted
                yield TurnEndEvent(
                    turn=self._turn,
                    assistant_message=None,
                    tool_results=[],
                    stop_reason=StopReason.ERROR,
                )
                return

    # -- Phase 2: drain the stream, buffering content ---------------------------

    async def _consume_stream(self) -> AsyncIterator[StreamEvent]:
        assert self._stream is not None
        stream_iter = self._stream.__aiter__()
        # Race stream chunks against cancel_event so ESC takes effect immediately,
        # not just when the next chunk happens to arrive from the API.
        cancel_task = (
            asyncio.create_task(self._cancel_event.wait()) if self._cancel_event else None
        )
        tool_call_timeout = tool_call_idle_timeout_seconds()
        stream_timeout = request_idle_timeout_seconds()

        try:
            while True:
                if self._is_cancelled():
                    self._mark_interrupted()
                    break

                # A tool call streaming its arguments is watched on the shorter
                # tool-call clock; text and thinking are watched on the request
                # clock, which has to allow a reasoning model minutes of silence
                # before its first byte. Both reach a stall instead of waiting
                # forever on a connection that went quiet without closing.
                in_tool_call = bool(
                    self._current_state == StreamState.TOOL_CALL or self._pending_tool_calls
                )
                chunk_timeout = tool_call_timeout if in_tool_call else stream_timeout
                outcome, chunk = await self._next_chunk(stream_iter, cancel_task, chunk_timeout)

                if outcome is _ChunkOutcome.STALLED:
                    await _close_stream(self._stream)
                    timeout_secs = chunk_timeout or 0
                    if in_tool_call:
                        # Calls still streaming arguments may be truncated; mark
                        # them so finalization can skip execution instead of
                        # running with partial arguments.
                        for tool_call_data in self._active_tool_calls.values():
                            tool_call_data["stalled"] = True
                        yield WarningEvent(
                            warning=(
                                f"Tool-call stream stalled for {timeout_secs:g}s; "
                                "continuing with collected arguments."
                            )
                        )
                        # Some local providers intermittently miss terminal stream
                        # events after a tool call is fully emitted. If we're already
                        # in a tool call path, finalize what we have and continue
                        # execution.
                        for event in self._finalize_current_state(include_empty=False):
                            yield event
                        self._promote_tool_use_stop_reason()
                        break
                    # A silent text or thinking stream already showed part of an
                    # answer. Hand that part back and ask for the rest instead of
                    # leaving the turn running forever with a partial reply.
                    self._truncated = True
                    self._truncation_error = f"Response stream stalled for {timeout_secs:g}s"
                    for event in self._finalize_current_state(include_empty=False):
                        yield event
                    self._promote_tool_use_stop_reason()
                    break

                if outcome is _ChunkOutcome.CANCELLED:
                    await _close_stream(self._stream)
                    self._mark_interrupted()
                    break

                if outcome is _ChunkOutcome.EXHAUSTED:
                    for event in self._finalize_current_state():
                        yield event
                    self._promote_tool_use_stop_reason()
                    break

                for event in self._handle_chunk(chunk):
                    yield event
        finally:
            # Clean up the cancel waiter task
            if cancel_task and not cancel_task.done():
                await _cancel_and_reap(cancel_task)
            # Let any stream/reasoning hook fires complete before continuing.
            if self._hook_tasks:
                await asyncio.gather(*self._hook_tasks, return_exceptions=True)
                self._hook_tasks = []

        # Handle interruption - finalize partial content
        if self._interrupted:
            for event in self._finalize_current_state(include_empty=False):
                yield event

    async def _next_chunk(
        self, stream_iter, cancel_task: asyncio.Task | None, chunk_timeout: float | None
    ) -> tuple[_ChunkOutcome, object]:
        next_task = asyncio.create_task(_safe_anext(stream_iter))

        if cancel_task and not cancel_task.done():
            done, _ = await asyncio.wait(
                {next_task, cancel_task},
                timeout=chunk_timeout,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if not done:
                await _cancel_and_reap(next_task)
                return _ChunkOutcome.STALLED, None
            if cancel_task in done:
                await _cancel_and_reap(next_task)
                return _ChunkOutcome.CANCELLED, None
            chunk = next_task.result()
        elif chunk_timeout is not None:
            try:
                chunk = await asyncio.wait_for(next_task, timeout=chunk_timeout)
            except TimeoutError:
                await _cancel_and_reap(next_task)
                return _ChunkOutcome.STALLED, None
        else:
            chunk = await next_task

        if chunk is _STREAM_EXHAUSTED:
            return _ChunkOutcome.EXHAUSTED, None
        return _ChunkOutcome.CHUNK, chunk

    def _handle_chunk(self, chunk: object) -> list[StreamEvent]:
        match chunk:
            case ThinkPart(think=t, signature=sig):
                self._queue_hook("emit_reasoning", t)
                return self._on_think_part(t, sig)
            case TextPart(text=t):
                self._queue_hook("on_stream", AgentHookContext(turn=self._turn, iteration=0), t)
                return self._on_text_part(t)
            case ToolCallStart(id=id, name=name, index=index, arguments=initial_arguments):
                return self._on_tool_call_start(id, name, index, initial_arguments)
            case ToolCallDelta(
                index=index,
                arguments_delta=delta,
                replace=replace,
                partial_arguments=partial,
                id=late_id,
                name=late_name,
            ):
                return self._on_tool_call_delta(index, delta, replace, partial, late_id, late_name)
            case ToolCallEnd(index=index, arguments=final_args, arguments_error=arg_error):
                return self._on_tool_call_end(index, final_args, arg_error)
            case StreamDone(stop_reason=reason):
                self._stop_reason = reason
                return self._finalize_current_state()
            case StreamError(error=err, truncated=cut):
                self._stop_reason = StopReason.ERROR
                if cut:
                    # Recorded, not reported: _run_with_recovery decides whether
                    # this becomes a continuation or a visible failure.
                    self._truncated = True
                    self._truncation_error = err
                    return []
                return [ErrorEvent(error=err)]
        return []

    def _on_think_part(self, think: str, signature: str | None) -> list[StreamEvent]:
        # Anthropic can emit signature-only ThinkParts (redacted/
        # encrypted reasoning with no plain-text). Capture the
        # signature but don't open a thinking UI block, otherwise
        # the renderer shows an empty bordered stub. Also trim any
        # leading whitespace from the first visible thinking delta;
        # Anthropic may emit an initial empty/space delta.
        if self._current_state != StreamState.THINK:
            think = think.lstrip()
            if not think:
                if signature:
                    self._think_signature = signature
                return []

        events: list[StreamEvent] = []
        if self._current_state and self._current_state != StreamState.THINK:
            events.extend(self._finalize_current_state())

        if self._current_state != StreamState.THINK:
            events.append(ThinkingStartEvent())

        self._current_state = StreamState.THINK
        self._think_buffer.append(think)
        if signature:
            self._think_signature = signature

        events.append(ThinkingDeltaEvent(delta=think))
        return events

    def _on_text_part(self, text: str) -> list[StreamEvent]:
        # Skip whitespace-only text that would start a new (empty)
        # content block — prevents phantom gaps between thinking
        # and tool-call blocks.
        if not text.strip() and self._current_state != StreamState.TEXT:
            return []

        events: list[StreamEvent] = []
        if self._current_state and self._current_state != StreamState.TEXT:
            events.extend(self._finalize_current_state())

        if self._current_state != StreamState.TEXT:
            events.append(TextStartEvent())

        self._current_state = StreamState.TEXT
        self._text_buffer.append(text)

        events.append(TextDeltaEvent(delta=text))
        return events

    def _on_tool_call_start(
        self, tool_call_id: str, name: str, index: int, initial_arguments: dict | None
    ) -> list[StreamEvent]:
        self._tool_call_count += 1
        events: list[StreamEvent] = []
        if self._current_state and self._current_state != StreamState.TOOL_CALL:
            events.extend(self._finalize_current_state())

        initial_arguments_json = ""
        if initial_arguments:
            try:
                initial_arguments_json = json.dumps(initial_arguments)
            except (TypeError, ValueError):
                initial_arguments_json = ""

        self._current_state = StreamState.TOOL_CALL
        self._active_tool_calls[index] = {
            "index": index,
            "id": tool_call_id,
            "name": name,
            "arguments": initial_arguments_json,
            "initial_arguments": initial_arguments or {},
        }

        events.append(ToolStartEvent(tool_call_id=tool_call_id, tool_name=name))
        return events

    def _find_tool_call_data(self, index: int) -> dict | None:
        """Locate a tool call's stream data by provider index.

        Calls live in ``_active_tool_calls`` while streaming and move to
        ``_pending_tool_calls`` at finalize; the dicts are shared, so either
        lookup sees provider-final fields written before the move.
        """
        data = self._active_tool_calls.get(index)
        if data is not None:
            return data
        for pending in self._pending_tool_calls:
            if pending.get("index") == index:
                return pending
        return None

    def _on_tool_call_delta(
        self,
        index: int,
        delta: str,
        replace: bool,
        partial_arguments: dict | None = None,
        late_id: str | None = None,
        late_name: str | None = None,
    ) -> list[StreamEvent]:
        tool_call = self._find_tool_call_data(index)
        if not tool_call:
            return []

        # Identity can arrive after the start part on some providers.
        if late_id:
            tool_call["id"] = late_id
        if late_name:
            tool_call["name"] = late_name
        if partial_arguments is None:
            # The provider streamed raw fragments without a parsed snapshot
            # (Devin before it computed partials, batch-style tool_calls
            # chunks, any future transport that omits them). Derive the
            # snapshot here from the accumulated text — the UI renders the
            # streaming patch diff from partials alone, so without this
            # those providers show nothing until the call ends. The stream
            # is seeded from the text stored so far, then fed this delta;
            # it stays in sync through later appends/replaces.
            stream = tool_call.get("_args_stream")
            if stream is None:
                stream = ToolCallArgumentsStream()
                if tool_call["arguments"]:
                    stream.append(tool_call["arguments"])
                tool_call["_args_stream"] = stream
            if replace:
                _, partial_arguments = stream.replace(delta)
            else:
                partial_arguments = stream.append(delta)
        if partial_arguments is not None:
            tool_call["partial_arguments"] = partial_arguments

        if replace:
            tool_call["arguments"] = delta
            chunk_count, token_count = 0, 0
        else:
            tool_call["arguments"] += delta
            chunk_count, token_count = self._tool_arg_counters.get(index, (0, 0))

        events: list[StreamEvent] = [
            ToolArgsDeltaEvent(
                tool_call_id=tool_call["id"], delta=delta, partial_arguments=partial_arguments
            )
        ]

        # Count tokens and fire update event every Nth chunk after threshold tokens
        chunk_count += 1
        token_count += _count_tokens(delta)
        self._tool_arg_counters[index] = (chunk_count, token_count)

        if (
            token_count > _TOOL_ARGS_TOKEN_DISPLAY_THRESHOLD
            and chunk_count % _TOOL_ARGS_TOKEN_CHUNK_UPDATE_INTERVAL == 0
        ):
            events.append(
                ToolArgsTokenUpdateEvent(
                    tool_call_id=tool_call["id"],
                    tool_name=tool_call["name"],
                    token_count=token_count,
                )
            )
        return events

    def _on_tool_call_end(
        self, index: int, arguments: dict, arguments_error: str | None
    ) -> list[StreamEvent]:
        """Record a provider's final parse of one tool call's arguments.

        The raw-delta accumulator stays the fallback; when the provider sends a
        ``ToolCallEnd`` its repaired parse (or parse error) wins at finalize.
        """
        tool_call = self._find_tool_call_data(index)
        if tool_call is None:
            return []
        tool_call["ended"] = True
        tool_call["final_arguments"] = arguments
        tool_call["arguments_error"] = arguments_error
        return []

    def _finalize_current_state(self, include_empty: bool = True) -> list[StreamEvent]:
        events: list[StreamEvent] = []

        if self._current_state == StreamState.THINK:
            full_thinking = "".join(self._think_buffer)
            if include_empty or full_thinking:
                self._content.append(
                    ThinkingContent(thinking=full_thinking, signature=self._think_signature)
                )
                events.append(
                    ThinkingEndEvent(thinking=full_thinking, signature=self._think_signature)
                )
            self._think_buffer = []
            self._think_signature = None
        elif self._current_state == StreamState.TEXT:
            full_text = "".join(self._text_buffer)
            from ctx.ai.tool_parser import extract_text_and_tool_calls, has_text_tool_calls

            if has_text_tool_calls(full_text):
                cleaned_text, parsed_calls = extract_text_and_tool_calls(full_text)
                if include_empty or cleaned_text:
                    self._content.append(TextContent(text=cleaned_text))
                    events.append(TextEndEvent(text=cleaned_text))

                for tc in parsed_calls:
                    import uuid

                    tc_id = f"call_{uuid.uuid4().hex[:12]}"
                    tc_data = {
                        "id": tc_id,
                        "name": tc["name"],
                        "arguments": json.dumps(tc["arguments"]),
                        "initial_arguments": tc["arguments"],
                    }
                    self._pending_tool_calls.append(tc_data)
                    events.append(ToolStartEvent(tool_call_id=tc_id, tool_name=tc["name"]))
            else:
                if include_empty or full_text:
                    self._content.append(TextContent(text=full_text))
                    events.append(TextEndEvent(text=full_text))
            self._text_buffer = []
        elif self._current_state == StreamState.TOOL_CALL and self._active_tool_calls:
            self._pending_tool_calls.extend(self._active_tool_calls.values())
            self._active_tool_calls.clear()
            self._tool_arg_counters.clear()

        self._current_state = None
        return events

    # -- Phase 3: execute collected tool calls ---------------------------------

    async def _run_pending_tools(self) -> AsyncIterator[StreamEvent]:
        # 1. First, yield all ToolEndEvents (UI shows all tools in pending state)
        # 2. Then execute each tool and yield ToolResultEvent. Independent reads
        #    are executed concurrently as a batch; mutating and interactive
        #    tools run one at a time in the order the model emitted them.
        finalized_tools: list[PendingToolCall] = []
        for tool_data in self._pending_tool_calls:
            pending = _finalize_tool_call_data(tool_data, self._tools)
            finalized_tools.append(pending)
            self._content.append(pending.tool_call)

            yield ToolEndEvent(
                tool_call_id=pending.tool_call.id,
                tool_name=pending.tool_call.name,
                arguments=pending.tool_call.arguments,
                display=pending.display,
            )

        i = 0
        while i < len(finalized_tools):
            if not self._can_parallelize(finalized_tools[i]):
                async for event in self._run_one_tool(finalized_tools[i]):
                    yield event
                i += 1
                continue

            # A run of consecutive parallel-safe calls forms one batch.
            j = i
            while j < len(finalized_tools) and self._can_parallelize(finalized_tools[j]):
                j += 1
            batch = finalized_tools[i:j]
            if len(batch) == 1:
                async for event in self._run_one_tool(batch[0]):
                    yield event
            else:
                async for event in self._run_parallel_batch(batch):
                    yield event
            i = j

    def _can_parallelize(self, pending: PendingToolCall) -> bool:
        """Whether ``pending`` may share the wire with its sibling calls.

        Anything that is interactive, needs an approval prompt, already failed
        preflight, or is not declared side-effect-free runs on its own so its
        ordering and UI stay deterministic.
        """
        if not config.tools.parallel or pending.tool is None:
            return False
        if pending.preflight_error is not None:
            return False
        if pending.tool.name == "ask_user":
            return False
        if not getattr(pending.tool, "parallel_safe", False):
            return False
        return self._approval_decision(pending) == "allow"

    async def _run_parallel_batch(
        self, batch: list[PendingToolCall]
    ) -> AsyncIterator[StreamEvent]:
        """Run a batch of independent tool calls concurrently.

        Each call streams its own events through a shared queue, so deltas and
        results reach the UI as they happen while the model still waits for the
        whole batch before the next turn. Results are re-ordered back into the
        model's original call order once the batch settles, so the transcript
        does not depend on which read finished first.
        """
        order = {pending.tool_call.id: idx for idx, pending in enumerate(batch)}
        width = max(1, int(config.tools.max_parallel))
        semaphore = asyncio.Semaphore(width)
        queue: asyncio.Queue[tuple[int, StreamEvent | None]] = asyncio.Queue()
        results_start = len(self._tool_results)

        async def _consume(idx: int, pending: PendingToolCall) -> None:
            try:
                async with semaphore:
                    async for event in self._run_one_tool(pending):
                        await queue.put((idx, event))
            finally:
                await queue.put((idx, None))

        tasks = [asyncio.create_task(_consume(idx, pending)) for idx, pending in enumerate(batch)]
        finished = 0
        try:
            while finished < len(tasks):
                _idx, event = await queue.get()
                if event is None:
                    finished += 1
                    continue
                yield event
        finally:
            await asyncio.gather(*tasks, return_exceptions=True)
            appended = self._tool_results[results_start:]
            if len(appended) > 1:
                appended.sort(key=lambda r: order.get(r.tool_call_id, 0))
                self._tool_results[results_start:] = appended

    async def _run_one_tool(self, pending: PendingToolCall) -> AsyncIterator[StreamEvent]:
        """Run one tool call, delegating to ``ctx.toolExecutor`` when set.

        The composition's executor replaces this stage wholesale; the default
        executor delegates back to :meth:`_run_one_tool_default`, so a plugin
        that wraps the stock behaviour only has to intercept and re-yield.
        """
        executor = self._tool_executor
        if executor is not None:
            execute = getattr(executor, "execute", None)
            if execute is not None:
                async for event in execute(pending, runner=self):
                    yield event
                return
            # A bare callable executor is also accepted.
            if callable(executor):
                result = executor(pending, runner=self)
                if hasattr(result, "__aiter__"):
                    async for event in result:
                        yield event
                return
        async for event in self._run_one_tool_default(pending):
            yield event

    async def _run_one_tool_default(self, pending: PendingToolCall) -> AsyncIterator[StreamEvent]:
        """The stock one-tool-call pipeline: gate, approval, hook, execute."""
        file_changes = None
        tool_executed = False
        if self._is_cancelled():
            result = _create_skipped_tool_result(pending.tool_call)
        elif pending.preflight_error is not None:
            result = _create_skipped_tool_result(pending.tool_call, reason=pending.preflight_error)
        elif pending.tool is not None and pending.tool.name == "ask_user":
            async for event in self._run_ask_user(pending):
                yield event
            return
        else:
            approved = True
            decision = self._approval_decision(pending)
            if decision == "deny":
                approved = False
                denied_by_rule = True
            else:
                denied_by_rule = False
            if decision == "prompt":
                loop = asyncio.get_running_loop()
                future: asyncio.Future[ApprovalResponse] = loop.create_future()
                if self._extensions is not None:
                    await self._extensions.emit(
                        PERMISSION_REQUEST,
                        cancel_event=self._cancel_event,
                        permission="tool",
                        tool_name=pending.tool_call.name,
                        arguments=dict(pending.tool_call.arguments),
                        tool_call_id=pending.tool_call.id,
                    )
                yield ToolApprovalEvent(
                    tool_call_id=pending.tool_call.id,
                    tool_name=pending.tool_call.name,
                    display=pending.approval_preview,
                    future=future,
                )
                approved = (
                    await _await_approval(future, self._cancel_event) == ApprovalResponse.APPROVE
                )
                if not approved and self._extensions is not None:
                    await self._extensions.emit(
                        PERMISSION_DENIED,
                        cancel_event=self._cancel_event,
                        permission="tool",
                        tool_name=pending.tool_call.name,
                        arguments=dict(pending.tool_call.arguments),
                        tool_call_id=pending.tool_call.id,
                    )

            # Emit tool_execution_start before any execution/approval gate.
            if self._extensions is not None:
                await self._extensions.emit(
                    TOOL_EXECUTION_START,
                    cancel_event=self._cancel_event,
                    tool_call_id=pending.tool_call.id,
                    tool_name=pending.tool_call.name,
                    args=dict(pending.tool_call.arguments),
                )

            if not approved:
                reason = (
                    "Tool call denied by permission rule."
                    if denied_by_rule
                    else "Tool call denied by user. Ask them what they'd like you to do instead."
                )
                result = _create_skipped_tool_result(pending.tool_call, reason=reason)
            else:
                # tools_pre_execute waterfall: extensions may deny the call or
                # rewrite its arguments after approval but before the TOOL_CALL
                # hook and execution.
                pre_execute: dict | None = None
                if self._extensions is not None:
                    pre_execute = await self._extensions.waterfall(
                        TOOLS_PRE_EXECUTE,
                        {
                            "tool_call_id": pending.tool_call.id,
                            "tool_name": pending.tool_call.name,
                            "arguments": dict(pending.tool_call.arguments),
                            "tool": pending.tool,
                        },
                        tool_call_id=pending.tool_call.id,
                        tool_name=pending.tool_call.name,
                    )
                if isinstance(pre_execute, dict):
                    deny = pre_execute.get("deny")
                    if deny:
                        reason = deny if isinstance(deny, str) else "Denied by extension"
                        result = _create_skipped_tool_result(pending.tool_call, reason=reason)
                        self._tool_results.append(result)
                        yield ToolResultEvent(
                            tool_call_id=pending.tool_call.id,
                            tool_name=pending.tool_call.name,
                            result=result,
                            file_changes=None,
                        )
                        return
                    pre_args = pre_execute.get("arguments")
                    if isinstance(pre_args, dict) and pre_args != pending.tool_call.arguments:
                        pending.tool_call.arguments = dict(pre_args)
                        if pending.tool is not None:
                            try:
                                pending.tool_call.arguments = pending.tool.params(
                                    **pre_args
                                ).model_dump(exclude_none=True)
                                pending.display = pending.tool.format_call(
                                    pending.tool.params(**pre_args)
                                )
                            except (TypeError, KeyError, ValueError, ValidationError) as exc:
                                result = _create_skipped_tool_result(
                                    pending.tool_call,
                                    reason=f"Extension provided invalid args: {exc}",
                                )
                                self._tool_results.append(result)
                                yield ToolResultEvent(
                                    tool_call_id=pending.tool_call.id,
                                    tool_name=pending.tool_call.name,
                                    result=result,
                                    file_changes=None,
                                )
                                return

                # Run the tool_call extension hook. Handlers can return
                # ``{"block": True, "reason": "..."}`` to short-circuit, or
                # ``{"args": {...}}`` to rewrite the arguments.
                block_result: dict | None = None
                if self._extensions is not None:
                    block_result = await self._extensions.emit(
                        TOOL_CALL,
                        cancel_event=self._cancel_event,
                        tool_name=pending.tool_call.name,
                        tool_call_id=pending.tool_call.id,
                        args=dict(pending.tool_call.arguments),
                        tool=pending.tool,
                    )
                if block_result and block_result.get("block"):
                    reason = block_result.get("reason") or "Blocked by extension"
                    result = _create_skipped_tool_result(pending.tool_call, reason=reason)
                else:
                    new_args = block_result.get("args") if block_result else None
                    if new_args is not None and new_args != pending.tool_call.arguments:
                        pending.tool_call.arguments = dict(new_args)
                        if pending.tool is not None:
                            try:
                                pending.tool_call.arguments = pending.tool.params(
                                    **new_args
                                ).model_dump(exclude_none=True)
                                # Refresh display so the UI reflects the new args
                                params_obj = pending.tool.params(**new_args)
                                pending.display = pending.tool.format_call(params_obj)
                            except (TypeError, KeyError, ValueError, ValidationError) as exc:
                                result = _create_skipped_tool_result(
                                    pending.tool_call,
                                    reason=f"Extension provided invalid args: {exc}",
                                )
                                self._tool_results.append(result)
                                yield ToolResultEvent(
                                    tool_call_id=pending.tool_call.id,
                                    tool_name=pending.tool_call.name,
                                    result=result,
                                    file_changes=None,
                                )
                                return

                    output_queue: asyncio.Queue[str] = asyncio.Queue()

                    def _on_tool_output(delta: str) -> None:
                        output_queue.put_nowait(delta)

                    exec_task = asyncio.create_task(
                        _execute_tool(
                            pending.tool_call,
                            pending.tool,
                            self._cancel_event,
                            on_output=_on_tool_output,
                        )
                    )

                    while not exec_task.done():
                        try:
                            delta = await asyncio.wait_for(output_queue.get(), timeout=0.03)
                            if delta:
                                yield ToolOutputDeltaEvent(
                                    tool_call_id=pending.tool_call.id,
                                    tool_name=pending.tool_call.name,
                                    delta=delta,
                                )
                        except TimeoutError:
                            continue

                    while not output_queue.empty():
                        delta = output_queue.get_nowait()
                        if delta:
                            yield ToolOutputDeltaEvent(
                                tool_call_id=pending.tool_call.id,
                                tool_name=pending.tool_call.name,
                                delta=delta,
                            )

                    result, file_changes = await exec_task
                    tool_executed = True

                    # Tool-level finalize_content hook: the tool may return a
                    # replacement ToolResultMessage (None keeps the original).
                    # This is a tool hook, not an extension event, so it applies
                    # even when self._extensions is None. Failures keep the
                    # original result.
                    finalize_content = getattr(pending.tool, "finalize_content", None)
                    if callable(finalize_content):
                        try:
                            finalized = finalize_content(result)
                            if hasattr(finalized, "__await__"):
                                finalized = await finalized
                        except Exception:
                            log.exception("tool finalize_content failed; keeping original result")
                        else:
                            if finalized is not None:
                                result = finalized

                    # Emit tool_execution_end for extension observers.
                    if self._extensions is not None:
                        await self._extensions.emit(
                            TOOL_EXECUTION_END,
                            cancel_event=self._cancel_event,
                            tool_call_id=pending.tool_call.id,
                            tool_name=pending.tool_call.name,
                            args=pending.tool_call.arguments,
                            result=result,
                            is_error=result.is_error,
                        )

                    # Run the tool_result extension hook. Handlers can return
                    # ``{"output": "..."}`` to rewrite what the LLM sees.
                    if self._extensions is not None and result.content:
                        hook_result = await self._extensions.emit(
                            TOOL_RESULT,
                            cancel_event=self._cancel_event,
                            tool_name=pending.tool_call.name,
                            tool_call_id=pending.tool_call.id,
                            args=pending.tool_call.arguments,
                            result=result,
                            is_error=result.is_error,
                        )
                        new_output = _hook_rewritten_output(hook_result)
                        if new_output is not None:
                            result = ToolResultMessage(
                                tool_call_id=result.tool_call_id,
                                tool_name=result.tool_name,
                                content=[TextContent(text=str(new_output))],
                                ui_summary=result.ui_summary,
                                ui_details=result.ui_details,
                                ui_details_full=result.ui_details_full,
                                ui_data=result.ui_data,
                                is_error=result.is_error,
                                file_changes=result.file_changes,
                            )

                    # tools_post_execute waterfall: extensions may replace the
                    # result object before it is appended and streamed.
                    if self._extensions is not None:
                        post_execute = await self._extensions.waterfall(
                            TOOLS_POST_EXECUTE,
                            {
                                "tool_call_id": pending.tool_call.id,
                                "tool_name": pending.tool_call.name,
                                "result": result,
                            },
                            tool_call_id=pending.tool_call.id,
                            tool_name=pending.tool_call.name,
                        )
                        if (
                            isinstance(post_execute, dict)
                            and post_execute.get("result") is not None
                        ):
                            result = post_execute["result"]

        self._tool_results.append(result)
        yield ToolResultEvent(
            tool_call_id=pending.tool_call.id,
            tool_name=pending.tool_call.name,
            result=result,
            file_changes=file_changes,
        )
        if self._extensions is not None and tool_executed:
            await self._extensions.emit(
                TOOLS_RESULT,
                tool_call_id=pending.tool_call.id,
                tool_name=pending.tool_call.name,
                result=result,
            )

    async def _run_ask_user(self, pending: PendingToolCall) -> AsyncIterator[StreamEvent]:
        """Handle the ``ask_user`` tool: validate, prompt, await, emit result.

        The turn runner intercepts ``ask_user`` before it would otherwise
        call ``tool.execute()`` so the user can be prompted mid-turn.
        Pydantic validation errors are surfaced as tool errors (not
        crashes) so a malformed tool call doesn't abort the turn.
        """
        if self._is_cancelled():
            result = _create_skipped_tool_result(pending.tool_call)
            self._tool_results.append(result)
            yield ToolResultEvent(
                tool_call_id=pending.tool_call.id,
                tool_name=pending.tool_call.name,
                result=result,
                file_changes=None,
            )
            return

        # ``pending.tool`` is guaranteed non-None by the caller
        assert pending.tool is not None
        try:
            # Validate against the bound tool's own params model; interactive
            # tools (e.g. ask_user) expose extra helpers on their params, so
            # keep this loosely typed.
            params: Any = pending.tool.params(**pending.tool_call.arguments)
        except Exception as exc:  # ValidationError or similar  # noqa: BLE001
            result = ToolResultMessage(
                tool_call_id=pending.tool_call.id,
                tool_name=pending.tool_call.name,
                content=[TextContent(text=f"Invalid ask_user arguments: {exc}")],
                is_error=True,
            )
            self._tool_results.append(result)
            yield ToolResultEvent(
                tool_call_id=pending.tool_call.id,
                tool_name=pending.tool_call.name,
                result=result,
                file_changes=None,
            )
            return

        questions = [
            AskUserQuestion(
                question=q.question,
                header=q.header or "",
                options=[
                    AskUserOption(
                        label=o.label, description=o.description, preview=o.preview or ""
                    )
                    for o in (q.options or [])
                ],
                multi_select=q.multi_select,
            )
            for q in params.normalized_questions()
        ]

        loop = asyncio.get_running_loop()
        future: asyncio.Future[AskUserResponse] = loop.create_future()

        yield AskUserEvent(tool_call_id=pending.tool_call.id, questions=questions, future=future)

        response = await _await_ask_user(future, self._cancel_event)

        if response is None or response.is_empty:
            result = _create_skipped_tool_result(
                pending.tool_call,
                reason=(
                    "User did not answer the question. Ask them what they'd "
                    "like you to do instead, or proceed with a reasonable "
                    "default and call out the assumption."
                ),
            )
        else:
            result = _build_ask_user_result(pending.tool_call, response)

        self._tool_results.append(result)
        yield ToolResultEvent(
            tool_call_id=pending.tool_call.id,
            tool_name=pending.tool_call.name,
            result=result,
            file_changes=None,
        )

    def _approval_decision(self, pending: PendingToolCall) -> str:
        """``"allow" | "prompt" | "deny"`` for one pending call.

        The composition's ``ctx.permissions`` service wins when present; its
        ``decide`` may tighten the stock decision but never loosen it. A
        standalone turn (no composition) uses
        :func:`~ctx.core.permissions.check_permission` directly. A gate that
        raises fails closed (``"prompt"``) rather than silently approving.
        """
        if not pending.tool:
            return "allow"
        gate = self._permission_gate
        if gate is not None:
            decide = getattr(gate, "decide", None)
            if decide is not None:
                try:
                    return str(decide(pending.tool, pending.tool_call.arguments))
                except Exception:
                    log.exception("permission gate failed; asking the user")
                    return "prompt"
        decision = check_permission(pending.tool, pending.tool_call.arguments)
        return "prompt" if decision == PermissionDecision.PROMPT else "allow"

    def _needs_approval(self, pending: PendingToolCall) -> bool:
        return self._approval_decision(pending) == "prompt"

    # -- Shared state helpers ---------------------------------------------------

    def _is_cancelled(self) -> bool:
        return self._cancel_event is not None and self._cancel_event.is_set()

    def _mark_interrupted(self) -> None:
        self._interrupted = True
        self._stop_reason = StopReason.INTERRUPTED

    def _promote_tool_use_stop_reason(self) -> None:
        if self._pending_tool_calls and self._stop_reason == StopReason.STOP:
            self._stop_reason = StopReason.TOOL_USE

    def _interrupted_turn_end(self) -> list[StreamEvent]:
        return [
            InterruptedEvent(message="Interrupted by user"),
            TurnEndEvent(
                turn=self._turn,
                assistant_message=None,
                tool_results=[],
                stop_reason=StopReason.INTERRUPTED,
            ),
        ]

    def _compact_turn_end(self) -> list[StreamEvent]:
        """Graceful turn end for an ``agent_request_error`` ``{"compact": True}``.

        Ends the turn with ``compact_requested=True`` on the TurnEndEvent so the
        agent loop runs forced compaction and continues the run. Carries whatever
        partial assistant content/tool results the turn has accumulated.
        """
        stop_reason = StopReason.INTERRUPTED if self._is_cancelled() else StopReason.STOP
        events: list[StreamEvent] = []
        if stop_reason == StopReason.INTERRUPTED:
            events.append(InterruptedEvent(message="Interrupted by user"))
        assistant_message = (
            AssistantMessage(content=self._content, usage=None, stop_reason=stop_reason)
            if self._content
            else None
        )
        events.append(
            TurnEndEvent(
                turn=self._turn,
                assistant_message=assistant_message,
                tool_results=list(self._tool_results),
                stop_reason=stop_reason,
                tool_call_count=self._tool_call_count,
                compact_requested=True,
            )
        )
        return events


async def run_single_turn(
    provider: BaseProvider,
    messages: list[Message],
    tools: list[BaseTool],
    system_prompt: str | None = None,
    turn: int = 0,
    cancel_event: asyncio.Event | None = None,
    retry_delays: list[int] | None = None,
    extensions: EventBus | None = None,
    injection_callback: Callable[[], Any] | None = None,
    checkpoint_callback: Callable[[dict[str, Any]], Any] | None = None,
    hooks: AgentHook | None = None,
    tool_executor: Any | None = None,
    permission_gate: Any | None = None,
) -> AsyncIterator[StreamEvent]:
    runner = _TurnRunner(
        provider=provider,
        messages=messages,
        tools=tools,
        system_prompt=system_prompt,
        turn=turn,
        cancel_event=cancel_event,
        retry_delays=retry_delays,
        extensions=extensions,
        injection_callback=injection_callback,
        checkpoint_callback=checkpoint_callback,
        hooks=hooks,
        tool_executor=tool_executor,
        permission_gate=permission_gate,
    )
    async for event in runner.run():
        yield event
