"""The vx TUI: a terminal front end for the ctx agent runtime.

The frame is built bottom-up: transcript, ``─`` rule,
composer, ``─`` rule, hint row. Overlays (approval, questions, pickers) take
the composer's place instead of printing into the transcript.

Rows may also *contribute* to the frame: ``ctx.tui`` carries a frame-rows
contributor, a statusline segment and a ticker, and this module asks for all
three by handing over a :class:`ctx.code.tui.ext.Frame` — what model is in use,
how much room there is, what the person last said. Nothing provider-specific is
decided here; the composition decides. ``ads`` and ``credits`` are the rows that
use it, and removing them removes the panel.
"""

from __future__ import annotations

import logging
import os
import re
import signal
import threading
import time
from collections import deque
from contextlib import suppress
from typing import TYPE_CHECKING, Any

import ctx.code.tools
from ctx.code import attachments as attach
from ctx.code import history as prompt_history
from ctx.code import prefs, titles
from ctx.code.atpath import expand_paths, list_candidates, parse_at
from ctx.code.brand import VERSION
from ctx.code.permissions import BUILTIN_MODES, PermissionRuntime
from ctx.code.tui import blocks, ext, footer, panels, sidebar
from ctx.code.tui.viewport import Viewport
from ctx.term import ansi, chrome, theme
from ctx.term.canvas import Painter
from ctx.term.composer import caret_visual, caret_window, prompt_row, render_rows, wrap_input
from ctx.term.keys import KeyDecoder
from ctx.term.menu import rows as menu_rows
from ctx.term.terminal import Terminal

if TYPE_CHECKING:
    # Annotation only: these modules pull ctx's agent graph (plus aiohttp) in,
    # and the shell has to answer a key before that finishes loading.
    from ctx.agent.runtime import ConversationRuntime
    from ctx.code.commands import CommandsMixin as _CommandBase
    from ctx.core import AskUserEvent, AskUserResponse, ToolApprovalEvent
else:
    # The real mixin is grafted onto the class on the first ``/`` (see
    # ``_graft_commands``); importing it here would cost ~600 ms of ctx.
    _CommandBase = object

MAX_INPUT_LINES = 8

#: How long the session must stay quiet before the naming call goes out. A
#: title is background polish; a prompt typed inside this window wins, and the
#: next turn end asks again.
_TITLE_QUIET_DELAY_S = 1.5

_SWARM_IDLE_WAKEUP_PROMPT = (
    "All swarm workers are waiting or idle. Read the latest board posts, then "
    "decide whether to assign more work or report the result to the user."
)

#: Swarm posts held for injection while a turn runs. A burst larger than this is
#: noise; the rest stay on the board, where a read finds them.
_MAX_SWARM_MENTIONS = 16

#: Rows one wheel notch or arrow press moves the transcript. Small enough to
#: read back through a reply line by line, large enough not to crawl.
SCROLL_STEP = 3

#: The transcript keeps at least this many columns when the sidebar is dragged
#: wider -- a divider you can pull still must not eat the reader's view.
_MIN_TRANSCRIPT_COLS = 24

#: Blank columns between the transcript text and the sidebar's rule, so wrapped
#: lines stop short of the divider instead of butting against it.
_RULE_GAP = 2

#: How long a finished plan stays in the panel before it hides. The model closes a
#: plan by marking every step done (or clearing it); a moment of "all done" is
#: worth seeing, a finished plan parked in the corner forever is not.
_PLAN_LINGER_SECONDS = 6.0

#: The same grace for the terminals: a finished job lingers so its final state is
#: readable, then drops, and with no jobs left the section hides on its own.
_TERMINAL_LINGER_SECONDS = 6.0

#: Bound in ``run``: importing asyncio before the first frame would put ~85 ms
#: of module loading in front of the keyboard.
asyncio: Any = None


class _RunDone:
    pass


#: Classes whose command mixins are already grafted.
_GRAFTED: set[type] = set()


def _graft_commands(cls: type, mixin: type) -> None:
    """Copy a command mixin's methods onto ``cls``, first time only.

    Names the shell already defines win: ``CommandSupport`` declares stubs for
    ``_notice``/``_draw`` and friends, and those must not overwrite the real
    implementations.
    """
    if cls in _GRAFTED:
        return
    for name in dir(mixin):
        if name.startswith("__"):
            continue
        if name not in cls.__dict__:
            setattr(cls, name, getattr(mixin, name))
    _GRAFTED.add(cls)


class VxApp(_CommandBase):
    """The shell. Slash commands live in ``ctx.code.commands`` and load on first use."""

    def __init__(
        self,
        *,
        cwd: str,
        model: str | None = None,
        provider: str | None = None,
        api_key: str | None = None,
        base_url: str | None = None,
        resume_session: str | None = None,
        continue_recent: bool = False,
        openai_compat_auth_mode: str | None = None,
        anthropic_compat_auth_mode: str | None = None,
        terminal: Terminal | None = None,
        painter: Painter | None = None,
        boot_args: Any = None,
    ) -> None:
        self.cwd = cwd
        #: argv for the deferred plugin boot (see ``_init_runtime``).
        self._boot_args = boot_args
        self._init_kwargs: dict[str, Any] = dict(
            model=model,
            provider=provider,
            api_key=api_key,
            base_url=base_url,
            resume_session=resume_session,
            continue_recent=continue_recent,
            openai_compat_auth_mode=openai_compat_auth_mode,
            anthropic_compat_auth_mode=anthropic_compat_auth_mode,
        )
        theme.apply_theme()
        # A caller can hand over a terminal it already put in raw mode and
        # painted (ctx.code.tui.splash), so the shell is on screen before ctx loads.
        self.term = terminal or Terminal()
        self._term_ready = terminal is not None
        self.viewport = Viewport()
        # A patch that changes what the TUI draws repaints through this, so a
        # plugin loaded mid-session (or unloaded) is visible on the next tick.
        with suppress(Exception):
            ext.set_invalidator(self.viewport.invalidate)
        # The scrollback is ours to bound: the alternate screen gives the
        # terminal none of its own, so this is vx's history-limit.
        with suppress(Exception):
            self.viewport.limit_history(prefs.history_rows())
        self.painter = painter or Painter()
        self.decoder = KeyDecoder()

        # Composer
        self._input = ""
        self._cursor = 0
        self._history: list[str] = []
        self._history_idx: int | None = None
        self._history_draft = ""
        #: Images the next prompt will carry, pasted or named with ``@``.
        self._attachments: list[attach.Attachment] = []
        #: The last killed text, so ctrl+y can bring it back.
        self._kill_ring = ""
        #: Composer edits, for ctrl+z.
        self._undo_stack: list[tuple[str, int]] = []

        # Agent
        self.runtime: ConversationRuntime | None = None
        self._is_running = False
        self._run_label = "working"
        self._run_started = 0.0
        #: The agent emits InterruptedEvent from more than one layer (the turn
        #: runner and the loop boundary), so a single user interrupt can arrive
        #: several times. One notice per run is what the reader wants to see.
        self._interrupt_noticed = False
        self._cancel_event: asyncio.Event | None = None
        self._pending_queue: deque[str] = deque()
        #: The running agent, so a steer can reach this turn's next model call.
        self._live_agent: Any = None
        #: Whether the queued-prompts summary is expanded (alt+q).
        self._queue_open = False
        #: Filled in ``run``: asyncio costs ~85 ms and none of it is needed to
        #: paint the frame or read a key.
        self._events: Any = None
        self._events_import_done = False
        self._live_assistant: blocks.Assistant | None = None
        self._live_thinking: blocks.Thinking | None = None
        self._thinking_started: float | None = None
        self._tool_blocks: dict[str, blocks.ToolStatusBlock] = {}
        #: The plan on the right, and the terminals the run left open. Both are
        #: read off real state -- a tool result, or the job registry. Nothing to
        #: drift.
        self._sidebar = sidebar.Sidebar()
        #: When a closed plan should stop being drawn (monotonic), or None.
        self._plan_hide_at: float | None = None
        #: The swarm board page: ``left`` (or /swarm, or alt+s) opens it. It is a
        #: whole page, not a docked column, because a room needs the width.
        self._swarm: Any = None
        self._swarm_idle_engine: Any = None
        #: Where the last frame put its body, for the page's own hit-testing.
        self._swarm_rows = 0
        #: The last swarm frame + width, for mouse hit-testing.
        self._swarm_frame: list[str] = []
        self._swarm_cols = 0
        #: Worker tool calls waiting on you, oldest first, and the tools you have
        #: already allowed for this swarm (a decision that outlives one member).
        self._swarm_asks: list[Any] = []
        self._swarm_allowed: set[str] = set()
        #: Posts that named the coordinator while a turn was running, as
        #: ``(monotonic arrival, post)``: the pump injects them into that turn.
        self._swarm_mentions: deque[tuple[float, Any]] = deque()
        #: The panel belongs to the work: it opens when the agent has a plan or
        #: terminals, and closes when it has neither.
        self._show_sidebar = False
        #: A session-scoped override that hides the panel outright, on top of the
        #: automatic show-when-there-is-content rule. Toggled with alt+t.
        self._sidebar_hidden = False
        #: A user-dragged panel width (columns), or None for the automatic quarter.
        #: Set by dragging the divider; session-scoped.
        self._sidebar_width: int | None = None
        self._sidebar_drag = False
        #: The transcript width of the last non-drag frame. While the divider is
        #: dragged the transcript is rendered at this width (a cache hit) so the
        #: whole transcript is not re-wrapped on every motion event.
        self._transcript_width = 0
        #: The terminal drawer: one running job, open over the transcript until
        #: it is closed. Clicking a terminal in the panel opens its drawer.
        self._terminal: panels.TerminalPanel | None = None
        #: Where the panel sat in the last frame, for hit-testing a click.
        self._side_main = 0
        self._side_cols = 0
        #: The drawer's ``(x, y, width, height)`` in the last frame, if any.
        self._drawer_rect: tuple[int, int, int, int] | None = None
        with suppress(Exception):
            # Reading prefs is cheap here and must never fail boot.
            plan_open, jobs_open, stats_open = prefs.sidebar_folds()
            self._sidebar.todos_open = plan_open
            self._sidebar.jobs_open = jobs_open
            self._sidebar.stats_open = stats_open
        #: The diff drawn under a patch that is still being written.
        self._stream_diffs: dict[str, blocks.DiffOutput] = {}
        self._tool_started: dict[str, float] = {}
        self._tool_groups: dict[str, blocks.ToolGroup] = {}
        #: The group the running turn is still adding calls to. vx groups a
        #: run of calls, so anything else in the transcript ends it.
        self._live_group: blocks.ToolGroup | None = None
        #: The calls the running turn ran and finished, which its recap sums up.
        self._turn_calls: list[blocks.ToolStatusBlock] = []
        self._finished = 0
        #: Rows the last frame gave the transcript, which bounds scrolling.
        self._body_rows = 0
        #: (first visible row, cursor it was paged for). The cursor travelling
        #: away means the window follows it again, so typing never pages you.
        self._input_scroll: tuple[int, int] | None = None
        self._last_ctrl_c = 0.0
        self._usage = {"in": 0, "out": 0}
        self._context_total: int | None = None
        self._context_used = 0
        self._stats_at = 0.0
        # Live turn telemetry for the sidebar STATS section. Timestamps are
        # monotonic: ttft is request->first token, tps is output/decode time.
        self._tel_turn_start: float | None = None
        self._tel_first_token: float | None = None
        self._tel_out_chars = 0
        self._tel_tps_now = 0.0
        self._tps_history: deque[float] = deque(maxlen=12)
        self._cache_history: deque[float] = deque(maxlen=12)

        # Overlays
        self._approval: dict[str, Any] | None = None
        self._ask: dict[str, Any] | None = None
        self._menu: dict[str, Any] | None = None
        self._permissions_panel_scroll = 0
        self._prompt: dict[str, Any] | None = None
        self._activity: str = ""

        # Transcript search (ctrl+f). The query lives here; the matches and
        # highlight spans live on the viewport so a redraw cannot lose them.
        self._searching = False
        self._search = ""
        self._search_cursor = 0
        #: The last painted frame, for hit-testing OSC 8 links under the mouse.
        self._frame: list[str] = []
        #: A read of stdin is handled as one batch: keys are applied to state
        #: first, then a single frame is painted for the whole burst. A trackpad
        #: sends a dozen wheel reports per gesture, and painting between them was
        #: most of the stutter.
        self._batching = False
        self._draw_wanted = False
        self._draw_force = False

        self._exiting = False
        self._ticker_task: asyncio.Task | None = None
        #: The ``(rows, cols)`` the last frame was laid out for. A resize that
        #: lands between ticks repaints through ``_draw`` itself, so a drag
        #: that emits forty SIGWINCHes costs one layout, not forty.
        self._last_size: tuple[int, int] | None = None
        #: Session ids already asked for a title, and the call that is running.
        self._titled: set[str] = set()
        self._title_task: asyncio.Task | None = None
        #: The recap on screen, the call drafting the next one, and the clock
        #: the idle timer reads. A recap is a note about the session, so it is
        #: replaced, never stacked.
        self._recap: blocks.RecapCard | None = None
        self._recap_task: asyncio.Task | None = None
        self._idle_since: float | None = None
        #: What the session has changed so far, for the recap's bottom rule.
        self._session_files = 0
        self._session_added = 0
        self._session_removed = 0
        self._boot_task: asyncio.Task | None = None
        self._ready: Any = None

        # Permission runtime (vx-native)
        self._permission_runtime = PermissionRuntime()

    # ==================================================================
    # lifecycle
    # ==================================================================

    async def run(self) -> int:
        global asyncio

        import asyncio

        _silence_terminal_logging()
        self._events = asyncio.Queue()
        self._ready = asyncio.Event()
        loop = asyncio.get_running_loop()
        self._ticker_task = loop.create_task(self._ticker())
        try:
            await self._startup()
            await self._main_loop()
        finally:
            if self._ticker_task:
                self._ticker_task.cancel()
            if self._swarm_idle_engine is not None:
                self._swarm_idle_engine.set_all_idle_callback(None)
                self._swarm_idle_engine = None
            if self._title_task is not None:
                self._title_task.cancel()
            if self._boot_task is not None:
                self._boot_task.cancel()
            if self.runtime is not None:
                with suppress(Exception):
                    await self.runtime.close()
            # Jobs die with the session: no orphaned dev server, no stray build
            # still holding a port after the panel is gone.
            with suppress(Exception):
                from ctx.code.jobs import REGISTRY

                await REGISTRY.kill_all()
            # Swarm workers die with the session too: their providers close and
            # their tasks are not orphaned.
            with suppress(Exception):
                from ctx.code.swarm.engine import close_all_engines

                await close_all_engines()
            self.term.exit()
        return 0

    async def _startup(self) -> None:
        if not self._term_ready:
            self.term.enter()
        # Measure the terminal before the first frame: every rule and separator
        # vx draws is an ambiguous-width glyph, and a terminal that doubles them
        # turns the pane into two wrapped lines. Keys pressed during the probe
        # are replayed once the reader is attached.
        early = self._probe_terminal()
        self.painter.reset()
        self._last_size = self.term.size()
        loop = asyncio.get_running_loop()
        loop.add_reader(self.term._fd, self._on_stdin)
        signal.signal(signal.SIGWINCH, lambda *_: self._on_resize())
        for key in early:
            with suppress(Exception):
                self._handle_key(key)
        from ctx.code.cli import trace

        trace("keyboard live")
        self._welcome()
        # Paint and start reading keys before the runtime loads: ctx's context
        # load (skills, model limits) costs over a second.
        self._draw(force=True)
        self._boot_task = loop.create_task(self._boot())

    def _probe_terminal(self) -> list[str]:
        """Settle how wide ambiguous glyphs are; return keys seen meanwhile.

        The CLI normally does this before the splash, so all that is left here
        is replaying the keystrokes that arrived while the terminal was asked.
        """
        events: list[str] = []
        early = getattr(self.term, "early_input", b"")
        if early:
            self.term.early_input = b""
            events = self.decoder.feed(early)
        with suppress(Exception):
            from ctx.code.tui import width_policy

            leftover = width_policy.resolve(self.term)
            if leftover:
                events.extend(self.decoder.feed(leftover))
        return events

    def _prune_old_sessions(self) -> None:
        """Housekeeping in the background: done sessions cost nothing to keep.

        The session this process is using is protected by path, so a run that
        starts on an old transcript cannot have its own file pulled out from
        under it.
        """
        from ctx.core.session_retention import prune_in_background

        session = getattr(self.runtime, "session", None)
        path = getattr(session, "session_file", None)
        prune_in_background(protect=[path] if path is not None else [])

    def _load_prompt_history(self) -> None:
        """Fill the composer's history off the boot path.

        ``ctx.core`` exports the event types, so importing ``ctx.core.store`` to
        read 50 prompt strings pulls ctx.protocol and aiohttp first (~300 ms).
        Nothing needs the history until an arrow key is pressed.
        """
        from ctx.code import history as prompt_history

        try:
            entries = prompt_history.load()
        except Exception:  # noqa: BLE001
            return
        self._history = entries + self._history if self._history else entries

    async def _boot(self) -> None:
        try:
            await self._init_runtime()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            self._notice(f"startup failed: {exc}", tone="error")
        finally:
            _release_boot_memory()
            with suppress(Exception):
                self._prune_old_sessions()
            with suppress(Exception):
                self._load_prompt_history()
            from ctx.code.cli import trace

            trace("runtime ready")
            self._ready.set()
            self.viewport.touch()
            if self._pending_queue and not self._is_running:
                self._enqueue_or_run(self._pending_queue.popleft())

    def _welcome(self) -> None:
        self.viewport.add(blocks.Welcome(version=VERSION))

    async def _init_runtime(self) -> None:
        # Everything ctx lives behind this point: the module graph alone costs
        # most of a second, and the frame above is already painted and reading
        # keys by the time this runs.
        if self._boot_args is not None:
            from ctx.code.cli import BootError, boot_plugin_graph, trace

            try:
                boot_plugin_graph(self._boot_args, cwd=self.cwd)
            except BootError as exc:
                self._notice(f"startup failed: {exc}", tone="error")
                raise
            finally:
                trace("plugin graph loaded")

        from ctx.agent.agents import AgentRegistry, load_all_agents
        from ctx.agent.runtime import ConversationRuntime
        from ctx.core.config import config
        from ctx.plugins.bootstrap import active_host
        from ctx.plugins.bus import ExtensionBus

        k = self._init_kwargs
        tools = ctx.code.tools.register_all()

        # The event bus the agent loop emits lifecycle events on: the running
        # composition's hub, in the bus shape the runtime expects.
        host = active_host()
        bus = ExtensionBus(host.hub) if host is not None else None

        registry = AgentRegistry()
        with suppress(Exception):
            loaded_agents, agent_errors = load_all_agents(cwd=self.cwd)
            registry.agents = loaded_agents
            registry.errors = agent_errors
            for err in agent_errors:
                self._notice(f"agent error: {err}", tone="warning")

        self.runtime = ConversationRuntime(
            cwd=self.cwd,
            model=k["model"],
            model_provider=k["provider"],
            api_key=k["api_key"],
            base_url=k["base_url"],
            tools=tools,
            openai_compat_auth_mode=k["openai_compat_auth_mode"] or "auto",
            anthropic_compat_auth_mode=k["anthropic_compat_auth_mode"] or "auto",
            extensions=bus,
            agent_registry=registry,
            active_agent=registry.active,
            # ``/model`` reads one provider when a filter is set, so warming all
            # ~6.4k models would be seconds of CPU for rows we throw away.
            warm_model_catalog=False,
        )

        from ctx.code.cli import trace

        trace("runtime constructed")
        result = self.runtime.initialize(
            resume_session=k["resume_session"], continue_recent=k["continue_recent"]
        )
        trace("runtime initialized")
        self._warm_model_catalog()
        with suppress(Exception):
            # ctx's config carries the theme the user last chose; the splash
            # painted with the default before ctx was importable.
            theme.apply_named(config.ui.theme)
        with suppress(Exception):
            from ctx.ai.models import get_model

            info = get_model(
                getattr(self.runtime, "model", "") or "",
                getattr(self.runtime, "model_provider", None),
            )
            self._context_total = getattr(info, "context_window", None) if info else None
        if result.provider_error:
            self._notice(f"provider error: {result.provider_error}", tone="error")
        elif self.runtime.provider is None:
            self._notice(
                "no provider configured — set an API key or run `ctx auth` "
                "(vx shares the ctx config in ~/.ctx)",
                tone="warning",
            )
        else:
            self._render_session_history()

    def _warm_model_catalog(self) -> None:
        """Warm the rows ``/model`` will show, so the picker opens at once.

        A scoped picker only reads its own provider back out of the catalog
        store, so that slice is warmed here (tens to hundreds of ms). Without a
        filter the full catalog (~6.4k models, seconds) is built on a worker
        thread instead of blocking the boot task.
        """
        with suppress(Exception):
            from ctx.ai.provider_catalog import get_catalog_models_for
            from ctx.code.cli import trace
            from ctx.core.config import get_config

            filtered = get_config().ui.model_provider_filter
            trace("catalog warm start")
            if filtered and get_catalog_models_for(filtered, enrich=False) is not None:
                trace("catalog warm end (scoped)")
                return
            trace("catalog warm end (deferred)")
            import threading

            from ctx.ai.models import get_all_models

            threading.Thread(target=lambda: get_all_models(enrich=False), daemon=True).start()

    # -- history -------------------------------------------------------

    def _render_session_history(self) -> None:
        session = self.runtime.session if self.runtime else None
        if session is None:
            return
        # ctx replays every active entry, so a resumed session shows the whole
        # conversation; clipping it here was what hid older turns.
        self._reset_sidebar()
        self._render_history_messages(list(session.messages))

    def _render_history_messages(self, msgs: list[Any]) -> None:
        """Replay a session's messages as the live transcript would draw them.

        vx projects a whole session through the same grouping it uses while
        running, so an old turn reads like a new one: a run of calls shares a
        header and its results, instead of each call standing alone.
        """
        group: blocks.ToolGroup | None = None
        by_call_id: dict[str, blocks.ToolStatusBlock] = {}
        from ctx.protocol.types import (
            AssistantMessage,
            TextContent,
            ThinkingContent,
            ToolCall,
            ToolResultMessage,
            UserMessage,
        )

        for msg in msgs:
            if isinstance(msg, UserMessage):
                group = None
                content = msg.content
                if isinstance(content, str):
                    text = content
                    images = 0
                else:
                    text = " ".join(p.text for p in content if isinstance(p, TextContent))
                    images = sum(1 for p in content if type(p).__name__ == "ImageContent")
                if text.strip() or images:
                    chip = f"{images} image{'s' if images != 1 else ''}" if images else ""
                    self.viewport.add(blocks.UserTurn(text=text, attachments=chip))
                continue
            if isinstance(msg, AssistantMessage):
                thinking = "".join(
                    p.thinking for p in msg.content if isinstance(p, ThinkingContent)
                )
                text = "".join(p.text for p in msg.content if isinstance(p, TextContent))
                # ctx replays thinking above the reply; keeping it means a
                # resumed session still carries the reasoning, not just the
                # answer (ctrl+o prints it).
                if thinking.strip():
                    # Replayed reasoning is already finished, so it arrives folded.
                    self.viewport.add(blocks.Thinking(text=thinking, streaming=False))
                    group = None
                if text.strip():
                    self.viewport.add(blocks.Assistant(text=text))
                    group = None
                for call in (p for p in msg.content if isinstance(p, ToolCall)):
                    block = _make_tool_status_block(call.name)
                    _populate_tool_block_args(block, call.name, call.arguments)
                    if call.name == "apply_patch":
                        # Standalone, so an old turn groups calls the way a
                        # live one does.
                        self.viewport.add(blocks.ToolGroup(calls=[block]))
                        group = None
                    else:
                        if group is None:
                            group = blocks.ToolGroup()
                            self.viewport.add(group)
                        group.calls.append(block)
                    by_call_id[call.id] = block
                continue
            if isinstance(msg, ToolResultMessage):
                self._note_result(msg, msg.file_changes)
                block = by_call_id.get(msg.tool_call_id)
                if block is None:
                    continue
                block.status = "error" if msg.is_error else "ok"
                block.finished = len(by_call_id)
                if isinstance(block, blocks.BashToolStatus):
                    _apply_exit_status(block, msg)
                if isinstance(block, blocks.SearchToolStatus):
                    _apply_search(block, msg)

    def _render_history_message(self, msg: Any) -> None:
        self._render_history_messages([msg])

    # ==================================================================
    # input
    # ==================================================================

    def _on_stdin(self) -> None:
        if self.term.eof:
            # stdin is gone for good; without this the reader callback fires
            # forever on a descriptor that can never produce data.
            self._exiting = True
            return
        data = self.term.read_available()
        if not data:
            return
        try:
            events = self.decoder.feed(data)
        except Exception:  # noqa: BLE001
            return
        self._batching = True
        try:
            for ev in events:
                with suppress(Exception):
                    self._handle_key(ev)
        finally:
            self._batching = False
        self._flush_draw()

    def _flush_draw(self) -> None:
        """Paint the frame a batch of keys asked for, once."""
        if not self._draw_wanted:
            return
        force = self._draw_force
        self._draw_wanted = False
        self._draw_force = False
        self._draw(force=force)

    def _on_resize(self) -> None:
        # Painter invalidation and the repaint decision live in ``_draw``:
        # it compares against ``_last_size`` and only resets on a real change.
        with suppress(Exception):
            self._draw(force=True)

    def _mouse_key(self, key: str) -> None:
        """The wheel scrolls; a left click opens an OSC 8 link if one is there."""
        if self._swarm is not None:
            # The board is a full page; mouse hit-testing reads its own frame.
            self._swarm_mouse(key)
            return
        parts = key.split(":")
        action = parts[1] if len(parts) > 1 else ""
        if action == "move":
            # Button-motion while the divider is grabbed resizes the panel.
            if self._sidebar_drag and len(parts) >= 4:
                with suppress(Exception):
                    self._drag_sidebar_to(int(parts[2]))
            return
        if action == "release":
            self._sidebar_drag = False
            return
        if action in ("wheelup", "wheeldown"):
            step = SCROLL_STEP if action == "wheelup" else -SCROLL_STEP
            panel = self._terminal
            if panel is not None and len(parts) >= 4 and self._over_drawer(int(parts[3])):
                panel.scroll = max(0, min(panel.max_scroll(), panel.scroll - step))
                self.viewport.touch()
                self._draw()
                return
            self.viewport.scroll.by(step, *self._size())
            self._draw()
            return
        if action in ("left", "click") and len(parts) >= 4:
            with suppress(Exception):
                x, y = int(parts[2]), int(parts[3])
                if self._sidebar_divider_hit(x, y):
                    self._sidebar_drag = True
                    return
                self._sidebar_drag = False
                if self._click_panel(x, y):
                    return
                if 1 <= y <= len(self._frame):
                    uri = ansi.link_at(self._frame[y - 1], x - 1)
                    if uri == footer.JUMP_TO_LATEST_URI:
                        self.viewport.scroll.bottom()
                        self._draw()
                    elif uri:
                        self._open_link(uri)

    def _over_drawer(self, y: int) -> bool:
        rect = self._drawer_rect
        return rect is not None and rect[1] <= y - 1 < rect[1] + rect[3]

    def _click_panel(self, x: int, y: int) -> bool:
        """A click on the panel: fold a section, or open that terminal."""
        from ctx.code.jobs import REGISTRY

        panel_start = self._side_main + _RULE_GAP + sidebar.SIDEBAR_CHROME
        if not self._side_cols or (x - 1) < panel_start:
            return False
        row = y - 1
        if row == self._sidebar.tasks_header_row:
            self._sidebar.todos_open = not self._sidebar.todos_open
            self._save_folds()
            self._draw()
            return True
        if row == self._sidebar.jobs_header_row:
            self._sidebar.jobs_open = not self._sidebar.jobs_open
            self._save_folds()
            self._draw()
            return True
        if row == self._sidebar.stats_header_row:
            self._sidebar.stats_open = not self._sidebar.stats_open
            self._save_folds()
            self._draw()
            return True
        job_id = self._sidebar.job_hits.get(row)
        if job_id and REGISTRY.get(job_id) is not None:
            self._open_terminal(job_id)
            return True
        return False

    def _sidebar_divider_hit(self, x: int, y: int) -> bool:
        """True when ``(x, y)`` is the draggable divider between transcript and panel."""
        if not self._side_cols:
            return False
        row = y - 1
        if not 0 <= row < self._body_rows:
            return False
        # The rule is at 0-based column _side_main + _RULE_GAP; x is 1-based.
        # Grab only the rule cell (and one cell to its left, in the gap), so a
        # panel click just past the divider is not stolen by the resize handle.
        rule_col = self._side_main + _RULE_GAP
        return (x - 1) in (rule_col - 1, rule_col)

    def _drag_sidebar_to(self, x: int) -> None:
        """Resize the panel from a divider drag to 1-based column ``x``.

        The width is recorded here but *not* drawn: a redraw per motion event
        runs a full transcript re-wrap inside the stdin callback, so the input
        backs up and the drag feels laggy. The ticker paints the frame at its own
        cadence (raised while dragging), keeping input flowing so the edge tracks
        the pointer smoothly.
        """
        _rows, cols = _fit_size(self.term.size())
        main = max(1, (x - 1) - _RULE_GAP)
        width = cols - sidebar.SIDEBAR_CHROME - _RULE_GAP - main
        ceiling = cols - sidebar.SIDEBAR_CHROME - _RULE_GAP - _MIN_TRANSCRIPT_COLS
        width = max(sidebar.SIDEBAR_MIN_WIDTH, min(width, ceiling))
        if width == self._sidebar_width:
            return
        self._sidebar_width = width

    # -- the terminal drawer ---------------------------------------------

    def _open_terminal(self, job_id: str) -> None:
        from ctx.code.jobs import REGISTRY

        job = REGISTRY.get(job_id)
        if job is None:
            return
        if self._terminal is not None and self._terminal.job is job:
            self._terminal = None
        else:
            self._terminal = panels.TerminalPanel(job=job)
        self.viewport.touch()
        self._draw()

    def _close_terminal(self) -> None:
        self._terminal = None
        self._drawer_rect = None
        self.viewport.touch()
        self._draw()

    def _terminal_key(self, key: str) -> bool:
        """The drawer's keys. Anything else falls through to the composer."""
        panel = self._terminal
        if panel is None:
            return False
        if key in ("esc", "q", "enter", "left", "ctrl+w"):
            self._close_terminal()
            return True
        body_h = max(1, panel.height(self._body_rows) - 2)
        if key == "end":
            panel.scroll = panel.max_scroll()
            panel.follow = True
        elif key in ("up", "down", "pgup", "pgdn", "home"):
            # Reading back through the output stops the tail moving under the
            # eye; `end` is how you rejoin it.
            back = {"up": 1, "pgup": body_h, "home": panel.max_scroll()}.get(key, 0)
            step = {"down": 1, "pgdn": body_h}.get(key, 0)
            panel.follow = False
            panel.scroll = max(0, min(panel.max_scroll(), panel.first_line(body_h) - back + step))
        elif key in ("k", "ctrl+k", "ctrl+x"):
            self._kill_terminal()
            return True
        else:
            return False
        self.viewport.touch()
        self._draw()
        return True

    def _kill_terminal(self) -> None:
        """SIGTERM the group off the event loop, so the drawer keeps drawing."""
        import asyncio

        from ctx.code.jobs import REGISTRY

        panel = self._terminal
        if panel is None:
            return
        asyncio.get_event_loop().create_task(REGISTRY.kill(panel.job))
        self.viewport.touch()
        self._draw()

    @staticmethod
    def _open_link(uri: str) -> None:
        """Open a hyperlink off the event loop; a slow browser must not stall keys."""
        import threading

        from ctx.code.browser import open_url_detached

        def go() -> None:
            with suppress(Exception):
                open_url_detached(uri)

        threading.Thread(target=go, daemon=True).start()

    # -- the swarm board ---------------------------------------------------

    def _open_swarm(self) -> None:
        """Show the swarm board: the room this conversation is running."""
        from ctx.code.tui import swarm as swarm_page

        if self._swarm is None:
            self._swarm = swarm_page.SwarmBoard()
        self._refresh_swarm()
        self._menu = None
        self._prompt = None
        self._draw(force=True)

    def _close_swarm(self) -> None:
        if self._swarm is not None:
            self._swarm = None
            self._deny_pending_asks()
            self._draw(force=True)

    def _refresh_swarm(self) -> None:
        """Take a fresh snapshot of the live swarm, if this conversation has one."""
        from ctx.code.swarm import peek_engine
        from ctx.code.tui.swarm import snapshot_from_engine

        board = self._swarm
        if board is None:
            return
        engine = None
        with suppress(Exception):
            engine = peek_engine()
        if engine is not None:
            # Watching the board is opting in to reviewing what workers run. The
            # hook is re-installed every frame because a killed swarm takes its
            # engine with it and a new one gets a fresh object.
            engine.approval_hook = self._swarm_approval
        board.view = snapshot_from_engine(engine)
        board.now = time.monotonic()
        if board.follow:
            board.seen_head = board.view.head

    # -- worker permissions -------------------------------------------------

    async def _swarm_approval(self, member: Any, event: Any) -> Any:
        """A worker wants to run a tool while the board is up: ask the human.

        The hook is only installed while the board is open, so watching a swarm is
        what makes its workers wait on you; with the page closed they go back to
        approving themselves, which is the difference the page is worth.
        """
        from ctx.core import ApprovalResponse

        name = getattr(member, "name", "worker")
        label = str(getattr(event, "tool_name", "") or "tool")
        if label in self._swarm_allowed or self._swarm is None:
            return ApprovalResponse.APPROVE
        target = " ".join(str(getattr(event, "display", "") or "").split())
        self._swarm_asks.append((name, label, target, event))
        self._pump_swarm_asks()
        try:
            return await event.future
        except Exception:  # noqa: BLE001
            return ApprovalResponse.DENY

    def _pump_swarm_asks(self) -> None:
        """Show the oldest unanswered ask, if the page has room for one."""
        from ctx.code.tui.swarm import Ask

        board = self._swarm
        if board is None or board.ask is not None or not self._swarm_asks:
            return
        name, label, target, _event = self._swarm_asks[0]
        board.ask = Ask(member=name, label=label, target=target)
        self._draw()

    def _answer_swarm_ask(self, choice: str) -> None:
        """Resolve the ask on the page: approve, allow this tool for the swarm, deny."""
        from ctx.core import ApprovalResponse

        board = self._swarm
        if board is None or board.ask is None or not self._swarm_asks:
            return
        _name, label, _target, event = self._swarm_asks.pop(0)
        if choice == "allow":
            self._swarm_allowed.add(label)
        decision = ApprovalResponse.DENY if choice == "deny" else ApprovalResponse.APPROVE
        board.ask = None
        if event.future is not None and not event.future.done():
            event.future.set_result(decision)
        self._pump_swarm_asks()

    def _deny_pending_asks(self) -> None:
        """Leaving the board answers nothing, so the safe answer is no."""
        from ctx.core import ApprovalResponse

        for _name, _label, _target, event in self._swarm_asks:
            if event.future is not None and not event.future.done():
                event.future.set_result(ApprovalResponse.DENY)
        self._swarm_asks.clear()

    def _swarm_mouse(self, key: str) -> None:
        """GUI-style clicking on the board: members, channels, ask, wheel."""
        board = self._swarm
        if board is None:
            return
        result = board.handle_mouse(key, self._swarm_frame, self._swarm_cols)
        if result in ("approve", "allow", "deny"):
            self._answer_swarm_ask(result)
        self._draw(force=True)

    def _swarm_key(self, key: str) -> bool:
        """Route a key to the board. True when the board consumed it."""
        board = self._swarm
        if board is None:
            return False
        if key == "ctrl+c":
            return False  # the app keeps its own quit
        if key == "alt+s":
            self._close_swarm()
            return True
        action = board.key(key)
        if action == "close":
            self._close_swarm()
            return True
        if action in ("approve", "allow", "deny"):
            self._answer_swarm_ask(action)
            return True
        if action == "redraw":
            self._refresh_swarm()
            self._draw()
            return True
        return True

    def _draw_swarm(self, rows: int, cols: int) -> None:
        board = self._swarm
        if board is None:
            return
        self._refresh_swarm()
        frame = board.render(cols, rows)
        self._swarm_rows = rows
        self._swarm_frame = frame
        self._swarm_cols = cols
        payload = self.painter.paint(frame, cols, None)
        if payload:
            self.term.write(payload)

    def _handle_key(self, key: str) -> None:
        if self._exiting:
            return
        if key.startswith("mouse:"):
            self._mouse_key(key)
            return
        if self._terminal is not None and self._terminal_key(key):
            return
        if self._swarm is not None and self._swarm_key(key):
            return
        if self._menu is not None:
            self._menu_key(key)
            return
        if self._approval is not None:
            self._approval_key(key)
            return
        if self._ask is not None and self._ask_key(key):
            return
        # The user is here: the idle recap is for when they are not.
        self._idle_since = None
        if self._searching:
            self._search_key(key)
            return
        if key == "ctrl+f" and self._prompt is None:
            self._open_search()
            return
        if (
            self.viewport.search
            and self._prompt is None
            and not self._input
            and key in ("n", "N", "ctrl+n", "ctrl+p")
        ):
            step = 1 if key in ("n", "ctrl+n") else -1
            self.viewport.search_next(step, *self._size())
            self._draw()
            return
        if key == "left" and not self._input and self._prompt is None:
            # ``left`` at the start of an empty composer is not a cursor move, so
            # it opens the room -- the same key the demo board uses.
            self._open_swarm()
            return
        if key == "alt+s":
            self._open_swarm()
            return
        if key == "tab" and not self._input:
            self._toggle_thinking_level(1)
            return
        if key == "shift+tab" and not self._input:
            self._toggle_permission_mode(1)
            return

        if key == "esc" and self._prompt is not None:
            self._prompt = None
            self._input = ""
            self._cursor = 0
            return
        if key == "esc":
            if self._is_running:
                self._interrupt()
            elif self._input:
                self._input = ""
                self._cursor = 0
            elif self._recap is not None:
                self._dismiss_recap()
            self._last_ctrl_c = 0.0
            return
        if key == "ctrl+c":
            now = time.monotonic()
            if self._is_running:
                self._interrupt()
                self._last_ctrl_c = 0.0
            elif self._input:
                self._input = ""
                self._cursor = 0
                self._last_ctrl_c = 0.0
            elif now - self._last_ctrl_c < 2.0:
                self._exiting = True
            else:
                self._last_ctrl_c = now
            return
        if key == "ctrl+d":
            if not self._input:
                self._exiting = True
            return
        if key == "ctrl+o":
            blocks.set_expanded(not blocks.expanded())
            self.viewport.touch()
            return
        # ``shift+pageup``/``ctrl+pageup`` mean the same thing in every
        # terminal that sends them; only the bare key is guaranteed to exist.
        base_key = key.rsplit("+", 1)[-1]
        if base_key in ("pageup", "pagedown") or key in ("ctrl+up", "ctrl+down"):
            step = -1 if base_key == "pageup" or key == "ctrl+up" else 1
            # A composer taller than its window takes the page keys first.
            if not self._page_input(step):
                if step < 0:
                    self.viewport.scroll.page.up(*self._size())
                else:
                    self.viewport.scroll.page.down(*self._size())
            return
        if key in ("end", "ctrl+end", "shift+end"):
            self.viewport.scroll.bottom()
            return
        if key == "enter":
            self._submit()
            return
        if key == "alt+enter":
            # Mid-turn, alt+enter steers the running turn; otherwise it is a
            # newline in the composer.
            if self._is_running and self._input.strip():
                self._steer_current()
                return
            self._insert("\n")
            return
        if key == "backspace":
            self._backspace()
            return
        if key == "delete":
            self._delete()
            return
        if key == "left":
            self._cursor = max(0, self._cursor - 1)
            return
        if key == "right":
            self._cursor = min(len(self._input), self._cursor + 1)
            return
        if key == "home" or key == "ctrl+a":
            self._cursor = 0
            return
        if key == "ctrl+e":
            self._cursor = len(self._input)
            return
        if key == "ctrl+u":
            # Kill to the start of the line, like readline.
            self._input = self._input[self._cursor :]
            self._cursor = 0
            self._refresh_slash_menu()
            self._refresh_atpath_menu()
            return
        if key == "ctrl+k":
            self._input = self._input[: self._cursor]
            self._refresh_slash_menu()
            self._refresh_atpath_menu()
            return
        if key == "ctrl+w":
            start = self._word_start()
            self._kill(self._input[start : self._cursor])
            self._input = self._input[:start] + self._input[self._cursor :]
            self._cursor = start
            self._after_edit()
            return
        if key in ("alt+d", "ctrl+delete"):
            end = self._word_end()
            self._undo_push()
            self._kill(self._input[self._cursor : end])
            self._input = self._input[: self._cursor] + self._input[end:]
            self._after_edit()
            return
        if key in ("ctrl+left", "alt+b"):
            self._cursor = self._word_start()
            return
        if key in ("ctrl+right", "alt+f"):
            self._cursor = self._word_end()
            return
        if key == "alt+q":
            # Expand the queued-prompt summary to read what is waiting.
            if self._pending_queue:
                self._queue_open = not self._queue_open
                self.viewport.touch()
            return
        if key == "ctrl+g":
            fold = not (
                self._sidebar.todos_open or self._sidebar.jobs_open or self._sidebar.stats_open
            )
            self._sidebar.todos_open = fold
            self._sidebar.jobs_open = fold
            self._sidebar.stats_open = fold
            self._save_folds()
            return
        if key == "alt+t":
            # Fully close or open the panel for the rest of the session; the
            # per-section folds (ctrl+g) are left as they were. This is the only
            # thing that closes the panel -- it never closes itself.
            self._sidebar_hidden = not self._sidebar_hidden
            self._show_sidebar = not self._sidebar_hidden
            self.viewport.touch()
            return
        if key == "ctrl+y":
            if self._kill_ring:
                self._undo_push()
                self._insert(self._kill_ring)
            return
        if key == "alt+y":
            self._cycle_attachments()
            return
        if key == "ctrl+z":
            self._undo_pop()
            return
        if key == "ctrl+v":
            self._paste_image()
            return
        if key == "ctrl+x":
            self._drop_attachment()
            return
        if key == "ctrl+r":
            self._open_history_search()
            return
        if key == "up":
            # Inside a multi-line prompt the arrows move between its lines; the
            # prompt history sits one row above the first line and one below the
            # last, so a half-written message is never replaced mid-way.
            if self._move_input_line(-1):
                return
            if self._input:
                self._history_move(-1)
            elif self._is_running and self._pending_queue:
                self._recall_queued()
            else:
                # A line at a time, like the wheel: paging the whole screen on
                # an arrow key is what made reading back during a run feel like
                # a series of shoves. pgup still pages.
                self.viewport.scroll.by(SCROLL_STEP, *self._size())
                self._draw()
            return
        if key == "down":
            if self._move_input_line(1):
                return
            if self._history_idx is not None:
                self._history_move(1)
            else:
                self.viewport.scroll.by(-SCROLL_STEP, *self._size())
                self._draw()
            return
        if key == "tab":
            self._complete()
            return
        if key.startswith("paste:"):
            self._insert(key[6:].replace("\r\n", "\n").replace("\r", "\n"))
            return
        if key.startswith("alt+") and len(key) > 4:
            self._insert(key[4:])
            return
        if len(key) == 1 and ord(key) >= 32:
            self._insert(key)
            self._refresh_slash_menu()
            self._refresh_atpath_menu()

    # -- transcript search ------------------------------------------------

    def _open_search(self) -> None:
        self._searching = True
        self._search_cursor = len(self._search)
        if self.viewport.search_matches:
            self.viewport.search_next(0, *self._size())

    def _set_search(self, text: str, cursor: int | None = None) -> None:
        self._search = text
        self._search_cursor = len(text) if cursor is None else max(0, min(len(text), cursor))
        cols, _ = self._size()
        self.viewport.set_search(text, cols)
        self._draw()

    def _search_key(self, key: str) -> None:
        if key in ("esc", "ctrl+f"):
            self._searching = False
            self._draw()
            return
        if key == "enter":
            if self.viewport.search_matches:
                self.viewport.search_next(0, *self._size())
            self._searching = False
            self._draw()
            return
        if key in ("ctrl+n", "ctrl+p"):
            step = 1 if key == "ctrl+n" else -1
            self.viewport.search_next(step, *self._size())
            self._draw()
            return
        if key in ("ctrl+end", "shift+end"):
            self.viewport.scroll.bottom()
            self._draw()
            return
        if key in ("pageup", "pagedown", "ctrl+up", "ctrl+down"):
            if key in ("pageup", "ctrl+up"):
                self.viewport.scroll.page.up(*self._size())
            else:
                self.viewport.scroll.page.down(*self._size())
            self._draw()
            return
        text, cursor = self._search, self._search_cursor
        if key in ("left", "ctrl+b"):
            self._search_cursor = max(0, cursor - 1)
            return
        if key == "right":
            self._search_cursor = min(len(text), cursor + 1)
            return
        if key in ("home", "ctrl+a"):
            self._search_cursor = 0
            return
        if key in ("end", "ctrl+e"):
            self._search_cursor = len(text)
            return
        if key == "backspace" and cursor:
            self._set_search(text[: cursor - 1] + text[cursor:], cursor - 1)
            return
        if key == "delete" and cursor < len(text):
            self._set_search(text[:cursor] + text[cursor + 1 :], cursor)
            return
        if key == "ctrl+u":
            self._set_search(text[cursor:], 0)
            return
        if key == "ctrl+k":
            self._set_search(text[:cursor], cursor)
            return
        if key.startswith("paste:"):
            inserted = key[6:].replace("\r\n", "\n").replace("\r", "\n")
            self._set_search(text[:cursor] + inserted + text[cursor:], cursor + len(inserted))
            return
        if len(key) == 1 and ord(key) >= 32:
            self._set_search(text[:cursor] + key + text[cursor:], cursor + 1)

    def _size(self) -> tuple[int, int]:
        """The scrolling area: the transcript's columns and its rows.

        The transcript is drawn to the left of the sidebar's rule, so a width
        taken from the terminal alone is a width no frame ever uses. Scrolling
        at that width re-wrapped every block, and the reflow delta was then
        read as content growth -- one wheel notch could move the window dozens
        of rows. The width of the last painted frame is the only one whose rows
        are already built, so that is the width to scroll in.

        The footer's height changes with the composer, menus and the approval
        panel, so a scroll bound taken from the terminal height alone lets the
        window drift past the top of the transcript and hide its first rows.
        """
        rows, cols = self.term.size()
        return self._side_main or cols, self._body_rows or max(1, rows - 1)

    # -- composer editing ------------------------------------------------

    def _insert(self, text: str) -> None:
        self._undo_push()
        self._input = self._input[: self._cursor] + text + self._input[self._cursor :]
        self._cursor += len(text)
        self._history_idx = None

    def _backspace(self) -> None:
        if self._cursor > 0:
            self._undo_push()
            self._input = self._input[: self._cursor - 1] + self._input[self._cursor :]
            self._cursor -= 1
        self._refresh_slash_menu()

    def _delete(self) -> None:
        if self._cursor < len(self._input):
            self._undo_push()
            self._input = self._input[: self._cursor] + self._input[self._cursor + 1 :]
        self._refresh_slash_menu()

    def _input_window(self) -> tuple[int, int, int] | None:
        """``(first row, visible rows, total rows)`` when the composer overflows."""
        _, cols = self.term.size()
        total, _, follow = caret_window(self._input, self._cursor, cols, MAX_INPUT_LINES)
        if total <= MAX_INPUT_LINES:
            return None
        pinned = self._input_scroll
        first = pinned[0] if pinned is not None and pinned[1] == self._cursor else follow
        first = max(0, min(first, total - MAX_INPUT_LINES))
        return first, MAX_INPUT_LINES, total

    def _move_input_line(self, delta: int) -> bool:
        """Move the caret a visual line inside the composer.

        Returns ``False`` at the first or last line, where the arrow keys go
        back to meaning history and transcript scrolling.
        """
        if "\n" not in self._input:
            return False
        _, cols = self.term.size()
        rows = wrap_input(self._input, cols)
        row, col = caret_visual(self._input, self._cursor, cols)
        target = row + delta
        if target < 0 or target >= len(rows):
            return False
        start, end = rows[target]
        self._cursor = start + min(col, end - start)
        self._input_scroll = None
        return True

    def _page_input(self, direction: int) -> bool:
        """Page the composer when it holds more lines than it shows.

        Returns ``False`` when it fits, so the page keys fall through to the
        transcript and keep their usual meaning.
        """
        rows, cols = self.term.size()
        del rows
        total, _, follow = caret_window(self._input, self._cursor, cols, MAX_INPUT_LINES)
        visible = max(1, min(MAX_INPUT_LINES, total))
        if total <= visible:
            return False
        pinned = self._input_scroll
        first = pinned[0] if pinned is not None and pinned[1] == self._cursor else follow
        step = max(1, visible - 1)
        last = total - visible
        self._input_scroll = (max(0, min(last, first + direction * step)), self._cursor)
        return True

    def _recall_queued(self) -> None:
        """up on an empty composer takes back the last queued prompt.

        A prompt typed mid-turn is only visible as a count, so without this the
        only way to fix a typo is to wait for the turn to end.
        """
        if not self._pending_queue:
            return
        prompt = self._pending_queue.pop()
        self._input = prompt
        self._cursor = len(prompt)
        self._history_idx = None
        remaining = len(self._pending_queue)
        self._notice(
            "took back the queued prompt"
            if not remaining
            else f"took back the queued prompt · {remaining} still queued"
        )

    def _history_move(self, delta: int) -> None:
        if not self._history:
            return
        if self._history_idx is None:
            if delta > 0:
                return
            self._history_draft = self._input
            self._history_idx = len(self._history) - 1
        else:
            new = self._history_idx + delta
            if new >= len(self._history):
                self._history_idx = None
                self._input = self._history_draft
                self._cursor = len(self._input)
                return
            self._history_idx = max(0, new)
        self._input = self._history[self._history_idx]
        self._cursor = len(self._input)

    # -- composer helpers ------------------------------------------------

    def _word_start(self) -> int:
        """Where the word before the caret begins, as ctrl+left and ctrl+w move."""
        index = self._cursor
        while index > 0 and self._input[index - 1].isspace():
            index -= 1
        while index > 0 and not self._input[index - 1].isspace():
            index -= 1
        return index

    def _word_end(self) -> int:
        """Where the word after the caret ends, as ctrl+right and alt+d move."""
        index = self._cursor
        while index < len(self._input) and self._input[index].isspace():
            index += 1
        while index < len(self._input) and not self._input[index].isspace():
            index += 1
        return index

    def _kill(self, text: str) -> None:
        """Keep killed text for ctrl+y, the way readline does."""
        self._kill_ring = text

    def _undo_push(self) -> None:
        """Remember the composer before an edit, for ctrl+z."""
        state = (self._input, self._cursor)
        if self._undo_stack and self._undo_stack[-1] == state:
            return
        self._undo_stack.append(state)
        if len(self._undo_stack) > 200:
            del self._undo_stack[:100]

    def _undo_pop(self) -> None:
        if not self._undo_stack:
            return
        self._input, self._cursor = self._undo_stack.pop()
        self._history_idx = None
        self._after_edit()

    def _after_edit(self) -> None:
        """Re-derive the pickers after the composer changed."""
        self._history_idx = None
        self._refresh_slash_menu()
        self._refresh_atpath_menu()

    def _paste_image(self) -> None:
        """ctrl+v: attach the clipboard's image, or paste its text."""
        image = attach.from_clipboard()
        if image is None:
            text = attach.clipboard_text()
            if text:
                self._insert(text.replace("\r\n", "\n").replace("\r", "\n"))
                self._after_edit()
                return
            self._notice("clipboard is empty", tone="warning")
            return
        self._attachments.append(image)
        self._activity = f"attached {image.label}"
        self.viewport.touch()

    def _drop_attachment(self) -> None:
        if not self._attachments:
            return
        gone = self._attachments.pop()
        self._activity = f"dropped {gone.label}"
        self.viewport.touch()

    def _cycle_attachments(self) -> None:
        """Say what is attached, since a chip can hide behind a long prompt."""
        if not self._attachments:
            return
        self._notice(attach.describe(self._attachments))

    def _open_history_search(self) -> None:
        """ctrl+r: recall an earlier prompt, filtered as you type."""
        if not self._history:
            self._notice("no prompt history yet")
            return
        items = [
            footer.MenuItem(label=text.split("\n")[0], value=text)
            for text in reversed(self._history)
        ]
        self._menu = {
            "kind": "history",
            "items": items,
            "selected": 0,
            "noun": "History",
            "type_hint": True,
            "filterable": True,
            "variants": footer.HISTORY_HINT_VARIANTS,
            "on_select": self._use_history_item,
        }

    def _use_history_item(self, item: footer.MenuItem) -> None:
        self._undo_push()
        self._input = item.value or item.label
        self._cursor = len(self._input)
        self._after_edit()

    def _refresh_slash_menu(self) -> None:
        # A text prompt owns the composer; typing / there is not a command.
        # Neither is it one while a question is waiting: the composer holds the
        # answer, so a slash must stay a slash.
        if self._prompt is not None or self._ask is not None:
            return
        text = self._input
        if not text.startswith("/") or " " in text:
            if self._menu is not None and self._menu["kind"] == "slash":
                self._menu = None
            return
        prefix = text[1:].lower()
        commands, skills = self._slash_matches(prefix)
        items = commands + skills
        if not items:
            self._menu = None
            return
        current = self._menu.get("selected", 0) if self._menu else 0
        self._menu = {
            "kind": "slash",
            "items": items,
            "selected": min(current, len(items) - 1),
            "noun": "Commands" if len(commands) == len(items) else "Results",
            "type_hint": text == "/",
            "variants": footer.MENU_HINT_VARIANTS,
        }

    def _refresh_atpath_menu(self) -> None:
        # Don't clobber an active slash menu, and don't open one over a question
        # that is waiting for an answer.
        if self._ask is not None:
            return
        if self._menu is not None and self._menu.get("kind") == "slash":
            return
        parsed = parse_at(self._input, self._cursor)
        if parsed is None:
            if self._menu is not None and self._menu.get("kind") == "atpath":
                self._menu = None
            return
        _at_offset, _replace_end, query = parsed
        items = [
            footer.MenuItem(
                label=candidate,
                metadata="dir" if os.path.isdir(os.path.join(self.cwd, candidate)) else "file",
            )
            for candidate in list_candidates(self.cwd, query)
        ]
        if not items:
            if self._menu is not None and self._menu.get("kind") == "atpath":
                self._menu = None
            return
        current = (
            self._menu.get("selected", 0)
            if (self._menu and self._menu.get("kind") == "atpath")
            else 0
        )
        self._menu = {
            "kind": "atpath",
            "items": items,
            "selected": min(current, len(items) - 1),
            "noun": "Files",
            "type_hint": False,
            "variants": footer.MENU_HINT_VARIANTS,
            "at_offset": _at_offset,
            "replace_end": _replace_end,
            "query": query,
        }

    def _slash_matches(self, prefix: str) -> tuple[list[footer.MenuItem], list[footer.MenuItem]]:
        """Commands and skills that match ``prefix``, ranked like vx.

        vx puts name matches above prose matches: prefix, then substring, then
        subsequence, and only then anything found in a skill's description,
        source or path. Commands and skills share the one ranked list.
        """
        ranked: list[tuple[int, int, int, footer.MenuItem]] = []
        # The command table lives in ctx.code.commands, which is imported lazily.
        from ctx.code.commands import SLASH_COMMANDS

        for order, (name, description, category) in enumerate(SLASH_COMMANDS):
            stem = name[1:].lower()
            rank = _name_rank(prefix, stem)
            if rank is None:
                rank = 5 if prefix in description.lower() else None
            if rank is None:
                continue
            ranked.append((rank, 0, order, footer.MenuItem(name, description, category)))

        context = getattr(self.runtime, "context", None) if self.runtime else None
        skills = sorted(
            getattr(context, "skills", None) or [], key=lambda sk: getattr(sk, "name", "").lower()
        )
        for order, skill in enumerate(skills):
            name = getattr(skill, "name", "")
            if not name:
                continue
            description = getattr(skill, "description", "") or ""
            path = getattr(skill, "path", "") or ""
            source = _skill_source(path, self.cwd)
            rank = _name_rank(prefix, name.lower())
            if rank is None:
                prose = f"{description}\n{source}\n{path}".lower()
                rank = 4 if prefix in prose else None
            if rank is None:
                continue
            label = f"/{name}" if getattr(skill, "register_cmd", False) else name
            ranked.append((rank, 1, order, footer.MenuItem(label, description, source)))

        ranked.sort(key=lambda row: (row[0], row[1], row[2]))
        items = [row[3] for row in ranked]
        command_count = sum(1 for row in ranked if row[1] == 0)
        return items[:command_count], items[command_count:]

    def _complete(self) -> None:
        if self._menu is None:
            return
        item = self._menu["items"][self._menu["selected"]]
        if self._menu["kind"] == "slash":
            self._input = item.label + " "
            self._cursor = len(self._input)
            self._menu = None
        elif self._menu["kind"] == "atpath":
            m = self._menu
            at_offset = m["at_offset"]
            replace_end = m["replace_end"]
            chosen = item.label
            self._input = self._input[:at_offset] + "@" + chosen + " " + self._input[replace_end:]
            self._cursor = at_offset + 1 + len(chosen) + 1
            self._menu = None

    def _menu_view(self) -> list[footer.MenuItem]:
        """The rows the picker currently shows: filtered when it is filterable."""
        menu = self._menu
        if menu is None:
            return []
        items: list[footer.MenuItem] = menu["items"]
        query = str(menu.get("query") or "").strip()
        if not query or not menu.get("filterable"):
            return items
        # ctx's fuzzy matcher scores subsequence hits and word starts, so a
        # picker finds "/cmpct" or "ssion" the way a reader types them.
        with suppress(Exception):
            from ctx.term.fuzzy import fuzzy_filter

            return fuzzy_filter(items, query, lambda item: f"{item.label} {item.detail}")
        needle = query.lower()
        return [
            item
            for item in items
            if needle in f"{item.label} {item.detail} {item.metadata}".lower()
        ]

    def _menu_key(self, key: str) -> None:
        menu = self._menu
        if menu is None:
            return
        kind = menu.get("kind")
        if key in ("esc", "ctrl+c"):
            if kind == "slash":
                self._input = ""
                self._cursor = 0
            self._menu = None
            return
        if kind == "model" and key == "tab":
            # The model picker has no tab action; without this tab would close
            # the menu and fall through to the composer's thinking-level cycle.
            return
        if kind == "permissions":
            if key == "up":
                self._permissions_panel_scroll = max(0, self._permissions_panel_scroll - 1)
            elif key == "down":
                self._permissions_panel_scroll += 1
            elif key == "ctrl+o":
                blocks.set_expanded(not blocks.expanded())
                self.viewport.touch()
            return
        if key == "up":
            menu["selected"] = (menu["selected"] - 1) % max(1, len(self._menu_view()))
            return
        if key == "down":
            menu["selected"] = (menu["selected"] + 1) % max(1, len(self._menu_view()))
            return
        if kind == "slash" and key == "tab":
            self._complete()
            return
        if kind == "atpath" and key == "tab":
            self._menu_choose()
            return
        if kind == "mode":
            # Mode picker has its own navigation
            if key in ("enter", "right"):
                self._menu_choose_mode()
                return
            if key == "up":
                view = menu.get("view")
                if view:
                    menu["selected"] = (menu["selected"] - 1) % len(view.modes)
                return
            if key == "down":
                view = menu.get("view")
                if view:
                    menu["selected"] = (menu["selected"] + 1) % len(view.modes)
                return
            if key == "ctrl+o":
                blocks.set_expanded(not blocks.expanded())
                self.viewport.touch()
            return
        # prime-agent's effort cycling: ←/→ adjust the highlighted model's
        # pending thinking level. When the model has no cyclable levels the
        # key falls through — right still confirms, left closes as usual.
        if (
            kind == "model"
            and key in ("left", "right", "ctrl+b", "ctrl+f")
            and self._model_effort_key(1 if key in ("right", "ctrl+f") else -1)
        ):
            return
        if key in ("enter", "right"):
            self._menu_choose()
            return
        if kind == "atpath":
            # The @ token lives in the composer, so typing keeps editing it and
            # the file picker follows the text.
            if key.startswith("paste:"):
                self._insert(key[6:])
            elif key == "backspace":
                self._backspace()
            elif key == "left" or key == "right":
                key = "right"
            elif len(key) == 1 and ord(key) >= 32:
                self._insert(key)
            else:
                self._menu = None
                self._handle_key(key)
                return
            self._refresh_atpath_menu()
            return
        if key == "backspace":
            if kind == "slash":
                self._backspace()
                self._refresh_slash_menu()
                self._refresh_atpath_menu()
                return
            if menu.get("filterable"):
                menu["query"] = str(menu.get("query") or "")[:-1]
                menu["selected"] = 0
                return
            return
        if kind == "slash":
            if key.startswith("paste:"):
                self._insert(key[6:])
            elif len(key) == 1 and ord(key) >= 32:
                self._insert(key)
            elif key == "ctrl+o":
                blocks.set_expanded(not blocks.expanded())
                self.viewport.touch()
                return
            # The menu follows the text, including the space that ends it.
            self._refresh_slash_menu()
            self._refresh_atpath_menu()
            return
        if menu.get("filterable") and (len(key) == 1 and ord(key) >= 32):
            menu["query"] = str(menu.get("query") or "") + key
            menu["selected"] = 0
            return
        # Anything else closes a non-filterable picker and types as usual.
        self._menu = None
        self._handle_key(key)

    def _menu_choose(self) -> None:
        menu = self._menu
        if menu is None:
            return
        view = self._menu_view()
        if not view:
            self._menu = None
            return
        item = view[max(0, min(int(menu["selected"]), len(view) - 1))]
        on_select = menu.get("on_select")
        kind = menu.get("kind")
        if kind == "model":
            # Pending ←/→ effort edits must survive the menu closing; the pick
            # callback reads this before applying the switch.
            self._pending_model_effort = (menu.get("efforts") or {}).get(item.value or "")
        self._menu = None
        if on_select is not None:
            on_select(item)
            return
        if kind in ("slash", "help"):
            if item.label.startswith("/"):
                self._input = item.label
                self._cursor = len(self._input)
                self._submit()
            else:
                # A skill completes as a plain name, as vx inserts it.
                self._input = ""
                self._cursor = 0
                self._insert(item.label + " ")
            return
        if kind == "atpath":
            at_offset = int(menu.get("at_offset") or 0)
            replace_end = int(menu.get("replace_end") or 0)
            chosen = item.label
            token = f'@"{chosen}"' if " " in chosen else f"@{chosen}"
            before = self._input[:at_offset]
            after = self._input[replace_end:].lstrip()
            self._input = f"{before}{token} {after}"
            self._cursor = len(before) + len(token) + 1

    def _toggle_thinking_level(self, step: int) -> None:
        """Cycle thinking levels: none → minimal → low → medium → high → none ..."""
        rt = self.runtime
        if rt is None:
            return
        try:
            levels = list(rt.effective_thinking_levels)
        except Exception:  # noqa: BLE001
            return
        if not levels:
            return
        current = rt.thinking_level or ""
        idx = levels.index(current) if current in levels else 0
        new_idx = (idx + step) % len(levels)
        new_level = levels[new_idx]
        rt.set_thinking_level(new_level)

    def _toggle_permission_mode(self, step: int) -> None:
        order = [spec.id for spec in BUILTIN_MODES]
        old_mode = self._permission_runtime.mode
        index = order.index(old_mode) if old_mode in order else 0
        new_mode = order[(index + step) % len(order)]
        self._permission_runtime.set_mode(new_mode)
        from ctx.code.commands.settings import _sync_mode_to_config

        _sync_mode_to_config(new_mode)

    def open_permissions_panel(self) -> None:
        mode = next(
            (spec for spec in BUILTIN_MODES if spec.id == self._permission_runtime.mode), None
        )
        self._menu = {
            "kind": "permissions",
            "selected": 0,
            "filterable": False,
            "view": footer.PermissionsView(
                mode_name=mode.name if mode else self._permission_runtime.mode,
                description=mode.description if mode else "",
                grants=[
                    f"{grant.tool_name} {grant.target_path}"
                    for grant in self._permission_runtime.grants
                ],
                rules=[],
            ),
        }
        self._permissions_panel_scroll = 0
        self._draw()

    def _menu_choose_mode(self) -> None:
        """Handle selecting a mode from the mode picker."""
        menu = self._menu
        if menu is None:
            return
        view = menu.get("view")
        perm_runtime = menu.get("perm_runtime")
        if view is None or perm_runtime is None:
            self._menu = None
            return
        selected_idx = max(0, min(menu["selected"], len(view.modes) - 1))
        mode_item = view.modes[selected_idx]
        mode_id = mode_item.value or mode_item.label
        # Normalize label to mode id
        label_map = {"Ask": "ask", "Auto": "auto"}
        mode_id = label_map.get(mode_id, mode_id.lower())
        perm_runtime.set_mode(mode_id)
        self._menu = None
        from ctx.code.commands.settings import _sync_mode_to_config

        _sync_mode_to_config(mode_id)

    # -- submit ----------------------------------------------------------

    def _submit(self) -> None:
        # A new prompt is new work; the note about the last one is not part of it.
        self._dismiss_recap()
        self._sync_sidebar()
        if self._prompt is not None:
            prompt = self._prompt
            self._prompt = None
            raw = self._input
            self._input = ""
            self._cursor = 0
            callback = prompt.get("callback")
            if callback is not None:
                callback(raw)
            return
        text = self._input.strip()
        # An image named with @ rides along even when it was never pasted.
        for path in attach.image_paths_in(text, self.cwd):
            if all(a.name != os.path.basename(path) for a in self._attachments):
                found = attach.from_path(path, self.cwd)
                if found is not None:
                    self._attachments.append(found)
        images = [a.content() for a in self._attachments]
        attached = attach.describe(self._attachments)
        self._input = ""
        self._cursor = 0
        self._menu = None
        self._attachments = []
        self._undo_stack.clear()
        if not text:
            return
        self._history = prompt_history.append(text, self._history)
        self._input_scroll = None
        self._history_idx = None
        if text.startswith("/"):
            # vx never echoes a command as a prompt; it acts on it.
            self._handle_slash(text)
            return
        if text.startswith("!"):
            self._handle_shell(text)
            return
        self._break_group()
        # Sending a prompt means "show me the answer", so jump to the tail.
        self.viewport.scroll.bottom()
        self.viewport.add(blocks.UserTurn(text=text, attachments=attached))
        from ctx.code.cli import trace

        trace("prompt submitted")
        self._enqueue_or_run(expand_paths(text, self.cwd), images=images)

    # ==================================================================
    # slash commands & shell
    # ==================================================================

    def _handle_slash(self, text: str) -> bool:
        """Slash commands live in ``ctx.code.commands``; this is the entry point.

        Importing that package pulls ctx's config, provider catalog and aiohttp
        (~600 ms here), so it happens on the first ``/`` and not at boot. The
        mixin's methods are copied onto the class once, after which dispatch is
        plain attribute lookup.
        """
        from ctx.code.commands import CommandsMixin

        _graft_commands(type(self), CommandsMixin)
        return CommandsMixin.handle_slash(self, text)

    async def _compact(self) -> None:
        rt = self.runtime
        if rt is None:
            return
        try:
            await rt.compact_now()
            self._notice("context compacted")
        except Exception as e:  # noqa: BLE001
            self._notice(f"compact failed: {e}", tone="error")

    def _handle_shell(self, text: str) -> None:
        send_to_llm = text.startswith("!!")
        command = (text[2:] if send_to_llm else text[1:]).strip()
        if not command:
            return
        block = blocks.ShellRun(command=command, send_to_llm=send_to_llm)
        self._break_group()
        self.viewport.add(block)
        self._is_running = True
        self._run_label = "running command"
        self._run_started = time.monotonic()
        asyncio.get_running_loop().create_task(self._run_shell(block, command, send_to_llm))

    async def _run_shell(self, block: blocks.ShellRun, command: str, send_to_llm: bool) -> None:
        from ctx.agent.tools import get_tool

        bash = get_tool("bash")
        if bash is None:
            block.output = "no bash tool registered"
            block.success = False
            block.done = True
            self._is_running = False
            return
        cancel = asyncio.Event()
        self._cancel_event = cancel
        try:
            params = bash.params(command=command)
            result = await bash.execute(params, cancel_event=cancel)
            block.output = getattr(result, "result", "") or ""
            block.success = bool(getattr(result, "success", True))
            session = self.runtime.session if self.runtime else None
            if session is not None:
                with suppress(Exception):
                    session.append_custom_message(
                        "shell_command",
                        f"{'!!' if send_to_llm else '!'}{command}",
                        details={
                            "command": command,
                            "output": block.output,
                            "success": block.success,
                        },
                    )
            block.done = True
            if send_to_llm and block.output and not cancel.is_set():
                self._enqueue_or_run(
                    "Shell command output:\n\n```\n"
                    + block.output
                    + "\n```\n\nWhat would you like me to do with this?"
                )
        except Exception as e:  # noqa: BLE001
            block.output = f"error: {e}"
            block.success = False
            block.done = True
        finally:
            self._is_running = False
            self._cancel_event = None

    # ==================================================================
    # agent runs
    # ==================================================================

    def _enqueue_or_run(self, prompt: str, images: list[Any] | None = None) -> None:
        if self._is_running:
            self._pending_queue.append(prompt)
            self._notice(f"queued · {len(self._pending_queue)} pending")
            return
        self._is_running = True
        self._run_label = "working"
        self._run_started = time.monotonic()
        self._cancel_event = asyncio.Event()
        self._live_assistant = None
        self._live_thinking = None
        self._thinking_started = None
        agent = self.runtime.prepare_for_run() if self.runtime else None
        if agent is None:
            self._notice("agent not initialized", tone="error")
            self._is_running = False
            return
        # Reuse one hook per run; prepare_for_run may return the same Agent.
        from ctx.code.hook import VxPermissionHook

        agent._hooks[:] = [hook for hook in agent._hooks if not isinstance(hook, VxPermissionHook)]
        agent._hooks.append(VxPermissionHook(self._permission_runtime))
        # Sync vx's permission mode to ctx config so check_permission() respects it
        try:
            from ctx.core.config import config as ctx_config

            perms = getattr(ctx_config, "permissions", None)
            if perms is not None:
                mode_map = {"ask": "prompt", "auto": "auto"}
                perms.mode = mode_map.get(self._permission_runtime.mode, "prompt")
        except Exception:  # noqa: BLE001
            logging.getLogger(__name__).debug("permission mode sync failed", exc_info=True)
        asyncio.get_running_loop().create_task(self._run_agent(agent, prompt, images))

    def _queue_rows(self, cols: int) -> list[str]:
        """The queued-prompt summary above the composer: one line, or the list."""
        t = theme.current()
        n = len(self._pending_queue)
        if not self._queue_open:
            return [ansi.clip(f"{t.dim_style}\u25b8 {n} queued (alt+q to view){ansi.RESET}", cols)]
        rows = [ansi.clip(f"{t.dim_style}\u25be {n} queued (alt+q to hide){ansi.RESET}", cols)]
        for index, prompt in enumerate(self._pending_queue, 1):
            first = prompt.strip().splitlines()[0] if prompt.strip() else ""
            rows.append(ansi.clip(f"{t.dim_style}  {index}  {first}{ansi.RESET}", cols))
        return rows

    def _steer_hint(self, cols: int) -> str:
        """What the composer will do mid-turn: steer this turn or queue after."""
        t = theme.current()
        hint = "\u2937 alt+\u21b5 steer \u00b7 \u21b5 queue \u00b7 esc interrupt"
        return ansi.clip(f"{t.dim_style}{hint}{ansi.RESET}", cols)

    def _steer_current(self) -> None:
        """Send the composer text into the running turn before its next model call."""
        text = self._input.strip()
        if not text:
            return
        self._input = ""
        self._cursor = 0
        self._undo_stack.clear()
        self._input_scroll = None
        agent = self._live_agent
        if agent is not None and hasattr(agent, "steer"):
            try:
                agent.steer(text)
            except Exception:  # noqa: BLE001
                logging.getLogger(__name__).debug("steer failed", exc_info=True)
            self._notice(text if len(text) <= 60 else f"{text[:57]}\u2026", topic="steer")
            self.viewport.touch()
            return
        # No live agent to steer: fall back to queueing for after the turn.
        self._pending_queue.append(expand_paths(text, self.cwd))
        self._notice(f"queued \u00b7 {len(self._pending_queue)} pending")

    async def _run_agent(self, agent: Any, prompt: str, images: list[Any] | None = None) -> None:
        from ctx.code.cli import trace

        trace("turn task started")
        self._interrupt_noticed = False
        self._live_agent = agent
        pump = asyncio.get_running_loop().create_task(self._pump_notices(agent))
        try:
            async for event in agent.run(
                prompt, images=images or None, cancel_event=self._cancel_event, steer_event=None
            ):
                self._events.put_nowait(event)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            from ctx.core import ErrorEvent

            self._events.put_nowait(ErrorEvent(error=str(e)))
        finally:
            pump.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await pump
            self._live_agent = None
            self._events.put_nowait(_RunDone())

    async def _pump_notices(self, agent: Any) -> None:
        """Hand a background job's news to the model while the turn runs.

        The bash tool drains the same queue at the head of its own result, so a
        notice is never lost to a race: whichever gets there first delivers it,
        and the queue delivers each one once.
        """
        from ctx.code.notifications import NOTICES, format_notice

        while True:
            for notice in NOTICES.drain():
                with suppress(Exception):
                    agent.interject(format_notice(notice))
                self._notice(f"{notice.job_id}: {notice.kind.replace('_', ' ')}", topic="tasks")
            for post in self._take_swarm_mentions():
                # A worker named the coordinator while it was mid-turn. There is
                # no parked ``board.wait`` to hand the post back through, so it
                # lands in the turn before the next model call, the same way a
                # finished background job does.
                from ctx.code.swarm import format_mention

                with suppress(Exception):
                    agent.interject(format_mention(post))
                self._notice(
                    f"@{getattr(post, 'agent', 'worker')} named you on the board",
                    topic="swarm",
                    detail=_short(getattr(post, "text", ""), 160),
                )
            await asyncio.sleep(0.5)

    def _on_swarm_mention(self, post: Any) -> None:
        """Take a post the engine woke the coordinator for, from a worker task."""
        if len(self._swarm_mentions) >= _MAX_SWARM_MENTIONS:
            self._swarm_mentions.popleft()
        self._swarm_mentions.append((time.monotonic(), post))

    def _take_swarm_mentions(self) -> list[Any]:
        """The mentions that arrived while *this* run was going.

        One queued while the session sat idle is not this turn's news: it is
        still on the board, where the coordinator's next read finds it.
        """
        started = self._run_started
        fresh = [post for at, post in self._swarm_mentions if at >= started]
        self._swarm_mentions.clear()
        return fresh

    def _interrupt(self) -> None:
        if self._cancel_event is not None:
            self._cancel_event.set()
            self._run_label = "interrupting"

    # ==================================================================
    # events → blocks
    # ==================================================================

    def _notice(
        self, body: str, *, topic: str = "", tone: str = "information", detail: str = ""
    ) -> None:
        self._break_group()
        self.viewport.add(blocks.Notice(topic=topic, body=body, tone=tone, detail=detail))

    def _break_group(self) -> None:
        """Ends the live tool group, so the next call starts a new one."""
        self._live_group = None

    def _drain_events(self) -> None:
        pending: list[Any] = []
        while True:
            try:
                pending.append(self._events.get_nowait())
            except asyncio.QueueEmpty:
                break
        for ev in _coalesce_deltas(pending):
            self._handle_event(ev)
        if pending:
            self.viewport.touch()

    def _assistant_block(self) -> blocks.Assistant:
        if self._live_assistant is None:
            self._live_assistant = blocks.Assistant(text="", streaming=True)
            self.viewport.add(self._live_assistant)
        return self._live_assistant

    def _handle_event(self, ev: Any) -> None:
        # ctx.core carries the event types and, through it, ctx.protocol and
        # aiohttp: ~500 ms of imports. During boot nothing is dispatched, so
        # the import happens here, on the first event of the first turn.
        if not self._events_import_done:
            self._events_import_done = True
            from ctx.code.cli import trace

            trace("first event arrived")
        from ctx.core import (
            AgentEndEvent,
            AskUserEvent,
            BackgroundTaskCompletedEvent,
            CompactionEndEvent,
            CompactionStartEvent,
            ErrorEvent,
            HostNoticeEvent,
            InterruptedEvent,
            RetryEvent,
            TextDeltaEvent,
            TextEndEvent,
            TextStartEvent,
            ThinkingDeltaEvent,
            ThinkingEndEvent,
            ThinkingStartEvent,
            ToolApprovalEvent,
            ToolArgsDeltaEvent,
            ToolEndEvent,
            ToolOutputDeltaEvent,
            ToolResultEvent,
            ToolStartEvent,
            TurnEndEvent,
            TurnStartEvent,
            WarningEvent,
        )

        if isinstance(ev, _RunDone):
            self._finish_live()
            self._is_running = False
            self._cancel_event = None
            if self._pending_queue:
                self._enqueue_or_run(self._pending_queue.popleft())
            else:
                self._queue_open = False
            return

        if isinstance(ev, TurnStartEvent):
            # A model call begins: reset the per-request clocks so ttft and tps
            # describe this request, not the last one.
            self._tel_turn_start = time.monotonic()
            self._tel_first_token = None
            self._tel_out_chars = 0
            self._tel_tps_now = 0.0
            return
        if isinstance(ev, ThinkingStartEvent):
            self._break_group()
            self._run_label = "thinking"
            if self._live_thinking is None:
                self._live_thinking = blocks.Thinking(text="")
                self._thinking_started = time.monotonic()
                self.viewport.add(self._live_thinking)
            return
        if isinstance(ev, ThinkingDeltaEvent):
            self._tel_note_output(ev.delta)
            if self._live_thinking is not None:
                self._live_thinking.text += ev.delta
                self.viewport.touch()
            return
        if isinstance(ev, ThinkingEndEvent):
            # The block stays behind as the transcript's record of the reasoning
            # and folds to `ui.thinking_lines` rows now the stream is over, the
            # way ctx collapses a finished thinking block.
            if self._live_thinking is not None:
                self._live_thinking.streaming = False
                self._live_thinking.elapsed = self._thinking_elapsed()
                self.viewport.touch()
            self._live_thinking = None
            self._thinking_started = None
            return
        if isinstance(ev, TextStartEvent):
            self._break_group()
            self._assistant_block()
            return
        if isinstance(ev, TextDeltaEvent):
            self._break_group()
            block = self._assistant_block()
            block.text += ev.delta
            self._tel_note_output(ev.delta)
            self._run_label = "responding"
            self.viewport.touch()
            return
        if isinstance(ev, TextEndEvent):
            block = self._assistant_block()
            if ev.text and not block.text:
                block.text = ev.text
            if not block.text.strip():
                self.viewport.blocks.remove(block)
            # The reply is finished: render it whole from here on.
            block.streaming = False
            self._live_assistant = None
            return
        if isinstance(ev, ToolStartEvent):
            block = _make_tool_status_block(ev.tool_name)
            self._tool_blocks[ev.tool_call_id] = block
            self._tool_started[ev.tool_call_id] = time.monotonic()
            if ev.tool_name == "apply_patch":
                # A patch carries its own diff, so it stands alone: a group
                # header above one row would only repeat the row, and the diff
                # has to follow the call it belongs to.
                self._break_group()
                self.viewport.add(blocks.ToolGroup(calls=[block]))
            else:
                group = self._live_group
                if group is None:
                    group = blocks.ToolGroup()
                    self._live_group = group
                    self.viewport.add(group)
                group.calls.append(block)
                self._tool_groups[ev.tool_call_id] = group
            self.viewport.touch()
            self._run_label = f"running {ev.tool_name}"
            return
        if isinstance(ev, ToolArgsDeltaEvent):
            block = self._tool_blocks.get(ev.tool_call_id)
            if block is not None:
                snapshot = (
                    getattr(ev, "partial_arguments", None)
                    or getattr(ev, "snapshot", None)
                    or getattr(ev, "arguments", None)
                )
                if snapshot:
                    _populate_tool_block_args(
                        block, getattr(ev, "tool_name", "") or block.name, snapshot
                    )
                    if isinstance(block, blocks.ApplyPatchToolStatus):
                        self._stream_patch(ev.tool_call_id, block, snapshot)
                    self.viewport.touch()
            return
        if isinstance(ev, ToolEndEvent):
            block = self._tool_blocks.get(ev.tool_call_id)
            if block is not None:
                if ev.arguments:
                    _populate_tool_block_args(block, ev.tool_name or block.name, ev.arguments)
                display = getattr(ev, "display", "")
                if display:
                    _populate_tool_block_display(block, _short(_strip_markup(display), 70))
            return
        if isinstance(ev, ToolOutputDeltaEvent):
            # A call's row already says what it ran and how it ended; the stream
            # itself is for the model, not a wall of text in the transcript.
            return
        if isinstance(ev, ToolResultEvent):
            block = self._tool_blocks.get(ev.tool_call_id)
            result = ev.result
            ok = True
            if result is not None:
                ok = not result.is_error
            self._note_result(result, ev.file_changes)
            if block is not None:
                block.status = "ok" if ok else "error"
                started = self._tool_started.pop(ev.tool_call_id, None)
                if started is not None:
                    block.elapsed = max(0.0, time.monotonic() - started)
                # The mark speaks for the command that returned last, and
                # calls that ran together may not return in the order they
                # started.
                self._finished += 1
                block.finished = self._finished
                self._turn_calls.append(block)
                # For apply_patch, populate diff stats from file_changes
                if ev.file_changes and isinstance(block, blocks.ApplyPatchToolStatus):
                    block.added = sum(f.added for f in ev.file_changes)
                    block.removed = sum(f.removed for f in ev.file_changes)
                if isinstance(block, blocks.BashToolStatus):
                    _apply_exit_status(block, result)
                self._end_stream_patch(ev.tool_call_id)
                # A patch shows what it changed: the tool hands back its diff
                # lines, and the group carries them under the row.
                if isinstance(block, blocks.SearchToolStatus) and result is not None:
                    _apply_search(block, result)
                    detail = _search_results(getattr(result, "ui_data", None))
                    if detail is not None:
                        self._place_detail(ev.tool_call_id, detail)
                if block.name == "apply_patch" and ok and result and result.ui_data:
                    for path, lines in _diff_sections(result.ui_data):
                        self._place_detail(
                            ev.tool_call_id, blocks.DiffOutput(lines=lines, path=path)
                        )
            return
        if isinstance(ev, ToolApprovalEvent):
            self._request_approval(ev)
            return
        if isinstance(ev, AskUserEvent):
            self._break_group()
            self._request_ask_user(ev)
            return
        if isinstance(ev, CompactionStartEvent):
            self._notice(f"compacting context ({ev.tokens_before} tokens)")
            return
        if isinstance(ev, CompactionEndEvent):
            if ev.aborted:
                self._notice(f"compaction aborted: {ev.reason}", tone="warning")
            else:
                self._notice(f"context compacted → {ev.tokens_after} tokens")
            return
        if isinstance(ev, RetryEvent):
            self._notice(
                f"retrying {ev.attempt}/{ev.total_attempts} in {ev.delay:.0f}s — {ev.error}",
                tone="warning",
            )
            return
        if isinstance(ev, ErrorEvent):
            self._notice(str(ev.error), tone="error")
            return
        if isinstance(ev, WarningEvent):
            self._notice(str(ev.warning), tone="warning")
            return
        if isinstance(ev, InterruptedEvent):
            self._finish_live()
            if not self._interrupt_noticed:
                self._interrupt_noticed = True
                self._notice("interrupted", tone="cancelled")
            return
        if isinstance(ev, HostNoticeEvent):
            self._notice(str(ev.text))
            return
        if isinstance(ev, BackgroundTaskCompletedEvent):
            self._notice(f"background task “{ev.description}” {ev.status}")
            return
        if isinstance(ev, TurnEndEvent):
            usage = ev.assistant_message.usage if ev.assistant_message else None
            if usage:
                self._usage["in"] += usage.input_tokens
                self._usage["out"] += usage.output_tokens
            self._tel_finish_turn(usage)
            return
        if isinstance(ev, AgentEndEvent):
            self._finish_live()
            self._add_turn_summary()
            self._schedule_title()
            # The quiet clock starts when the turn ends, not when it began.
            self._idle_since = time.monotonic()
            return

    def _schedule_title(self) -> None:
        """Name the session once, after a turn, without making anyone wait.

        The call goes out in the background and the title is applied when it
        arrives; an unanswered title simply leaves the first prompt in place,
        which is what the picker showed before.
        """
        rt = self.runtime
        session = rt.session if rt is not None else None
        provider = rt.provider if rt is not None else None
        if session is None or provider is None:
            return
        if not titles.needs_title(session, self._titled):
            return
        if self._title_task is not None and not self._title_task.done():
            # One naming call at a time; a second would only race the first.
            return
        self._title_task = asyncio.create_task(self._title_session(provider, session, session.id))

    async def _title_session(self, provider: Any, session: Any, session_id: str) -> None:
        # The request waits for a quiet session. A title is polish, and the
        # prompt a user is already typing is not: sending the naming call the
        # instant a turn ends put a second request in flight just as the next
        # turn started, which is the one thing that *would* make the title
        # cost someone time. A prompt inside this window wins, and the next
        # turn end asks again.
        while self._is_running or self._pending_queue:
            await asyncio.sleep(0.25)
        await asyncio.sleep(_TITLE_QUIET_DELAY_S)
        if self._is_running or self._pending_queue:
            return
        if self.runtime is None or self.runtime.session is not session:
            return
        self._titled.add(session_id)
        title = await titles.title_session(provider, session)
        if not title:
            return
        # A title that lands mid-turn would append to a session the turn is
        # writing to, so it waits for the transcript to go quiet.
        while self._is_running:
            await asyncio.sleep(0.5)
        if self.runtime is None or self.runtime.session is not session:
            return
        with suppress(Exception):
            self.runtime.set_session_name(title)
            self.viewport.touch()

    # -- the recap -------------------------------------------------------

    def _show_recap(self, text: str, *, note: str, drafting: bool = False) -> None:
        """Put the box at the tail. One recap on screen, at most."""
        self._dismiss_recap()
        self._idle_since = None
        self._recap = blocks.RecapCard(
            text=text,
            note=note,
            drafting=drafting,
            started=time.monotonic(),
            files=self._session_files,
            added=self._session_added,
            removed=self._session_removed,
        )
        self.viewport.add(self._recap)
        self.viewport.touch()

    def _dismiss_recap(self) -> None:
        """A new prompt is new work; ``esc`` is the reader saying they are done."""
        recap, self._recap = self._recap, None
        self._idle_since = None
        if recap is not None and self.viewport.remove(recap):
            self.viewport.touch()

    def _fill_recap(self, text: str) -> None:
        if self._recap is None:
            return
        self._recap.text = text
        self._recap.drafting = False
        self.viewport.touch()

    def _maybe_recap(self) -> None:
        """Draft a recap once the session has been quiet long enough.

        The clock is armed by a finished turn and cleared by any key, so this
        only fires when nobody is there. It is one cheap call over the recent
        conversation, and it never stacks: a recap already on screen is not
        replaced by another one.
        """
        if self._recap_task is not None:
            return
        if self._recap is not None:
            # ``/clear`` empties the transcript without telling anyone; a card
            # that is no longer in it cannot keep the next one from landing.
            if any(block is self._recap for block in self.viewport.blocks):
                return
            self._recap = None
        if self._is_running or self._idle_since is None:
            return
        rt = self.runtime
        session = getattr(rt, "session", None)
        if rt is None or session is None or not session.all_messages:
            return
        from ctx.core.config import config

        if not config.recap.enabled:
            return
        seconds = max(5.0, float(config.recap.idle_seconds))
        if time.monotonic() - self._idle_since < seconds:
            return
        # A turn that only said "done" has nothing to summarize, and asking a
        # model to say so spends a call on nothing.
        from ctx.core.recap import has_meaningful_activity

        if not has_meaningful_activity(session.all_messages):
            self._idle_since = None
            return
        self._idle_since = None
        self._show_recap("", note=f"{seconds:.0f}s quiet", drafting=True)
        self._recap_task = asyncio.create_task(self._draft_recap(rt, note=f"{seconds:.0f}s quiet"))

    async def _recap_text(self, rt: Any) -> str:
        """The recap's words: one cheap call, or the local summary if it fails."""
        provider = getattr(rt, "provider", None)
        session = getattr(rt, "session", None)
        messages = getattr(session, "all_messages", None) or []
        if provider is not None and messages:
            try:
                # The digest, not the transcript: prose says what happened,
                # tool bodies only say what was read to find out.
                from ctx.core.recap import build_recap_context, build_recap_digest, generate_recap

                context = build_recap_digest(messages)
                if not (context.messages or context.broader_context):
                    context = build_recap_context(messages)
                if context.messages or context.broader_context:
                    text = await generate_recap(context, provider)
                    if text:
                        return text
            except Exception:  # noqa: BLE001
                logging.getLogger(__name__).debug(
                    "provider recap generation failed", exc_info=True
                )
        from ctx.code.commands.sessions import _local_recap

        return _local_recap(session)

    async def _draft_recap(self, rt: Any = None, *, note: str = "you asked") -> None:
        """Draft into the box that is already on screen, or open it."""
        rt = rt if rt is not None else self.runtime
        try:
            if rt is None:
                return
            if self._recap is None:
                self._show_recap("", note=note, drafting=True)
            text = await self._recap_text(rt)
            if not text:
                self._dismiss_recap()
                self._warn("could not draft a recap", topic="recap")
                return
            self._fill_recap(text)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            self._dismiss_recap()
            self._fail(f"recap failed: {exc}", topic="recap")
        finally:
            self._recap_task = None

    def _save_folds(self) -> None:
        """A folded section stays folded; the panel's presence is not ours to keep."""
        with suppress(Exception):
            prefs.set_sidebar_folds(
                self._sidebar.todos_open, self._sidebar.jobs_open, self._sidebar.stats_open
            )

    def _reset_sidebar(self) -> None:
        """A new conversation has no plan of its own yet."""
        self._sidebar.todos.clear()
        self._sidebar.tasks_hidden = False
        self._plan_hide_at = None
        self._sync_sidebar()

    def _sync_sidebar(self) -> None:
        """Open the panel when there is work, then keep it open until the user
        closes it with alt+t. A finished task or an empty plan must not yank the
        column away from under the reader."""
        if self._sidebar_hidden:
            wanted = False
        elif self._sidebar.has_content():
            wanted = True
        else:
            wanted = self._show_sidebar
        if wanted != self._show_sidebar:
            self._show_sidebar = wanted
            self.viewport.touch()

    def _panel_cols(self, cols: int, rows: int) -> int:
        """The panel width: the user-dragged size, else the automatic quarter."""
        if not self._show_sidebar:
            return 0
        auto = sidebar.sidebar_cols(cols, rows)
        if auto == 0 or self._sidebar_width is None:
            return auto
        max_panel = cols - sidebar.SIDEBAR_CHROME - _RULE_GAP - _MIN_TRANSCRIPT_COLS
        return max(sidebar.SIDEBAR_MIN_WIDTH, min(self._sidebar_width, max_panel))

    def _note_result(self, result: Any, file_changes: Any = None) -> None:
        """Fold a finished call into the sidebar's plan.

        A tool result is the only honest source for it. The panel is a view of
        what the tools reported, not a second guess at what happened. The file
        counts a turn wrote are not here: the turn's recap under the transcript
        already carries them, and a list beside the plan said it twice.
        """
        if result is None:
            return
        ui_data = getattr(result, "ui_data", None)
        if isinstance(ui_data, dict) and isinstance(ui_data.get("todos"), list):
            self._sidebar.todos = [
                sidebar.Todo(text=str(item.get("text", "")), status=str(item.get("status", "")))
                for item in ui_data["todos"]
                if isinstance(item, dict) and item.get("text")
            ]
            # A plan the model finished (every step done, or cleared) lingers a
            # moment, then its section hides. A fresh open plan cancels that and
            # shows again.
            closed = not self._sidebar.todos or all(
                todo.status == "done" for todo in self._sidebar.todos
            )
            if closed:
                self._plan_hide_at = time.monotonic() + _PLAN_LINGER_SECONDS
            else:
                self._plan_hide_at = None
                self._sidebar.tasks_hidden = False
        self._sync_sidebar()

    def _expire_plan(self) -> None:
        """Hide a finished plan once its linger has run out."""
        if self._plan_hide_at is None or time.monotonic() < self._plan_hide_at:
            return
        self._plan_hide_at = None
        if not self._sidebar.tasks_hidden:
            self._sidebar.tasks_hidden = True
            self.viewport.touch()

    def _stream_patch(
        self, tool_call_id: str, block: blocks.ApplyPatchToolStatus, args: dict[str, Any]
    ) -> None:
        """Draw a patch that is still arriving, line by line, under its call.

        The model writes a tool call's arguments before the tool runs, so the
        edit is readable while it is still text. Showing it is the difference
        between a transcript that waits and one that reports.
        """
        sections = _stream_patch_sections(_parse_args(args))
        if not sections:
            return
        path, rows, added, removed = sections[0]
        if path and not block.path:
            block.path = path
        block.added, block.removed = added, removed
        diff = self._stream_diffs.get(tool_call_id)
        if diff is None:
            diff = blocks.DiffOutput(lines=rows, path=path or block.path, streaming=True)
            self._stream_diffs[tool_call_id] = diff
            self.viewport.add(diff)
        else:
            diff.lines = rows
            diff.path = path or block.path

    def _end_stream_patch(self, tool_call_id: str) -> None:
        """Hand the patch back to the tool's own diff, or drop the preview."""
        diff = self._stream_diffs.pop(tool_call_id, None)
        if diff is None:
            return
        diff.streaming = False
        with suppress(ValueError):
            self.viewport.blocks.remove(diff)

    def _place_detail(self, tool_call_id: str, detail: blocks.Block) -> None:
        """Put a call's detail under its group, or after the call when alone."""
        group = self._tool_groups.get(tool_call_id)
        call = self._tool_blocks.get(tool_call_id)
        if group is not None and call is not None:
            group.details.append((call, detail))
        else:
            self.viewport.add(detail)
        self.viewport.touch()

    def _add_turn_summary(self) -> None:
        """vx's recap under a turn: what it did, and how long it took."""
        edits = [call for call in self._turn_calls if call.category in ("edit", "write")]
        self._session_files += len(edits)
        self._session_added += sum(getattr(call, "added", 0) for call in edits)
        self._session_removed += sum(getattr(call, "removed", 0) for call in edits)
        recap = _turn_recap(self._turn_calls)
        seconds = max(0.0, time.monotonic() - self._run_started) if self._run_started else 0.0
        self._turn_calls = []
        if not recap:
            return
        self.viewport.add(blocks.TurnSummary(recap=recap, seconds=seconds))

    def _thinking_elapsed(self) -> float | None:
        """Seconds the thought ran, for the folded header. None when unknown."""
        if self._thinking_started is None:
            return None
        return max(0.0, time.monotonic() - self._thinking_started)

    # -- live telemetry ----------------------------------------------------

    def _tel_note_output(self, text: str) -> None:
        """Stamp the first token and keep the within-turn tps estimate warm."""
        now = time.monotonic()
        if self._tel_first_token is None:
            self._tel_first_token = now
        self._tel_out_chars += len(text)
        elapsed = now - self._tel_first_token
        if elapsed > 0.05:
            # ~4 chars per token: a live estimate until the provider reports
            # real output tokens at turn end, which overwrites it.
            self._tel_tps_now = (self._tel_out_chars / 4) / elapsed

    def _tel_finish_turn(self, usage: Any) -> None:
        """Fold the turn's tps and cache hit into the rolling history."""
        now = time.monotonic()
        if self._tel_turn_start is not None and self._tel_first_token is not None:
            decode = now - self._tel_first_token
            out = usage.output_tokens if usage and usage.output_tokens else self._tel_out_chars / 4
            if decode > 0.05 and out:
                self._tel_tps_now = out / decode
                self._tps_history.append(self._tel_tps_now)
        if usage:
            uncached = usage.input_tokens
            cached = usage.cache_read_tokens
            written = usage.cache_write_tokens
            total = uncached + cached + written
            # A provider that reports cache reads but omits the uncached prompt
            # count gives uncached == written == 0; that is a missing
            # denominator, not a measured 100% hit. Skip it so the bar cannot
            # pin to a misleading full.
            if cached and total and not (uncached == 0 and written == 0):
                self._cache_history.append(cached / total)
        self._tel_turn_start = None
        self._tel_first_token = None
        self._tel_out_chars = 0

    def _stats_snapshot(self) -> sidebar.Stats:
        """The live STATS view: current turn while running, last turn when idle."""
        live = self._is_running
        if live and self._tel_tps_now:
            tps: float | None = self._tel_tps_now
        else:
            tps = self._tps_history[-1] if self._tps_history else None
        series = list(self._tps_history)
        if live and self._tel_tps_now:
            series = [*series, self._tel_tps_now][-12:]
        cache = self._cache_history[-1] if self._cache_history else None
        return sidebar.Stats(tps=tps, cache=cache, live=live, tps_series=series)

    def _finish_live(self) -> None:
        # A call still running when the turn ends was interrupted: vx marks it
        # cancelled rather than letting it read as done.
        for block in self._tool_blocks.values():
            if block.status == "running":
                block.status = "cancelled"
        if self._live_assistant is not None:
            self._live_assistant.streaming = False
        self._live_assistant = None
        if self._live_thinking is not None:
            self._live_thinking.streaming = False
            self._live_thinking.elapsed = self._thinking_elapsed()
        self._live_thinking = None
        self._thinking_started = None
        self._live_group = None
        for call_id in list(self._stream_diffs):
            self._end_stream_patch(call_id)
        self._tool_blocks.clear()
        self._tool_started.clear()
        self._tool_groups.clear()
        self.viewport.touch()

    # ==================================================================
    # approvals
    # ==================================================================

    def _request_approval(self, ev: ToolApprovalEvent) -> None:
        if ev.future is None or ev.future.done():
            return
        display = _strip_markup(ev.display or "")
        if not display:
            block = self._tool_blocks.get(ev.tool_call_id)
            if block is not None:
                # Get display text from specialized block fields
                if hasattr(block, "command") and block.command:
                    display = f"$ {block.command}"
                elif hasattr(block, "path") and block.path:
                    display = str(block.path)
                elif hasattr(block, "pattern") and block.pattern:
                    display = block.pattern
                elif hasattr(block, "query") and block.query:
                    display = block.query
                elif hasattr(block, "url") and block.url:
                    display = block.url
                elif hasattr(block, "target") and block.target:
                    display = block.target
        if not display:
            display = ev.tool_name
        if self._swarm is not None:
            # The board is a page, so the transcript's approval panel is behind it:
            # my own tool calls queue behind the workers' and are answered there.
            self._swarm_asks.append(("coordinator", str(ev.tool_name or "tool"), display, ev))
            self._pump_swarm_asks()
            return
        self._approval = {
            "label": ev.tool_name,
            "target": display,
            "reason": "This action needs your approval before vx continues.",
            "selected": 0,
            "future": ev.future,
        }
        self.viewport.touch()
        self._draw()

    def _approval_key(self, key: str) -> None:
        from ctx.core import ApprovalResponse

        ap = self._approval
        if ap is None:
            return
        if key in ("up", "tab"):
            ap["selected"] = (ap["selected"] - 1) % 3
            return
        if key == "down":
            ap["selected"] = (ap["selected"] + 1) % 3
            return
        if key in ("1", "2", "3"):
            ap["selected"] = int(key) - 1
            self._resolve_approval()
            return
        if key == "enter":
            self._resolve_approval()
            return
        if key == "ctrl+o":
            blocks.set_expanded(not blocks.expanded())
            self.viewport.touch()
            return
        if key in ("esc", "n"):
            ap["future"].set_result(ApprovalResponse.DENY)
            self._approval = None

    def _resolve_approval(self) -> None:
        from ctx.core import ApprovalResponse

        ap = self._approval
        if ap is None:
            return
        approved = ap["selected"] in (0, 1)
        ap["future"].set_result(ApprovalResponse.APPROVE if approved else ApprovalResponse.DENY)
        self._approval = None

    # ==================================================================
    # ask_user
    # ==================================================================

    def _request_ask_user(self, ev: AskUserEvent) -> None:
        """Draw the call as a transcript row and wait for the answers.

        The question is part of the turn that asked it, so it goes where the
        turn's other calls go and stays there: scrolling, /resume and ctrl+o
        must not lose a question the model is still blocked on.
        """
        from ctx.core import AskUserResponse

        if ev.future is None or ev.future.done() or not ev.questions:
            if ev.future is not None and not ev.future.done():
                ev.future.set_result(AskUserResponse())
            return
        # The call already streamed a generic `● ask_user` row; the question
        # replaces it, so the transcript never shows both.
        placeholder = self._tool_blocks.pop(ev.tool_call_id, None)
        if placeholder is not None:
            group = self._tool_groups.pop(ev.tool_call_id, None)
            if group is not None:
                if placeholder in group.calls:
                    group.calls.remove(placeholder)
                if not group.calls and group in self.viewport.blocks:
                    self.viewport.blocks.remove(group)
            elif placeholder in self.viewport.blocks:
                self.viewport.blocks.remove(placeholder)
        self._break_group()
        block = blocks.AskUser(
            items=[
                blocks.AskItem(
                    question=question.question.strip(),
                    multi=bool(getattr(question, "multi_select", False)),
                    options=[
                        blocks.AskChoice(
                            label=option.label,
                            description=option.description or "",
                            preview=getattr(option, "preview", "") or "",
                        )
                        for option in question.options
                    ],
                )
                for question in ev.questions
            ],
            started=time.monotonic(),
        )
        self.viewport.add(block)
        self._ask = {"block": block, "future": ev.future, "answers": []}
        self._input = ""
        self._cursor = 0
        self.viewport.touch()

    def _ask_key(self, key: str) -> bool:
        """True when the key belonged to the question, not to the composer."""
        from ctx.core import AskUserResponse

        ask = self._ask
        if ask is None:
            return False
        block: blocks.AskUser = ask["block"]
        current = block.current()
        if key == "esc":
            block.skipped = True
            block.ended = time.monotonic()
            block.at = len(block.items)
            self._finish_ask(AskUserResponse(answers=tuple(ask["answers"])))
            return True
        if key == "ctrl+o":
            blocks.set_expanded(not blocks.expanded())
            self.viewport.touch()
            return True
        if current is None:
            return False
        options = current.options
        if key in ("up", "down") and options:
            step = -1 if key == "up" else 1
            block.selected = max(0, min(len(options) - 1, block.selected + step))
            self.viewport.touch()
            return True
        if len(key) == 1 and key.isdigit():
            # A digit is a pick attempt: an out-of-range number is swallowed
            # rather than leaking into the answer as text.
            index = int(key) - 1
            if 0 <= index < len(options):
                if current.multi:
                    self._toggle_choice(index)
                else:
                    self._answer_question(options[index].label)
            return True
        if key != "enter":
            return False
        typed = " ".join(self._input.split())
        self._input, self._cursor = "", 0
        if current.multi and options and not typed:
            if not current.checked:
                current.checked = [min(block.selected, len(options) - 1)] if options else []
            self._answer_multi()
        elif typed:
            self._answer_question(typed, custom=True)
        elif options:
            self._answer_question(options[min(block.selected, len(options) - 1)].label)
        return True

    def _toggle_choice(self, index: int) -> None:
        ask = self._ask
        if ask is None:
            return
        block: blocks.AskUser = ask["block"]
        current = block.current()
        if current is None:
            return
        if index in current.checked:
            current.checked.remove(index)
        else:
            current.checked.append(index)
            current.checked.sort()
            # The band follows the tick, so the row you just changed is the row
            # you are on.
            block.selected = index
        self.viewport.touch()

    def _answer_multi(self) -> None:
        from ctx.core import AskUserAnswer, AskUserResponse

        ask = self._ask
        if ask is None:
            return
        block: blocks.AskUser = ask["block"]
        current = block.current()
        if current is None:
            return
        chosen = [current.options[index].label for index in current.checked]
        current.answer = ", ".join(chosen)
        ask["answers"].append(
            AskUserAnswer(
                question=current.question,
                kind="multi",
                answer=current.answer,
                selected=tuple(chosen),
            )
        )
        block.at += 1
        block.selected = 0
        self.viewport.touch()
        if block.at < len(block.items):
            return
        block.ended = time.monotonic()
        self._finish_ask(AskUserResponse(answers=tuple(ask["answers"])))

    def _answer_question(self, text: str, *, custom: bool = False) -> None:
        from ctx.core import AskUserAnswer, AskUserResponse

        ask = self._ask
        if ask is None:
            return
        block: blocks.AskUser = ask["block"]
        current = block.current()
        if current is None:
            return
        current.answer = text
        current.custom = custom
        ask["answers"].append(
            AskUserAnswer(
                question=current.question, kind="custom" if custom else "option", answer=text
            )
        )
        block.at += 1
        block.selected = 0
        self.viewport.touch()
        if block.at < len(block.items):
            # Same row, same call: the next question opens where the last one was.
            return
        block.ended = time.monotonic()
        self._finish_ask(AskUserResponse(answers=tuple(ask["answers"])))

    def _finish_ask(self, response: AskUserResponse) -> None:
        ask = self._ask
        if ask is None:
            return
        self._ask = None
        if not ask["future"].done():
            ask["future"].set_result(response)
        # No notice: the row already reports what was answered, and repeating it
        # underneath says the same thing twice.

    # ==================================================================
    # frame
    # ==================================================================

    def _refresh_stats(self, *, force: bool = False) -> None:
        now = time.monotonic()
        if not force and now - self._stats_at < 1.0:
            return
        self._stats_at = now
        session = self.runtime.session if self.runtime is not None else None
        if session is None:
            return
        with suppress(Exception):
            totals = session.token_totals()
            self._context_used = totals.context_tokens
            self._usage["in"] = totals.input_tokens + totals.cache_read_tokens
            self._usage["out"] = totals.output_tokens

    async def _ticker(self) -> None:
        try:
            while not self._exiting:
                # 60 fps while a turn streams, which is where the text has to
                # keep up with the eye; 20 fps otherwise, where a redraw only
                # exists to carry the clock and the panel. Reduced motion asks
                # for stillness, so the ticker halves rather than stopping --
                # streamed text still has to land.
                rate = 60 if (self._is_running or self._sidebar_drag) else 20
                if theme.reduced_motion():
                    rate //= 2
                await asyncio.sleep(1 / rate)
                try:
                    self._watch_swarm_idle()
                    ext.tick(self._facts())
                    self._drain_events()
                    self._refresh_stats()
                    self._maybe_recap()
                    # Keys held for a split sequence (lone ESC, partial UTF-8)
                    # resolve on this timer even when stdin stays quiet.
                    with suppress(Exception):
                        for ev in self.decoder.flush():
                            with suppress(Exception):
                                self._handle_key(ev)
                    self._draw()
                except Exception:  # noqa: BLE001
                    # Never let a single bad event or frame kill the ticker,
                    # which would freeze event draining and rendering.
                    logging.getLogger(__name__).debug("event tick failed", exc_info=True)
        except asyncio.CancelledError:
            pass

    def _watch_swarm_idle(self) -> None:
        if self.runtime is None:
            return
        from ctx.code.swarm import peek_engine

        engine = peek_engine()
        if engine is self._swarm_idle_engine:
            return
        if self._swarm_idle_engine is not None:
            self._swarm_idle_engine.set_all_idle_callback(None)
            self._swarm_idle_engine.coordinator_mention_hook = None
        self._swarm_idle_engine = engine
        if engine is not None:
            engine.set_all_idle_callback(self._on_swarm_idle)
            # Installed whether or not the board page is open: a worker naming
            # the coordinator is news for the turn that is running, not for the
            # page the human happens to be looking at.
            engine.coordinator_mention_hook = self._on_swarm_mention

    def _on_swarm_idle(self) -> None:
        if not self._exiting and not self._is_running:
            self._enqueue_or_run(_SWARM_IDLE_WAKEUP_PROMPT)

    async def _main_loop(self) -> None:
        while not self._exiting:
            await asyncio.sleep(0.1)

    def _footer(self, cols: int, height: int = 24) -> tuple[list[str], tuple[int, int] | None]:
        """Footer rows and the caret position inside them (if any)."""
        if self._approval is not None:
            ap = self._approval
            view = footer.ApprovalView(
                label=ap["label"],
                target=ap["target"],
                reason=ap["reason"],
                choices=["1. Yes", "2. Yes, and don't ask again", "3. No"],
                selected=ap["selected"],
            )
            return [chrome.rule(cols), *view.panel(cols)[:7], view.hint(cols)], None

        if self._searching:
            search_rows, caret_row, caret_col = render_rows(
                self._search, self._search_cursor, cols, 1, prompt=footer.SEARCH_PROMPT
            )
            caret = (1 + caret_row, caret_col) if 0 <= caret_row < len(search_rows) else None
            return [
                chrome.rule(cols),
                *search_rows,
                chrome.rule(cols),
                footer.search_hint(
                    cols=cols,
                    index=self.viewport.search_index,
                    count=len(self.viewport.search_matches),
                ),
            ], caret

        prompt = self._prompt
        input_rows = max(1, min(MAX_INPUT_LINES, len(wrap_input(self._input, cols))))
        pinned = self._input_scroll
        scroll = pinned[0] if pinned is not None and pinned[1] == self._cursor else None
        composer, caret_row, caret_col = render_rows(
            self._input, self._cursor, cols, input_rows, secret=prompt is not None, scroll=scroll
        )
        rows: list[str] = []
        # Whatever the composition wants shown above the composer. It comes out
        # of the transcript's rows, which is why a contributor is told the height
        # and may fold itself down to one line on a short terminal.
        rows.extend(ext.frame_rows(self._facts(cols=cols, height=height, prompt=True)))
        if self._is_running and self._pending_queue:
            rows.extend(self._queue_rows(cols))
        if self._is_running and prompt is None and self._input.strip():
            rows.append(self._steer_hint(cols))
        if prompt is not None:
            rows.append(chrome.rule(cols))
            rows.append(prompt_row(str(prompt.get("label") or ""), cols))
        else:
            rows.append(chrome.rule(cols))
        composer_at = len(rows)
        if self._attachments:
            rows.append(footer.attachment_row(self._attachments, cols))
            composer_at += 1
        rows.extend(composer)
        # A paged window can leave the caret outside it; drawing it there would
        # put the cursor on the hint row or past the terminal.
        caret: tuple[int, int] | None = (
            None
            if caret_row < 0 or caret_row >= len(composer)
            else (composer_at + caret_row, caret_col)
        )

        if prompt is not None:
            rows.append(chrome.rule(cols))
            rows.append(footer.menu_hint(cols=cols, variants=footer.PROMPT_HINT_VARIANTS))
            return rows, caret

        menu = self._menu
        if menu is not None:
            kind = menu.get("kind")
            # Mode picker has its own panel rendering
            if kind == "mode":
                mode_view = menu.get("view")
                if mode_view is not None:
                    mode_view.selected = menu["selected"]
                    panel = mode_view.panel(cols)
                    return [
                        chrome.rule(cols),
                        *panel,
                        chrome.rule(cols),
                        mode_view.hint(cols),
                    ], None
                return rows, caret
            if kind == "permissions":
                view = menu.get("view")
                if view is not None:
                    panel_height = max(1, height - 8 - input_rows)
                    panel = view.panel(cols, panel_height)
                    panel = panel[self._permissions_panel_scroll :]
                    return [
                        chrome.rule(cols),
                        *panel[:panel_height],
                        chrome.rule(cols),
                        view.hint(cols),
                    ], None
            view = self._menu_view()
            if kind == "model":
                # The model picker keeps the generic frame and adds the effort
                # cluster on the highlighted row, so the height budget is the
                # same as every other picker's.
                budget = max(1, min(footer.MENU_MAX_ROWS, height - 10 - input_rows))
                effort_levels = effort_level = None
                effort_note = ""
                if view:
                    selected_item = view[max(0, min(int(menu["selected"]), len(view) - 1))]
                    levels, level = self._model_effort_state(menu, selected_item)
                    if levels:
                        effort_levels, effort_level = levels, level
                    else:
                        effort_note = self._model_effort_note(menu, selected_item)
                rows.append(chrome.rule(cols))
                rows.extend(
                    footer.model_panel(
                        cols=cols,
                        items=view,
                        selected=menu["selected"],
                        query=str(menu.get("query") or ""),
                        max_rows=budget,
                        effort_levels=effort_levels,
                        effort_level=effort_level,
                        effort_note=effort_note,
                    )
                )
                rows.append(chrome.rule(cols))
                rows.append(footer.menu_hint(cols=cols, variants=footer.MODEL_HINT_VARIANTS))
                return rows, caret
            # vx's budget: 5 fixed footer rows plus the composer, then leave
            # five transcript rows on screen, capped at six picker rows.
            menu_window = max(1, min(footer.MENU_MAX_ROWS, height - 10 - input_rows))
            rows.append(chrome.rule(cols))
            query = str(menu.get("query") or "")
            rows.extend(
                menu_rows(
                    cols=cols,
                    items=view,
                    selected=menu["selected"],
                    noun=menu.get("noun", "Commands")
                    + (f" · {query}" if query and menu.get("filterable") else ""),
                    type_hint=menu.get("type_hint", False) and not query,
                    max_rows=menu_window,
                )
            )
            rows.append(chrome.rule(cols))
            # vx replaces the statusline with the picker's own key hints.
            rows.append(
                footer.menu_hint(
                    cols=cols, variants=menu.get("variants", footer.MENU_HINT_VARIANTS)
                )
            )
            return rows, caret
        rows.append(chrome.rule(cols))
        rows.append(self._hint(cols))
        return rows, caret

    def _facts(self, *, cols: int = 0, height: int = 0, prompt: bool = False) -> ext.Frame:
        """What the frame is, for the rows that contribute to it.

        Facts only: which provider and model are in use, how much room the frame
        has, and — when a contributor asks for it — the last human turn. A
        contributor decides for itself whether any of that concerns it.
        """
        rt = self.runtime
        size = self._last_size or (0, 0)
        return ext.Frame(
            cols=cols or size[1] or 80,
            height=height or size[0] or 24,
            provider=getattr(rt, "model_provider", "") or "",
            model=getattr(rt, "model", "") or "",
            prompt=self._last_user_prompt() if prompt else None,
        )

    def _last_user_prompt(self) -> str | None:
        """The last human turn, which is the only targeting signal the ad API takes."""
        for block in reversed(self.viewport.blocks):
            text = getattr(block, "text", None)
            if isinstance(block, blocks.UserTurn) and isinstance(text, str) and text.strip():
                return text.strip()
        return None

    def _hint(self, cols: int) -> str:
        rt = self.runtime
        right = ""
        if not self._ready.is_set():
            right = "starting" if self.runtime is None else "loading session"
        elif self._is_running:
            right = footer.activity_note(
                self._run_label, self._run_started, time.monotonic(), len(self._pending_queue)
            )
        elif self._activity:
            right = self._activity
        elif self._last_ctrl_c and time.monotonic() - self._last_ctrl_c < 2.0:
            right = "press ctrl+c again to exit"
        if self.viewport.scroll and not self._is_running and not self.viewport.unseen:
            behind = self.viewport.scroll
            right = f"↑ {behind} line{'s' if behind != 1 else ''} · pgdn or wheel down"
        window = self._input_window()
        if window is not None:
            first, visible, total = window
            right = f"composer {first + 1}-{first + visible} of {total} \u00b7 pgup/pgdn"
            if self._is_running:
                right = f"{right} \u00b7 esc to interrupt"
        workspace = os.path.abspath(self.cwd)
        # Use vx's own permission mode for the hint row
        perm_mode = self._permission_runtime.mode
        return footer.hint_row(
            cols=cols,
            permission=perm_mode,
            model=getattr(rt, "model", "") or "",
            effort=getattr(rt, "thinking_level", "auto") or "auto",
            context_used=self._context_used,
            context_total=self._context_total,
            workspace=workspace,
            branch=_git_branch(self.cwd),
            right=right,
            extra=ext.status_segments(self._facts(cols=cols)),
        )

    def _overlay(self, rows: list[str]) -> list[str]:
        """Put the drawer over the transcript's columns, above the composer.

        The band under the box is blanked to the transcript's width only: the
        panel keeps its list, so another terminal is still one click away.
        """
        panel = self._terminal
        if panel is None:
            return rows
        main = max(1, self._side_main)
        width = min(panels.TerminalPanel.width(main), main)
        height = panels.TerminalPanel.height(len(rows))
        box = panel.rows(width, height)
        left = max(0, (main - width) // 2)
        top = max(0, len(rows) - height - 1)
        self._drawer_rect = (left, top, width, height)
        out = list(rows)
        for index, line in enumerate(box):
            y = top + index
            if not 0 <= y < len(out):
                continue
            out[y] = " " * left + line + " " * max(0, main - left - ansi.width(line))
        return out

    def _draw(self, *, force: bool = False) -> None:
        if self._batching:
            # Keys mutate state; the frame waits for the batch to end so a burst
            # of wheel reports costs one layout pass instead of one each.
            self._draw_wanted = True
            self._draw_force = self._draw_force or force
            return
        rows, cols = _fit_size(self.term.size())
        if (rows, cols) != self._last_size:
            # A real resize invalidates every painted row: widths changed, so
            # the diff would otherwise keep stale cells at the edges.
            self.painter.reset()
            self._last_size = (rows, cols)
        if self._swarm is not None:
            # The board is a page, not a band: it lays out the whole frame itself.
            self._draw_swarm(rows, cols)
            return
        # Decide the panel before laying out the footer: the composer and the
        # rules are drawn to the transcript column, so they stop at the sidebar's
        # rule instead of running underneath it. The panel gives way first -- it
        # is a summary, and a summary beside a two-word-wide transcript is not
        # worth the columns. It is a view of the registry, so it appears with the
        # first job and (see _sync_sidebar) stays until the user closes it.
        self._expire_plan()
        self._sidebar.stats = self._stats_snapshot()
        self._sidebar.jobs = _job_rows()
        self._sync_sidebar()
        panel_cols = self._panel_cols(cols, rows)
        main = cols - (panel_cols + sidebar.SIDEBAR_CHROME + _RULE_GAP) if panel_cols else cols
        foot, caret = self._footer(main, rows)
        foot = foot[-max(1, rows - 1) :]
        area = max(1, rows - len(foot))
        self._body_rows = area
        # While the divider is dragged, reflowing the whole transcript on every
        # motion is what made the edge lag (the block cache holds one width, so a
        # new width re-wraps everything). Render it at the last committed width --
        # a cache hit -- and just clip/pad to the moving column; it reflows once
        # when the drag ends.
        if self._sidebar_drag and panel_cols and self._transcript_width:
            render_w = self._transcript_width
            transcript = self.viewport.highlight(self.viewport.visible(render_w, area))
            if render_w != main:
                transcript = [_pad_to(ansi.clip(row, main), main) for row in transcript]
        else:
            transcript = self.viewport.highlight(self.viewport.visible(main, area))
            self._transcript_width = main
        if self.viewport.unseen:
            # The gap above the footer is the natural place for the tooltip:
            # it points at the tail without covering the reader's transcript.
            transcript[-1] = footer.jump_to_latest_pill(main)
        self._side_main = main
        self._side_cols = panel_cols
        if self._terminal is not None:
            transcript = self._overlay(transcript)
        if panel_cols:
            rule = f"{theme.current().dim_style}\u2502{ansi.RESET} "
            gap = " " * _RULE_GAP
            panel = self._sidebar.rows(panel_cols, len(transcript))
            # The viewport leaves short rows short -- the painter pads them --
            # so the gap and the space before the rule are made up here.
            transcript = [
                f"{_pad_to(row, main)}{gap}{rule}{panel[index]}"
                for index, row in enumerate(transcript)
            ]
        frame = transcript + foot
        frame = frame[:rows] if len(frame) > rows else frame + [""] * (rows - len(frame))
        self._frame = frame
        cursor = None
        if caret is not None:
            cursor = (area + caret[0], caret[1])
        if os.environ.get("VX_DEBUG_FRAME"):
            import json as _json

            with open(os.environ["VX_DEBUG_FRAME"], "a") as fh:
                fh.write(
                    _json.dumps(
                        {
                            "rows": rows,
                            "cols": cols,
                            "len": len(frame),
                            "area": area,
                            "scroll": self.viewport.scroll,
                            "total": self.viewport.total(cols),
                            "tail": [ansi.strip_ansi(x) for x in frame[-4:]],
                        }
                    )
                    + "\n"
                )
        payload = self.painter.paint(frame, cols, cursor)
        if payload or force:
            self.term.write(payload)


# -- helpers -----------------------------------------------------------------


def _release_boot_memory() -> None:
    """Hand boot's freed arenas back to the OS.

    Loading the runtime allocates (and drops) far more than it keeps; the
    glibc arenas holding the corpses stay in RSS -- measured ~18 MiB of the
    idle footprint. One collect+trim after boot returns them. ``malloc_trim``
    is glibc-only, hence the guarded ctypes load; elsewhere the collect
    alone still runs.
    """
    with suppress(Exception):
        import gc

        gc.collect()
        import ctypes

        ctypes.CDLL("libc.so.6").malloc_trim(0)


def _silence_terminal_logging() -> None:
    """Keep log records off the terminal the painter owns.

    With no logging configured anywhere, Python's last-resort handler sends
    WARNING+ records (the SDKs' retry notices) to stderr, which lands on the
    alternate screen at the cursor -- the composer row -- and the row-diff
    painter never repaints that row, so the stray text sits in the input
    box until the row next changes. A NullHandler on the root logger
    retires the last-resort handler; failures still reach the user as
    transcript notices.
    """
    root_logger = logging.getLogger()
    if not any(isinstance(h, logging.NullHandler) for h in root_logger.handlers):
        root_logger.addHandler(logging.NullHandler())


def _coalesce_deltas(events: list[Any]) -> list[Any]:
    """Fold consecutive delta events into one event each, in place.

    A slow frame lets tokens back up in the queue; applying a backlog one
    token at a time re-copies the growing reply per token (``text += delta``)
    and re-parses a streaming patch's arguments per token -- a second stall
    stacked on the render that caused the backlog. One folded append per
    drain lands the same transcript. Tool-args deltas carrying a snapshot
    keep only the latest snapshot, which is all the handler reads.
    """
    merged: list[Any] = []
    for ev in events:
        if merged:
            prev = merged[-1]
            name = type(ev).__name__
            if name == type(prev).__name__ and name in ("TextDeltaEvent", "ThinkingDeltaEvent"):
                prev.delta += ev.delta
                continue
            if (
                name == "ToolArgsDeltaEvent"
                and type(prev).__name__ == "ToolArgsDeltaEvent"
                and prev.tool_call_id == ev.tool_call_id
            ):
                snapshot = (
                    getattr(ev, "partial_arguments", None)
                    or getattr(ev, "snapshot", None)
                    or getattr(ev, "arguments", None)
                )
                if snapshot:
                    merged[-1] = ev
                else:
                    prev.delta += ev.delta
                continue
        merged.append(ev)
    return merged


def _fit_size(size: tuple[int, int]) -> tuple[int, int]:
    """Clamp a ``(rows, cols)`` report to something a frame can be laid out in.

    ``TIOCGWINSZ`` can report 0 mid-resize (or on a terminal that never got a
    size), and a zero here once meant ``"".join`` over ``range(cols)`` and a
    dead session. One cell is the smallest frame worth painting.
    """
    rows, cols = size
    return max(1, rows), max(1, cols)


def _job_rows() -> list[sidebar.JobRow]:
    """The tasks to draw: the running ones, plus any that just finished.

    A finished task lingers for a few seconds so its final state is readable,
    then drops; with no running and no lingering jobs left the Terminals section
    hides on its own. The registry keeps finished jobs for ``bash`` status.
    """
    from ctx.code.jobs import REGISTRY

    now = time.monotonic()
    rows: list[sidebar.JobRow] = []
    for job in REGISTRY.all():
        running = job.status == "running"
        recent = job.ended is not None and (now - job.ended) <= _TERMINAL_LINGER_SECONDS
        if running or recent:
            rows.append(
                sidebar.JobRow(
                    id=job.id, command=job.command, status=job.status, label=job.label()
                )
            )
    return rows


def _pad_to(row: str, width: int) -> str:
    """A row widened to ``width`` visible cells, escapes kept intact."""
    gap = width - ansi.width(row)
    return row + " " * gap if gap > 0 else row


def _make_tool_status_block(tool_name: str) -> blocks.ToolStatusBlock:
    """Create a specialized status block for the given tool name."""
    if tool_name == "read":
        return blocks.ReadToolStatus(status="running")
    if tool_name == "bash":
        return blocks.BashToolStatus(status="running")
    if tool_name == "apply_patch":
        return blocks.ApplyPatchToolStatus(status="running")
    if tool_name == "grep":
        return blocks.GrepToolStatus(status="running")
    if tool_name == "search":
        return blocks.SearchToolStatus(status="running")
    if tool_name in ("web", "web_search", "web_fetch"):
        return blocks.WebToolStatus(name=tool_name, status="running")
    # Fallback to generic block for unknown tools
    return blocks.ToolStatus(name=tool_name, status="running")


def _apply_search(block: blocks.SearchToolStatus, result: Any) -> None:
    """Fill a search row from what the tool reported, not from its arguments."""
    data = getattr(result, "ui_data", None)
    if not isinstance(data, dict):
        _search_error(block, result)
        return
    block.mode = str(data.get("mode") or block.mode)
    block.pattern = str(data.get("pattern") or block.pattern)
    block.backend = str(data.get("backend") or "")
    block.scanned = int(data.get("scanned") or 0)
    block.scope = str(data.get("scope") or block.scope)
    block.glob = str(data.get("glob") or block.glob)
    counts = data.get("counts")
    if isinstance(counts, list):
        block.counts = tuple(
            (str(item[0]), int(item[1]))
            for item in counts
            if isinstance(item, (list, tuple)) and len(item) == 2
        )
    block.total = int(data.get("total") or 0)
    if block.mode == "files":
        block.files = len(data.get("files") or []) or block.total
    else:
        block.matches = len(data.get("rows") or []) or block.total
        rows = data.get("rows")
        if isinstance(rows, list):
            block.files = len({str(row.get("path", "")) for row in rows if isinstance(row, dict)})
    error = data.get("error")
    if isinstance(error, str) and error:
        block.error = error
    _search_error(block, result)


def _search_error(block: blocks.SearchToolStatus, result: Any) -> None:
    """A failed call's reason: the tool's own, or what the harness said.

    A call can fail before the tool sees it -- a cut-off argument stream is a
    JSON error, with no ``ui_data`` at all -- and the row has that message to
    show. Without it the row says "no results", which is a lie about a parse
    error and hides the one thing worth reading.
    """
    if block.error or not getattr(result, "is_error", False):
        return
    for line in _result_lines(result):
        reason = line.strip()
        if reason and reason not in _OUTPUT_MARKERS:
            block.error = _short(reason, 48)
            return


def _search_results(ui_data: Any) -> blocks.SearchResults | None:
    """A search's detail block: the counts line and the hits, when ctrl+o asks.

    Placed after every search, because ctrl+o has to have something to open;
    collapsed, a search is its one-line row alone and this draws nothing.
    """
    if not isinstance(ui_data, dict):
        return None
    counts = tuple(
        (str(item[0]), int(item[1]))
        for item in (ui_data.get("counts") or [])
        if isinstance(item, (list, tuple)) and len(item) == 2
    )
    files = tuple(str(path) for path in (ui_data.get("files") or []))
    rows = ui_data.get("rows") or []
    order: list[str] = []
    grouped: dict[str, list[tuple[int, str]]] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        path = str(row.get("path") or "")
        if not path:
            continue
        if path not in grouped:
            grouped[path] = []
            order.append(path)
        grouped[path].append((int(row.get("line") or 0), str(row.get("text") or "")))
    total = int(ui_data.get("total") or 0)
    shown = len(rows) if ui_data.get("mode") != "files" else len(files)
    if not order and not files and len(counts) < 2:
        return None
    return blocks.SearchResults(
        counts=counts,
        groups=tuple((path, tuple(grouped[path])) for path in order),
        files=files,
        more=max(0, total - shown),
    )


def _apply_exit_status(block: blocks.BashToolStatus, result: Any) -> None:
    """Pull a command's exit code and failure reason out of its result.

    ctx reports the code in ``ui_summary`` ("Exit code 2") and the reason is
    what the program wrote, which vx puts after a middle dot on the row.
    """
    if result is None:
        return
    summary = _strip_markup(result.ui_summary or "")
    match = re.search(r"exit code (-?\d+)", summary, re.IGNORECASE)
    if match:
        block.exit_code = int(match.group(1))
    elif not result.is_error:
        # vx says how every command ended, so a command that passed says 0.
        block.exit_code = 0
    if not result.is_error:
        return
    for line in _result_lines(result):
        failure = line.strip()
        if failure and failure not in _OUTPUT_MARKERS:
            block.reason = _short(failure, 60)
            break


#: ctx labels a command's stderr stream; that label is not output.
_OUTPUT_MARKERS = {"[stderr]", "[stdout]"}


def _diff_sections(ui_data: dict[str, Any]) -> list[tuple[str, list[tuple[str, str, str]]]]:
    """A patch's diff, one section per file, from the tool's ``ui_data``."""
    groups = ui_data.get("diff_groups")
    if isinstance(groups, list) and groups:
        sections: list[tuple[str, list[tuple[str, str, str]]]] = []
        for group in groups:
            if not isinstance(group, dict):
                continue
            rows = group.get("lines") or []
            lines = [
                (row[0], row[1], row[2])
                for row in rows
                if isinstance(row, (list, tuple)) and len(row) == 3
            ]
            if lines:
                sections.append((str(group.get("path", "")), lines))
        if sections:
            return sections
    rows = ui_data.get("diff_lines") or []
    lines = [
        (row[0], row[1], row[2])
        for row in rows
        if isinstance(row, (list, tuple)) and len(row) == 3
    ]
    return [("", lines)] if lines else []


def _result_lines(result: Any) -> list[str]:
    """A finished call's output lines, as the model received them."""
    lines: list[str] = []
    for content in getattr(result, "content", None) or []:
        text = getattr(content, "text", None)
        if text:
            lines.extend(str(text).replace("\r", "").rstrip("\n").split("\n"))
    return [line for line in lines if line.strip()]


def _turn_recap(calls: list[blocks.ToolStatusBlock]) -> str:
    """vx's recap of a turn: files changed, then the commands it ran."""
    edits = [call for call in calls if call.category in ("edit", "write")]
    commands = [call for call in calls if call.category == "command"]
    parts: list[str] = []
    if edits:
        added = sum(getattr(call, "added", 0) for call in edits)
        removed = sum(getattr(call, "removed", 0) for call in edits)
        text = f"{len(edits)} file{'s' if len(edits) > 1 else ''} changed"
        if added or removed:
            text += f" +{added} -{removed}"
        parts.append(text)
    if commands:
        parts.append(f"ran {len(commands)} command{'s' if len(commands) > 1 else ''}")
    if not parts:
        reads = [call for call in calls if call.category == "read"]
        if reads:
            parts.append(f"explored {len(reads)} file{'s' if len(reads) > 1 else ''}")
    if not parts:
        return ""
    recap = " · ".join(parts)
    return recap[:1].upper() + recap[1:]


#: A streaming patch stops at this many rows: the block is a preview of what is
#: arriving, and the finished diff replaces it with real line numbers.
STREAM_MAX_ROWS = 120
#: Files shown while several are being written; the rest land with the result.
STREAM_MAX_OPS = 3


def _stream_patch_sections(
    args: dict[str, Any],
) -> list[tuple[str, list[tuple[str, str, str]], int, int]]:
    """A patch that is still arriving, as ``(path, rows, added, removed)`` per op.

    The arguments are a search/replace patch, not a unified diff, so the rows
    have no line numbers yet: the text is known and the place in the file is
    not. Numbers arrive with the tool's own diff when the patch lands.
    """
    ops = args.get("ops", args.get("edits", []))
    if isinstance(ops, dict):
        ops = [ops]
    if not isinstance(ops, list):
        return []
    sections: list[tuple[str, list[tuple[str, str, str]], int, int]] = []
    for op in ops[:STREAM_MAX_OPS]:
        if not isinstance(op, dict):
            continue
        path = str(op.get("path", op.get("file_path", "")) or "")
        rows: list[tuple[str, str, str]] = []
        new_file = op.get("new_file_content")
        if isinstance(new_file, str) and new_file:
            rows = [("+", "", line) for line in _split_patch_text(new_file)]
        else:
            for key, symbol in (("old_str", "-"), ("new_str", "+")):
                text = op.get(key)
                if isinstance(text, str) and text:
                    rows.extend((symbol, "", line) for line in _split_patch_text(text))
            insert = op.get("insert_line")
            appended = op.get("new_str")
            if insert and isinstance(appended, str) and appended and not rows:
                rows = [("+", "", line) for line in _split_patch_text(appended)]
        if not rows:
            continue
        added = sum(1 for op_sign, _ln, _text in rows if op_sign == "+")
        removed = sum(1 for op_sign, _ln, _text in rows if op_sign == "-")
        sections.append((path, rows[-STREAM_MAX_ROWS:], added, removed))
    return sections


def _split_patch_text(text: str) -> list[str]:
    """The lines written so far; a trailing newline means none is half-written."""
    lines = text.split("\n")
    if text.endswith("\n"):
        lines.pop()
    return lines


def _parse_args(args: Any) -> dict:
    """Parse tool args from string or dict."""
    if isinstance(args, dict):
        return args
    if isinstance(args, str):
        try:
            import json

            return json.loads(args) if args.strip().startswith("{") else {"value": args}
        except Exception:  # noqa: BLE001
            return {"value": args}
    return {}


def _populate_tool_block_args(block: blocks.Block, tool_name: str, args: Any) -> None:
    """Populate specialized block fields from tool arguments."""
    a = _parse_args(args)
    if isinstance(block, blocks.ReadToolStatus):
        path = a.get("path", a.get("file_path", a.get("filename", "")))
        if path:
            block.path = str(path)
        block.start_line = int(a.get("start_line", a.get("line", a.get("offset", 0))))
        block.end_line = int(a.get("end_line", a.get("limit", 0)))
        block.total_lines = int(a.get("total_lines", 0))
        block.is_dir = bool(a.get("is_dir", False))
    elif isinstance(block, blocks.BashToolStatus):
        cmd = a.get("command", a.get("cmd", a.get("value", "")))
        if cmd:
            block.command = str(cmd)
    elif isinstance(block, blocks.ApplyPatchToolStatus):
        ops = a.get("ops", a.get("edits", []))
        paths = [
            str(op.get("path", "")).strip()
            for op in ops
            if isinstance(op, dict) and str(op.get("path", "")).strip()
        ]
        if paths:
            block.path = paths[0]
            block.files = len(dict.fromkeys(paths))
        else:
            path = a.get("path", a.get("file_path", ""))
            if path:
                block.path = str(path)
    elif isinstance(block, blocks.GrepToolStatus):
        pattern = a.get("pattern", a.get("query", a.get("regex", a.get("search", ""))))
        if pattern:
            block.pattern = str(pattern)
        path = a.get("path", a.get("directory", a.get("root_dir", "")))
        if path:
            block.path = str(path)
    elif isinstance(block, blocks.SearchToolStatus):
        pattern = a.get("pattern", a.get("query", a.get("search", "")))
        patterns = a.get("patterns")
        if not pattern and isinstance(patterns, list) and patterns:
            pattern = "|".join(str(part) for part in patterns if str(part).strip())
        if pattern:
            block.pattern = str(pattern)
        mode = a.get("mode")
        if isinstance(mode, str) and mode:
            block.mode = (
                "files" if mode.lower() in ("files", "file", "paths", "list") else "content"
            )
        scope = a.get("path", a.get("dir", a.get("directory", "")))
        if scope:
            block.scope = str(scope)
        glob = a.get("glob", a.get("include", ""))
        if glob:
            block.glob = str(glob)
    elif isinstance(block, blocks.WebToolStatus):
        mode = a.get("mode")
        if isinstance(mode, str) and mode:
            block.mode = mode.lower()
        query = a.get("query", a.get("search", ""))
        if query:
            block.query = str(query)
        url = a.get("url", a.get("link", ""))
        if url:
            block.url = str(url)
        if block.mode == "fetch" and not block.url and block.query:
            # One field carries both jobs: the payload says which mode reads it.
            block.url, block.query = block.query, ""
    elif isinstance(block, blocks.ToolStatus):
        # Generic fallback. The target is taken again on the finished call,
        # because a streamed argument arrives in pieces: the first parse of
        # {"name": "ctx-tmux-test"} sees "ctx" and would keep it otherwise.
        target = _tool_target(tool_name, args)
        if target:
            block.target = target


def _populate_tool_block_display(block: blocks.Block, display: str) -> None:
    """Fill in display text on specialized blocks if their main field is empty."""
    if isinstance(block, blocks.ReadToolStatus) and not block.path:
        block.path = display
    elif isinstance(block, blocks.BashToolStatus) and not block.command:
        block.command = display
    elif isinstance(block, blocks.ApplyPatchToolStatus) and not block.path:
        # A multi-op call's display is a joined path list, which is not a target.
        if ", " not in display:
            block.path = display
    elif isinstance(block, blocks.GrepToolStatus) and not block.pattern:
        block.pattern = display
    elif isinstance(block, blocks.WebToolStatus) and not block.query and not block.url:
        block.query = display
    elif isinstance(block, blocks.ToolStatus) and not block.target:
        block.target = display


def _short(text: str, limit: int = 70) -> str:
    flat = " ".join(str(text).split())
    return flat[: limit - 1] + "…" if len(flat) > limit else flat


def _strip_markup(text: str) -> str:
    return ansi.strip_ansi(ansi.markup_to_ansi(str(text)))


def _tool_target(name: str, args: Any) -> str:
    """A short vx-style target: ``src/app.py``, ``zig build``, a pattern…"""
    if isinstance(args, str):
        try:
            import json

            args = json.loads(args) if args.strip().startswith("{") else {"value": args}
        except Exception:  # noqa: BLE001
            args = {"value": args}
    if not isinstance(args, dict):
        return ""
    for key in (
        "path",
        "file_path",
        "filename",
        "command",
        "cmd",
        "pattern",
        "query",
        "url",
        "label",
        "name",
        "value",
    ):
        value = args.get(key)
        if isinstance(value, str) and value.strip():
            return _short(value.strip(), 70)
    return ""


def _name_rank(prefix: str, name: str) -> int | None:
    """0 exact, 1 prefix, 2 substring, 3 subsequence, ``None`` no name match."""
    if not prefix:
        return 0
    if name == prefix:
        return 0
    if name.startswith(prefix):
        return 1
    if prefix in name:
        return 2
    position = 0
    for char in name:
        if position < len(prefix) and char == prefix[position]:
            position += 1
    return 3 if position == len(prefix) else None


def _skill_source(path: str, cwd: str) -> str:
    """vx labels a skill by where it was found (``global .agents``...)."""
    if not path:
        return ""
    absolute = os.path.abspath(path)
    parts = absolute.split(os.sep)
    scope = "workspace" if absolute.startswith(os.path.abspath(cwd)) else "global"
    for marker in (".agents", ".claude", ".codex", ".opencode", ".ctx"):
        if marker in parts:
            return f"{scope} {marker}"
    return f"{scope} skills/"


#: cwd -> (label, monotonic fetch time). The last good label survives a
#: refresh: ``git status`` takes tens of ms, and blanking the hint row for that
#: long every couple of seconds is a visible flicker in the bottom bar.
_BRANCH_STATE: dict[str, tuple[str | None, float]] = {}
_BRANCH_PENDING: set[str] = set()
_BRANCH_TTL = 2.0


def _git_branch(cwd: str) -> str | None:
    """The branch name, with ``*`` when the working tree has uncommitted work."""
    key = os.path.abspath(cwd)
    state = _BRANCH_STATE.get(key)
    now = time.monotonic()
    if state is not None and now - state[1] < _BRANCH_TTL:
        return state[0]
    if key not in _BRANCH_PENDING:
        _BRANCH_PENDING.add(key)
        threading.Thread(target=_fetch_branch, args=(key,), daemon=True).start()
    return state[0] if state is not None else None


def _fetch_branch(cwd: str) -> None:
    try:
        label = _read_git_branch(cwd)
    finally:
        _BRANCH_PENDING.discard(cwd)
    prior = _BRANCH_STATE.get(cwd)
    # A failed read keeps the last good label rather than blinking the hint row;
    # the timestamp still refreshes so the next try comes a TTL later.
    if label is not None or prior is None:
        _BRANCH_STATE[cwd] = (label, time.monotonic())
    else:
        _BRANCH_STATE[cwd] = (prior[0], time.monotonic())
    if len(_BRANCH_STATE) > 64:
        _BRANCH_STATE.clear()


def _read_git_branch(cwd: str) -> str | None:
    try:
        import subprocess

        out = subprocess.run(
            ["git", "status", "--porcelain=v1", "--branch"],
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=0.35,
        )
        if out.returncode != 0:
            return None
        lines = out.stdout.splitlines()
        if not lines or not lines[0].startswith("## "):
            return None
        head = lines[0][3:].strip()
        # "main...origin/main [ahead 1]" -> "main"
        branch = head.split("...")[0].split(" ")[0]
        if not branch or branch == "HEAD" or branch.startswith("No commits"):
            return None
        return branch + ("*" if len(lines) > 1 else "")
    except Exception:  # noqa: BLE001
        return None
