import asyncio
from dataclasses import dataclass, field
from typing import Any, Literal

from ctx.core.permissions import ApprovalResponse, AskUserQuestion, AskUserResponse
from ctx.protocol.types import AssistantMessage, FileChanges, StopReason, ToolResultMessage, Usage

# =================================================================================================
# Agent Lifecycle Events
# =================================================================================================


@dataclass
class SessionStartEvent:
    type: Literal["session_start"] = "session_start"
    session_id: str = ""
    cwd: str = ""


@dataclass
class SessionEndEvent:
    type: Literal["session_end"] = "session_end"
    session_id: str = ""
    cwd: str = ""


@dataclass
class AgentStartEvent:
    type: Literal["agent_start"] = "agent_start"


@dataclass
class AgentEndEvent:
    type: Literal["agent_end"] = "agent_end"
    stop_reason: StopReason = StopReason.STOP
    total_turns: int = 0
    total_usage: Usage | None = None


# =================================================================================================
# Turn Lifecycle Events
# =================================================================================================


@dataclass
class TurnStartEvent:
    type: Literal["turn_start"] = "turn_start"
    turn: int = 0


@dataclass
class TurnEndEvent:
    type: Literal["turn_end"] = "turn_end"
    turn: int = 0
    assistant_message: AssistantMessage | None = None
    tool_results: list[ToolResultMessage] = field(default_factory=list)
    stop_reason: StopReason = StopReason.STOP
    tool_call_count: int = 0
    #: Set when an ``agent_request_error`` extension decision asked for
    #: ``{"compact": True}``: the turn ended gracefully so the loop can run
    #: forced compaction and continue the run.
    compact_requested: bool = False


# =================================================================================================
# Content Streaming Events
# =================================================================================================


@dataclass
class ThinkingStartEvent:
    type: Literal["thinking_start"] = "thinking_start"


@dataclass
class ThinkingDeltaEvent:
    type: Literal["thinking_delta"] = "thinking_delta"
    delta: str = ""


@dataclass
class ThinkingEndEvent:
    type: Literal["thinking_end"] = "thinking_end"
    thinking: str = ""
    signature: str | None = None


@dataclass
class TextStartEvent:
    type: Literal["text_start"] = "text_start"


@dataclass
class TextDeltaEvent:
    type: Literal["text_delta"] = "text_delta"
    delta: str = ""


@dataclass
class TextEndEvent:
    type: Literal["text_end"] = "text_end"
    text: str = ""


# =================================================================================================
# Tool Events
# =================================================================================================


@dataclass
class ToolStartEvent:
    type: Literal["tool_start"] = "tool_start"
    tool_call_id: str = ""
    tool_name: str = ""


@dataclass
class ToolArgsDeltaEvent:
    type: Literal["tool_args_delta"] = "tool_args_delta"
    tool_call_id: str = ""
    delta: str = ""
    # Tolerant-parsed snapshot of the arguments received so far, when the
    # provider computes one (partial arguments for live display).
    partial_arguments: dict[str, Any] | None = None


@dataclass
class ToolArgsTokenUpdateEvent:
    type: Literal["tool_args_token_update"] = "tool_args_token_update"
    tool_call_id: str = ""
    tool_name: str = ""
    token_count: int = 0


@dataclass
class ToolEndEvent:
    type: Literal["tool_end"] = "tool_end"
    tool_call_id: str = ""
    tool_name: str = ""
    arguments: dict[str, Any] = field(default_factory=dict)
    display: str = ""  # Formatted display string from tool.format_call()


@dataclass
class ToolOutputDeltaEvent:
    """Incremental output delta emitted in real-time during tool execution."""

    type: Literal["tool_output_delta"] = "tool_output_delta"
    tool_call_id: str = ""
    tool_name: str = ""
    delta: str = ""


@dataclass
class ToolResultEvent:
    type: Literal["tool_result"] = "tool_result"
    tool_call_id: str = ""
    tool_name: str = ""
    result: ToolResultMessage | None = None
    file_changes: list[FileChanges] | None = None


@dataclass
class ToolApprovalEvent:
    type: Literal["tool_approval"] = "tool_approval"
    tool_call_id: str = ""
    tool_name: str = ""
    display: str = ""
    future: asyncio.Future[ApprovalResponse] | None = None


@dataclass
class AskUserEvent:
    """Yielded when the agent invokes the ``ask_user`` tool.

    Carries a 1-4 question questionnaire (rpiv-style). The UI displays
    the tabbed dialog, collects answers, and sets the future's result.
    The turn runner awaits the future and feeds the response back to
    the agent as a normal tool result. A single-question call still
    arrives as a one-entry ``questions`` list; ``options`` is empty for
    open-ended questions where only free text applies.
    """

    type: Literal["ask_user"] = "ask_user"
    tool_call_id: str = ""
    questions: list[AskUserQuestion] = field(default_factory=list)
    future: asyncio.Future[AskUserResponse] | None = None


# =================================================================================================
# Compaction Events
# =================================================================================================


@dataclass
class CompactionStartEvent:
    type: Literal["compaction_start"] = "compaction_start"
    tokens_before: int = 0
    context_window: int = 0
    trigger: str = ""  # "overflow" | "manual"


@dataclass
class CompactionProgressEvent:
    type: Literal["compaction_progress"] = "compaction_progress"
    chars: int = 0
    sections_started: list[tuple[int, str]] = field(default_factory=list)


@dataclass
class CompactionEndEvent:
    type: Literal["compaction_end"] = "compaction_end"
    tokens_before: int = 0
    tokens_after: int = 0
    aborted: bool = False
    reason: str = ""  # why compaction aborted, empty on success
    summary: str = ""


# =================================================================================================
# Other Events
# =================================================================================================


@dataclass
class RetryEvent:
    type: Literal["retry"] = "retry"
    attempt: int = 0
    total_attempts: int = 3
    delay: float = 0.0
    error: str = ""


@dataclass
class ErrorEvent:
    type: Literal["error"] = "error"
    error: str = ""


@dataclass
class WarningEvent:
    type: Literal["warning"] = "warning"
    warning: str = ""


@dataclass
class InterruptedEvent:
    type: Literal["interrupted"] = "interrupted"
    message: str = "Interrupted by user"


# =================================================================================================
# Background Task Events
# =================================================================================================


@dataclass
class BackgroundTaskCompletedEvent:
    """Yielded between parent turns when a background sub-agent finishes.

    Carries an explicit ``notification_tag`` so consumers can
    distinguish a system notification from a real user message
    (anthropics/claude-code#35610). The parent agent loop also
    appends a synthetic ``UserMessage`` to the session tagged with
    :data:`ctx.tools.background.BACKGROUND_NOTIFICATION_TAG` so the
    model sees the completion before the next turn starts. The event
    itself is yielded to the UI for status affordances only.

    The notification is delivered at most once per task — see
    :meth:`ctx.tools.background.BackgroundTaskManager.drain_completed`.
    """

    type: Literal["background_task_completed"] = "background_task_completed"
    task_id: str = ""
    description: str = ""
    subagent_type: str = ""
    status: Literal["completed", "error", "cancelled"] = "completed"
    summary: str = ""
    turns: int = 0
    total_tokens: int = 0
    notification_tag: str = "ctx:background-task-completion"


@dataclass
class HostNoticeEvent:
    """A parent-side host notice surfaced to the UI.

    Yielded at turn boundaries when the parent has queued text for the model
    (a finished background task, a sub-agent's reply). The notice text is also
    appended to the session as a synthetic ``UserMessage`` so the model sees it
    on the next turn; this event is for display only.
    """

    type: Literal["host_notice"] = "host_notice"
    kind: Literal["notice"] = "notice"
    text: str = ""


# =================================================================================================
# Union Types
# =================================================================================================

# Events yielded by run_single_turn (turn.py)
StreamEvent = (
    ThinkingStartEvent
    | ThinkingDeltaEvent
    | ThinkingEndEvent
    | TextStartEvent
    | TextDeltaEvent
    | TextEndEvent
    | ToolStartEvent
    | ToolArgsDeltaEvent
    | ToolArgsTokenUpdateEvent
    | ToolEndEvent
    | ToolOutputDeltaEvent
    | ToolResultEvent
    | ToolApprovalEvent
    | AskUserEvent
    | HostNoticeEvent
    | RetryEvent
    | TurnEndEvent
    | ErrorEvent
    | WarningEvent
    | InterruptedEvent
    | BackgroundTaskCompletedEvent
)

# All events yielded by Agent.run() (loop.py)
Event = (
    SessionStartEvent
    | SessionEndEvent
    | AgentStartEvent
    | AgentEndEvent
    | TurnStartEvent
    | CompactionStartEvent
    | CompactionProgressEvent
    | CompactionEndEvent
    | StreamEvent
)
