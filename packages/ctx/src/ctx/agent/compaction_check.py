"""Overflow compaction as a standalone, pluggable step.

This is the body the :class:`~ctx.agent.loop.Agent` loop used to carry inline.
It lives here so the default ``ctx.compaction`` service and the agent loop share
one implementation, and so a plugin that provides its own ``compaction`` service
can replace the whole overflow strategy without touching the loop.

The function is an async generator: it yields nothing when the context fits,
otherwise a ``CompactionStartEvent``, any ``CompactionProgressEvent``s, and a
terminal ``CompactionEndEvent``. Session mutation (the preserved tail, the
summary append, the continue-mode nudge) happens inside.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from collections.abc import AsyncIterator
from typing import Any

from ctx.core.compaction import (
    SummaryProgress,
    estimate_messages_tokens,
    generate_summary,
    is_overflow,
    prepare_summary_messages,
    rough_token_count,
)
from ctx.core.events import CompactionEndEvent, CompactionProgressEvent, CompactionStartEvent
from ctx.core.harness_config import get_harness_config
from ctx.plugins.bus import EventBus
from ctx.plugins.event_contract import COMPACTION_END, COMPACTION_START
from ctx.protocol.errors import format_error
from ctx.protocol.types import AssistantMessage, UserMessage

log = logging.getLogger("agent.compaction")

# How often the compaction generator wakes to forward buffered progress.
# Also the cooldown for progress events whose section count did not change.
COMPACTION_PROGRESS_INTERVAL = 0.25


async def check_overflow(
    *,
    session: Any,
    provider: Any,
    system_prompt: str,
    context_window: int | None,
    cancel_event: asyncio.Event | None,
    extensions: EventBus | None,
    force: bool = False,
) -> AsyncIterator[CompactionStartEvent | CompactionProgressEvent | CompactionEndEvent]:
    """Compact the session if the last assistant turn overflowed the window.

    ``session`` is the agent's :class:`~ctx.agent.session.Session`;
    ``provider`` the LLM provider used to write the summary;
    ``context_window`` the model's window (``None`` falls back to the harness
    default). Yields nothing when no compaction is needed.

    ``force=True`` skips the overflow and usage early-returns (extension hooks
    like ``agent_pre_step``'s ``"compact"`` or a turn's
    ``compact_requested`` ask for compaction regardless of window pressure).
    """
    # Get the latest assistant message that has usage.
    # The most recent assistant entry can be interrupted/error and have no usage.
    # Stop searching if we hit a compaction entry to avoid
    # backtracking to pre-compaction usage.
    from ctx.agent.session import CompactionEntry, MessageEntry

    last_usage: Any | None = None
    for entry in reversed(session.active_entries):
        if isinstance(entry, CompactionEntry):
            break
        if isinstance(entry, MessageEntry) and isinstance(entry.message, AssistantMessage):
            usage = entry.message.usage
            if usage is None:
                continue
            last_usage = usage
            break

    if last_usage is None and not force:
        return

    harness_cfg = get_harness_config()
    context_window = context_window or harness_cfg.default_context_window
    threshold_percent = harness_cfg.compaction_threshold_percent

    if (
        not force
        and last_usage is not None
        and not is_overflow(last_usage, context_window, threshold_percent)
    ):
        return

    if cancel_event and cancel_event.is_set():
        return

    if last_usage is not None:
        tokens_before = (
            last_usage.input_tokens
            + last_usage.output_tokens
            + last_usage.cache_read_tokens
            + last_usage.cache_write_tokens
        )
    else:
        tokens_before = int(session.token_totals().context_tokens)
    if not tokens_before:
        total_chars = 0
        for msg in session.all_messages:
            content = getattr(msg, "content", None)
            if isinstance(content, str):
                total_chars += len(content)
            elif isinstance(content, list):
                for part in content:
                    text = getattr(part, "text", None)
                    if isinstance(text, str):
                        total_chars += len(text)
        tokens_before = total_chars // 4

    # Yield start event immediately so UI can show status
    yield CompactionStartEvent(
        tokens_before=tokens_before,
        context_window=context_window,
        trigger="compact" if force else "overflow",
    )

    if extensions is not None:
        await extensions.emit(
            COMPACTION_START, cancel_event=cancel_event, tokens_before=tokens_before
        )

    # Progress events are coalesced: a per-token event would flood the UI
    # queue for a summary that takes tens of seconds, and the only signal
    # worth watching is which of the mandated sections has started.
    last_emit = 0.0
    last_sections = 0
    progress: deque[CompactionProgressEvent] = deque()

    def _on_progress(p: SummaryProgress) -> None:
        nonlocal last_emit, last_sections
        changed = len(p.sections_started) != last_sections
        now = time.monotonic()
        if not changed and now - last_emit < COMPACTION_PROGRESS_INTERVAL:
            return
        last_emit = now
        last_sections = len(p.sections_started)
        progress.append(
            CompactionProgressEvent(chars=p.chars, sections_started=list(p.sections_started))
        )

    try:
        all_messages = list(session.all_messages)
        preserved_from, preserved, preserved_tokens = session.select_preservation_tail(
            min_tokens=harness_cfg.compaction_keep_recent_tokens,
            max_tokens=harness_cfg.compaction_keep_max_tokens,
            min_text_messages=harness_cfg.compaction_min_text_messages,
        )
        summary_input = prepare_summary_messages(
            all_messages,
            prune_tool_results=harness_cfg.compaction_prune_tool_results,
            tool_results_to_keep=harness_cfg.compaction_tool_results_to_keep,
        )
        summary_task = asyncio.create_task(
            generate_summary(
                summary_input,
                provider,
                system_prompt,
                on_delta=_on_progress,
                max_tokens=harness_cfg.compaction_summary_max_tokens,
            )
        )
        # Poll the summary task so queued progress reaches the UI between
        # tokens; generate_summary has no cancel hook of its own.
        while True:
            done, _pending = await asyncio.wait(
                {summary_task}, timeout=COMPACTION_PROGRESS_INTERVAL
            )
            while progress:
                yield progress.popleft()
            if done:
                break
        summary = summary_task.result()

        first_kept_id = session.leaf_id or ""

        user_msg = (
            "[Context compacted — conversation history summarized above."
            " Continue working on the task.]"
        )
        # The next request carries the fixed system prompt, the summary,
        # the preserved recent tail and the framing message.
        tokens_after = estimate_messages_tokens(preserved) + rough_token_count(summary)
        tokens_after += rough_token_count(user_msg) + rough_token_count(system_prompt)

        session.append_compaction(
            summary=summary,
            first_kept_entry_id=first_kept_id,
            tokens_before=tokens_before,
            tokens_after=tokens_after,
            preserved_from_id=preserved_from,
            preserved_tokens=preserved_tokens,
        )

        # In continue mode, inject synthetic continue message that
        # reinforces the active task rather than offering an exit.
        if harness_cfg.compaction_on_overflow == "continue":
            continue_msg = UserMessage(
                content=(
                    "[context compacted — summary above preserves conversation state]\n"
                    "Pick up exactly where you left off. Do not re-read or"
                    " re-explore files you already have context for from the"
                    " summary above. Continue executing the next step of the"
                    " task described in the summary."
                )
            )
            session.append_message(continue_msg)

        yield CompactionEndEvent(
            tokens_before=tokens_before, tokens_after=tokens_after, summary=summary
        )

        if extensions is not None:
            await extensions.emit(
                COMPACTION_END,
                cancel_event=cancel_event,
                tokens_before=tokens_before,
                tokens_after=tokens_after,
                aborted=False,
            )

    except Exception as e:  # noqa: BLE001
        yield CompactionEndEvent(tokens_before=tokens_before, aborted=True, reason=format_error(e))
        if extensions is not None:
            await extensions.emit(
                COMPACTION_END,
                cancel_event=cancel_event,
                tokens_before=tokens_before,
                aborted=True,
                reason=format_error(e),
            )
