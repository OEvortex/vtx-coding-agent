import contextlib
import logging
import os
import shutil
import tempfile
from contextvars import ContextVar
from copy import deepcopy
from datetime import datetime
from importlib import resources
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, get_args

import yaml
from pydantic import BaseModel, Field, ValidationError, field_validator, model_validator

from ctx.core.harness_config import apply_harness_settings

if TYPE_CHECKING:
    pass


def _get_theme_ids() -> list[str]:
    try:
        from ctx.core.themes import get_theme_ids

        return get_theme_ids()
    except Exception:
        return []


def _get_theme(name: str) -> Any:
    try:
        from ctx.core.themes import get_theme

        return get_theme(name)
    except Exception:
        return None


CONFIG_DIR_NAME: str = "ctx"

OnOverflowMode = Literal["continue", "pause"]
AuthMode = Literal["auto", "required", "none"]
PermissionMode = Literal["prompt", "auto"]
NotificationMode = Literal["on", "off"]
PERMISSION_MODES: tuple[PermissionMode, ...] = get_args(PermissionMode)
NOTIFICATION_MODES: tuple[NotificationMode, ...] = get_args(NotificationMode)


# =================================================================================================
# Persisted Config Schema and Defaults
# =================================================================================================


def _load_default_config_yaml() -> dict[str, Any]:
    import yaml

    content = (
        resources.files("ctx.core.defaults").joinpath("config.yml").read_text(encoding="utf-8")
    )
    return yaml.safe_load(content) or {}


_DEFAULT_CONFIG_DATA = _load_default_config_yaml()
CURRENT_CONFIG_VERSION = int(_DEFAULT_CONFIG_DATA.get("meta", {}).get("config_version", 13))


_config_var: ContextVar["Config | None"] = ContextVar("ctx_config", default=None)
_config_warnings: list[str] = []

log = logging.getLogger("ai.config")


class MetaConfig(BaseModel):
    config_version: int = CURRENT_CONFIG_VERSION


ThinkingLinesOption = Literal["1", "2", "3", "4", "5", "none"]
THINKING_LINES_OPTIONS: tuple[ThinkingLinesOption, ...] = get_args(ThinkingLinesOption)


class UIConfig(BaseModel):
    theme: str = "gruvbox-dark"
    # When true, finalized thinking blocks are collapsed to a single line summary.
    # Set to false to always show the full thinking content.
    collapse_thinking: bool = True
    # Number of lines to show when thinking is collapsed. "none" means no truncation.
    thinking_lines: ThinkingLinesOption = "1"
    # When true, tool icon and name use badge label color on success.
    colored_tool_badge: bool = True
    # Show the list of keyboard shortcuts in the welcome section on launch.
    # Set to false to hide the shortcuts panel.
    show_welcome_shortcuts: bool = True
    # Models hidden from the /model picker. Use a provider name ("github-copilot")
    # to hide all its models, or "provider:model" to hide a specific model.
    # Hidden models remain usable via config defaults or session resume.
    hidden_models: list[str] = []
    # When true, each burst of thoughts/tools is summarized in its own row
    # before the commentary block that follows it.
    merged_turn_summary: bool = True
    # When true, thoughts and tools are collapsed after a turn completes.
    collapse_after_turn: bool = True
    # Provider slug whose models appear in the /model picker. Empty (default)
    # shows every provider; a non-empty slug restricts the picker to that one
    # provider. Pick via the /provider dropdown (or set directly).
    model_provider_filter: str = ""

    @field_validator("theme")
    @classmethod
    def _validate_theme(cls, value: str) -> str:
        valid_ids = _get_theme_ids()
        if valid_ids and value not in valid_ids:
            raise ValueError(f"Unknown theme: {value}")
        return value

    @property
    def colors(self) -> Any:
        return _get_theme(self.theme).colors


class SystemPromptConfig(BaseModel):
    git_context: bool = False
    ponytail: bool = False
    todo_context: bool = False


class AuthConfig(BaseModel):
    openai_compat: AuthMode = "auto"
    anthropic_compat: AuthMode = "auto"


class TLSConfig(BaseModel):
    insecure_skip_verify: bool = False


class LLMConfig(BaseModel):
    default_provider: str
    default_model: str
    default_base_url: str = ""
    default_thinking_level: str
    system_prompt: SystemPromptConfig
    tool_call_idle_timeout_seconds: float = 180
    request_timeout_seconds: float = 600
    auth: AuthConfig = AuthConfig()
    tls: TLSConfig = TLSConfig()


class CompactionConfig(BaseModel):
    on_overflow: OnOverflowMode = "continue"
    threshold_percent: float = 80.0
    #: Output budget for the summary request (openclaude reserves 20k).
    summary_max_tokens: int = 20_000
    #: Recent messages preserved verbatim after the summary.
    keep_recent_tokens: int = 12_000
    keep_max_tokens: int = 40_000
    min_text_messages: int = 5
    prune_tool_results: bool = True
    tool_results_to_keep: int = 3


class AgentConfig(BaseModel):
    max_turns: int = 500
    default_context_window: int = 200000


class PermissionsConfig(BaseModel):
    mode: PermissionMode = "prompt"


class NotificationsConfig(BaseModel):
    enabled: bool = False
    volume: float = Field(default=0.5, ge=0.0, le=1.0)


class RecapConfig(BaseModel):
    """Automatic idle session recap (drafted by the current model)."""

    enabled: bool = True
    idle_seconds: float = Field(default=60, ge=5)


class SessionRetentionConfig(BaseModel):
    """Automatic cleanup of old session logs.

    Token usage is folded into the ledger in ``ctx.db`` before a session is removed,
    so pruning never costs you the lifetime figures ``/usage`` reports.
    """

    enabled: bool = True
    #: Untouched for longer than this before a file is eligible. ``0`` disables
    #: the age gate, leaving only the ``keep_recent`` floor.
    max_age_days: int = Field(default=90, ge=0)
    #: The newest N sessions per project directory always survive.
    keep_recent: int = Field(default=20, ge=0)


class LastSelectedConfig(BaseModel):
    model_id: str | None = None
    provider: str | None = None
    thinking_level: str | None = None
    agent: str | None = None


class RecentModelsEntry(BaseModel):
    provider: str
    model_id: str


class RecentModelsConfig(BaseModel):
    entries: list[RecentModelsEntry] = Field(default_factory=list)

    @model_validator(mode="before")
    @classmethod
    def _drop_invalid_entries(cls, data: Any) -> Any:
        # Tolerate corrupt entries (e.g. model_id: null) that older writes
        # or manual edits may have produced, instead of failing config load.
        if isinstance(data, dict) and isinstance(data.get("entries"), list):
            data = {
                **data,
                "entries": [
                    e for e in data["entries"] if isinstance(e, dict) and e.get("model_id")
                ],
            }
        return data


class AgentsConfig(BaseModel):
    """Switchable handoff agents configuration.

    ``default`` is the name of the agent to activate at session start when
    no ``--agent`` flag is passed and ``CTX_AGENT`` is unset. Empty string
    (default) means "no agent active".

    ``switch_mode`` controls how Shift+Tab / ``/agent <name>`` behaves:

    * ``"lock"`` (default): the active agent is set at session start;
      switching via the TUI/CLI starts a new session JSONL preserving
      lineage. Cheap and predictable.
    * ``"hot"``: switching re-renders the system prompt + tools in place
      on the next turn. Experimental; the model may see a discontinuity.
    """

    default: str = ""
    switch_mode: str = "lock"  # "lock" | "hot"
    # Extra agent-file paths (project-local or global). Mirrors
    # ``extensions:`` for the extension system. Files in
    # ``<cwd>/.ctx/agent/`` and ``~/.ctx/agent/`` are always discovered.
    files: list[str] = Field(default_factory=list)


class TaskConfig(BaseModel):
    """Concurrency limits for the ``Task`` tool's sub-agents.

    Sub-agent *profiles* are not configurable here: a ``subagent_type`` is
    resolved against the user-defined agents in ``.ctx/agent/<name>.py``
    (the :class:`~ctx.agents.AgentRegistry`), and an unknown name falls back
    to a bare default sub-agent with the parent's tool surface.

    ``max_concurrent`` caps how many sub-agents run at once. Everything above
    the cap waits in a FIFO queue instead of piling onto the same provider, so
    the TUI can honestly report how many agents are running versus queued.
    ``0`` disables the cap.
    """

    max_concurrent: int = Field(default=4, ge=0)


class ToolExecConfig(BaseModel):
    """How the turn runner executes a batch of tool calls.

    ``parallel`` lets independent, side-effect-free reads (``read``, ``grep``,
    ``find``, ``web``) run concurrently instead of one after another. Mutating,
    interactive, and shared-state tools stay serial and ordered. ``max_parallel``
    caps the batch width so a wide fan-out does not open dozens of file handles at
    once. The model still waits for the entire batch before its next turn.
    """

    parallel: bool = True
    max_parallel: int = Field(default=8, ge=1)


class ConfigSchema(BaseModel):
    meta: MetaConfig
    llm: LLMConfig
    ui: UIConfig
    compaction: CompactionConfig
    agent: AgentConfig
    permissions: PermissionsConfig
    notifications: NotificationsConfig = NotificationsConfig()
    recap: RecapConfig = RecapConfig()
    session_retention: SessionRetentionConfig = SessionRetentionConfig()
    last_selected: LastSelectedConfig = LastSelectedConfig()
    recent_models: RecentModelsConfig = RecentModelsConfig()
    # User-configured extension paths (file or package). Auto-discovered
    # directories (``.ctx/extensions/`` and ``~/.ctx/agent/extensions/``)
    # are always loaded in addition to this list unless ``--no-extensions``
    # is passed on the CLI.
    extensions: list[str] = Field(default_factory=list)
    # Switchable handoff agents (``.ctx/agent/<name>.py``).
    agents: AgentsConfig = AgentsConfig()
    # Sub-agent concurrency for the ``Task`` tool.
    task: TaskConfig = TaskConfig()
    # Parallel execution of independent read-only tool calls in one turn.
    tools: ToolExecConfig = ToolExecConfig()


# =================================================================================================
# Runtime Config Accessors
# =================================================================================================


class _BinariesConfig:
    def __init__(self, binaries: set[str]) -> None:
        self._binaries = binaries

    def has(self, binary: str) -> bool:
        return binary in self._binaries

    @property
    def rg(self) -> bool:
        return "rg" in self._binaries

    @property
    def fd(self) -> bool:
        return "fd" in self._binaries

    @property
    def gh(self) -> bool:
        return "gh" in self._binaries


class Config:
    def __init__(self, data: dict[str, Any]) -> None:
        merged = self.merge_with_defaults(data)
        self._parsed = ConfigSchema.model_validate(merged)

    @staticmethod
    def deep_merge(base: dict[str, Any], overrides: dict[str, Any]) -> dict[str, Any]:
        merged = deepcopy(base)
        for key, value in overrides.items():
            current_value = merged.get(key)
            if isinstance(current_value, dict) and isinstance(value, dict):
                merged[key] = Config.deep_merge(current_value, value)
            else:
                merged[key] = deepcopy(value)
        return merged

    @staticmethod
    def _apply_legacy_key_shims(data: dict[str, Any]) -> dict[str, Any]:
        normalized_data = deepcopy(data)

        llm = normalized_data.get("llm")
        if isinstance(llm, dict):
            legacy_prompt = llm.get("system_prompt")
            if isinstance(legacy_prompt, str):
                llm["system_prompt"] = {}

            legacy_git_context = llm.pop("system_prompt_git_context", None)
            if isinstance(legacy_git_context, bool):
                system_prompt = llm.get("system_prompt")
                if not isinstance(system_prompt, dict):
                    system_prompt = {}
                    llm["system_prompt"] = system_prompt
                system_prompt.setdefault("git_context", legacy_git_context)

        return normalized_data

    @staticmethod
    def merge_with_defaults(data: dict[str, Any]) -> dict[str, Any]:
        normalized_data = Config._apply_legacy_key_shims(data)
        return Config.deep_merge(_DEFAULT_CONFIG_DATA, normalized_data)

    @property
    def llm(self) -> LLMConfig:
        return self._parsed.llm

    @property
    def ui(self) -> UIConfig:
        return self._parsed.ui

    @property
    def compaction(self) -> CompactionConfig:
        return self._parsed.compaction

    @property
    def agent(self) -> AgentConfig:
        return self._parsed.agent

    @property
    def permissions(self) -> PermissionsConfig:
        return self._parsed.permissions

    @property
    def notifications(self) -> NotificationsConfig:
        return self._parsed.notifications

    @property
    def recap(self) -> RecapConfig:
        return self._parsed.recap

    @property
    def session_retention(self) -> SessionRetentionConfig:
        return self._parsed.session_retention

    @property
    def binaries(self) -> _BinariesConfig:
        return _BinariesConfig(AVAILABLE_BINARIES)

    @property
    def extensions(self) -> list[str]:
        return self._parsed.extensions

    @property
    def agents(self) -> AgentsConfig:
        return self._parsed.agents

    @property
    def task(self) -> TaskConfig:
        return self._parsed.task

    @property
    def tools(self) -> ToolExecConfig:
        return self._parsed.tools


# =================================================================================================
# Persisted Config IO, Migration, and Serialization
# =================================================================================================


def get_config_dir() -> Path:
    from ctx.core.paths import get_config_dir as _get_config_dir

    return _get_config_dir()


def get_agents_dir() -> Path:
    from ctx.core.paths import get_agents_dir as _get_agents_dir

    return _get_agents_dir()


def _ensure_config_file() -> Path:
    config_dir = get_config_dir()
    config_file = config_dir / "config.yml"

    if not config_file.exists():
        config_dir.mkdir(parents=True, exist_ok=True)
        import yaml

        defaults = Config._apply_legacy_key_shims(_load_default_config_yaml())
        config_file.write_text(yaml.dump(defaults, default_flow_style=False), encoding="utf-8")

    return config_file


def _record_config_warning(message: str) -> None:
    _config_warnings.append(message)
    log.warning(message)


def consume_config_warnings() -> list[str]:
    warnings = _config_warnings.copy()
    _config_warnings.clear()
    return warnings


def _detect_available_binaries() -> set[str]:
    binaries = {"rg", "fd", "gh"}
    available = set()
    bin_dir = get_config_dir() / "bin"

    for binary in binaries:
        if shutil.which(binary) or (bin_dir / binary).exists():
            available.add(binary)

    return available


def _get_config_version(data: dict[str, Any]) -> int:
    meta = data.get("meta")
    if not isinstance(meta, dict):
        return 0
    version = meta.get("config_version")
    if isinstance(version, int) and version >= 0:
        return version
    return 0


def _migrate_v0_to_v1(data: dict[str, Any]) -> dict[str, Any]:
    migrated = Config._apply_legacy_key_shims(data)
    meta = migrated.get("meta")
    if not isinstance(meta, dict):
        migrated["meta"] = {"config_version": 1}
    else:
        meta["config_version"] = 1
    return migrated


def _migrate_v1_to_v2(data: dict[str, Any]) -> dict[str, Any]:
    migrated = Config._apply_legacy_key_shims(data)
    meta = migrated.get("meta")
    if not isinstance(meta, dict):
        migrated["meta"] = {"config_version": 2}
    else:
        meta["config_version"] = 2
    return migrated


def _migrate_v2_to_v3(data: dict[str, Any]) -> dict[str, Any]:
    migrated = Config._apply_legacy_key_shims(data)
    ui = migrated.get("ui")
    if not isinstance(ui, dict):
        ui = {}
        migrated["ui"] = ui

    ui["theme"] = "gruvbox-dark"
    ui.pop("colors", None)

    meta = migrated.get("meta")
    if not isinstance(meta, dict):
        migrated["meta"] = {"config_version": 3}
    else:
        meta["config_version"] = 3
    return migrated


def _migrate_v3_to_v4(data: dict[str, Any]) -> dict[str, Any]:
    migrated = Config._apply_legacy_key_shims(data)
    llm = migrated.get("llm")
    if not isinstance(llm, dict):
        llm = {}
        migrated["llm"] = llm

    auth = llm.get("auth")
    if not isinstance(auth, dict):
        auth = {}
        llm["auth"] = auth

    auth.setdefault("openai_compat", "auto")
    auth.setdefault("anthropic_compat", "auto")

    meta = migrated.get("meta")
    if not isinstance(meta, dict):
        migrated["meta"] = {"config_version": 4}
    else:
        meta["config_version"] = 4
    return migrated


def _migrate_v4_to_v5(data: dict[str, Any]) -> dict[str, Any]:
    migrated = Config._apply_legacy_key_shims(data)
    notifications = migrated.get("notifications")
    if not isinstance(notifications, dict):
        notifications = {}
        migrated["notifications"] = notifications

    notifications.setdefault("volume", 0.5)

    meta = migrated.get("meta")
    if not isinstance(meta, dict):
        migrated["meta"] = {"config_version": 5}
    else:
        meta["config_version"] = 5
    return migrated


def _migrate_v5_to_v6(data: dict[str, Any]) -> dict[str, Any]:
    migrated = Config._apply_legacy_key_shims(data)
    llm = migrated.get("llm")
    if not isinstance(llm, dict):
        llm = {}
        migrated["llm"] = llm

    system_prompt = llm.get("system_prompt")
    if not isinstance(system_prompt, dict):
        system_prompt = {}
        llm["system_prompt"] = system_prompt

    system_prompt.pop("content", None)
    system_prompt["git_context"] = _DEFAULT_CONFIG_DATA["llm"]["system_prompt"]["git_context"]

    meta = migrated.get("meta")
    if not isinstance(meta, dict):
        migrated["meta"] = {"config_version": 6}
    else:
        meta["config_version"] = 6
    return migrated


def _migrate_v6_to_v7(data: dict[str, Any]) -> dict[str, Any]:
    """Add the ``extensions:`` list. Pre-v7 users get an empty default.

    The first attempt at this migration used ``{paths: [...]}`` (a dict).
    We now use a flat list, so we coerce the old shape to its ``paths`` value
    if present.
    """
    migrated = Config._apply_legacy_key_shims(data)
    extensions = migrated.get("extensions")
    if isinstance(extensions, dict):
        # Legacy v7-with-dict shape: pull out the list.
        if isinstance(extensions.get("paths"), list):
            migrated["extensions"] = list(extensions["paths"])
        else:
            migrated["extensions"] = []
    elif not isinstance(extensions, list):
        migrated["extensions"] = []

    meta = migrated.get("meta")
    if not isinstance(meta, dict):
        migrated["meta"] = {"config_version": 7}
    else:
        meta["config_version"] = 7
    return migrated


def _migrate_v7_to_v8(data: dict[str, Any]) -> dict[str, Any]:
    """Add the ``ui.model_provider_filter`` field. Pre-v8 users get an empty string."""
    migrated = Config._apply_legacy_key_shims(data)
    ui = migrated.get("ui")
    if not isinstance(ui, dict):
        ui = {}
        migrated["ui"] = ui

    if not isinstance(ui.get("model_provider_filter"), str):
        ui["model_provider_filter"] = ""

    meta = migrated.get("meta")
    if not isinstance(meta, dict):
        migrated["meta"] = {"config_version": 8}
    else:
        meta["config_version"] = 8
    return migrated


def _migrate_v8_to_v9(data: dict[str, Any]) -> dict[str, Any]:
    """Add the ``agents:`` block and ``last_selected.agent``.

    Pre-v9 users get an empty default (no agent active at session start).
    """
    migrated = Config._apply_legacy_key_shims(data)

    # Top-level agents block.
    agents = migrated.get("agents")
    if not isinstance(agents, dict):
        agents = {}
        migrated["agents"] = agents
    agents.setdefault("default", "")
    agents.setdefault("switch_mode", "lock")
    if not isinstance(agents.get("files"), list):
        agents["files"] = []

    # last_selected.agent (per-session agent name).
    last_selected = migrated.get("last_selected")
    if not isinstance(last_selected, dict):
        last_selected = {}
        migrated["last_selected"] = last_selected
    if "agent" not in last_selected:
        last_selected["agent"] = None

    meta = migrated.get("meta")
    if not isinstance(meta, dict):
        migrated["meta"] = {"config_version": 9}
    else:
        meta["config_version"] = 9
    return migrated


def _migrate_v9_to_v10(data: dict[str, Any]) -> dict[str, Any]:
    """No-op migration. Sub-agent presets removed."""
    migrated = Config._apply_legacy_key_shims(data)

    meta = migrated.get("meta")
    if not isinstance(meta, dict):
        meta = {"config_version": 10}
        migrated["meta"] = meta
    else:
        meta["config_version"] = 10
    return migrated


def _migrate_v10_to_v11(data: dict[str, Any]) -> dict[str, Any]:
    """No-op migration. Goal config removed."""
    migrated = Config._apply_legacy_key_shims(data)

    meta = migrated.get("meta")
    if not isinstance(meta, dict):
        migrated["meta"] = {"config_version": 11}
    else:
        meta["config_version"] = 11
    return migrated


def _migrate_v11_to_v12(data: dict[str, Any]) -> dict[str, Any]:
    """Add the ``recent_models`` block. Pre-v12 users get an empty list."""
    migrated = Config._apply_legacy_key_shims(data)

    recent = migrated.get("recent_models")
    if not isinstance(recent, dict):
        recent = {}
        migrated["recent_models"] = recent
    if not isinstance(recent.get("entries"), list):
        recent["entries"] = []

    meta = migrated.get("meta")
    if not isinstance(meta, dict):
        migrated["meta"] = {"config_version": 12}
    else:
        meta["config_version"] = 12
    return migrated


def _migrate_v12_to_v13(data: dict[str, Any]) -> dict[str, Any]:
    """Add the ``mode`` field. Pre-v13 users get ``tool_first``."""
    migrated = Config._apply_legacy_key_shims(data)

    mode = migrated.get("mode")
    if mode not in ("tool_first", "rlm"):
        migrated["mode"] = "tool_first"

    meta = migrated.get("meta")
    if not isinstance(meta, dict):
        migrated["meta"] = {"config_version": 13}
    else:
        meta["config_version"] = 13
    return migrated


def _migrate_v13_to_v14(data: dict[str, Any]) -> dict[str, Any]:
    """Retire the REPL-first mode.

    ``rlm`` became ``code_first`` in this step, and both are gone: the RLM kernel
    was replaced by :mod:`ctx.codemode`, a confined sandbox rather than
    a persistent one, and that left no runtime mode to select. The key is
    dropped rather than normalised, so a stale ``mode:`` line cannot sit in a
    config suggesting a choice that no longer exists.
    """
    migrated = dict(data)
    migrated.pop("mode", None)

    meta = migrated.get("meta")
    if not isinstance(meta, dict):
        migrated["meta"] = {"config_version": 14}
    else:
        meta["config_version"] = 14
    return migrated


def _migrate_v14_to_v15(data: dict[str, Any]) -> dict[str, Any]:
    """Drop ``task.subagent_presets`` and add ``task.max_concurrent``.

    Sub-agent profiles now come only from ``.ctx/agent/<name>.py``, so a
    config carrying the old preset list loses it — leaving it in place would
    suggest a knob that no longer exists.
    """
    migrated = dict(data)

    task = migrated.get("task")
    if not isinstance(task, dict):
        task = {}
        migrated["task"] = task
    task.pop("subagent_presets", None)
    if not isinstance(task.get("max_concurrent"), int) or task["max_concurrent"] < 0:
        task["max_concurrent"] = 4

    meta = migrated.get("meta")
    if not isinstance(meta, dict):
        migrated["meta"] = {"config_version": 15}
    else:
        meta["config_version"] = 15
    return migrated


def _migrate_v15_to_v16(data: dict[str, Any]) -> dict[str, Any]:
    """Drop the ``refine`` block.

    Continual-harness refinement went with the RLM kernel: the harness it wrote
    to, the ``refine`` tool, ``/refine``, and the auto-refine turn gate are all
    gone. The block is removed rather than ignored, for the same reason
    ``mode`` was in v14 -- a stale knob reads as a live one.
    """
    migrated = dict(data)
    migrated.pop("refine", None)

    meta = migrated.get("meta")
    if not isinstance(meta, dict):
        migrated["meta"] = {"config_version": 16}
    else:
        meta["config_version"] = 16
    return migrated


def _migrate_v16_to_v17(data: dict[str, Any]) -> dict[str, Any]:
    """Add the ``session_retention`` block.

    Old session logs now get pruned, and their token usage survives in
    the usage ledger; a pre-v17 config has no opinion on that yet, so it
    gets the documented defaults.
    """
    migrated = dict(data)

    retention = migrated.get("session_retention")
    if not isinstance(retention, dict):
        retention = {}
        migrated["session_retention"] = retention
    retention.setdefault("enabled", True)
    if not isinstance(retention.get("max_age_days"), int) or retention["max_age_days"] < 0:
        retention["max_age_days"] = 90
    if not isinstance(retention.get("keep_recent"), int) or retention["keep_recent"] < 0:
        retention["keep_recent"] = 20

    meta = migrated.get("meta")
    if not isinstance(meta, dict):
        migrated["meta"] = {"config_version": 17}
    else:
        meta["config_version"] = 17
    return migrated


def _migrate_config_data(data: dict[str, Any]) -> tuple[dict[str, Any], int, int, bool]:
    original = deepcopy(data)
    current_version = _get_config_version(original)
    migrated = deepcopy(original)

    while current_version < CURRENT_CONFIG_VERSION:
        if current_version == 0:
            migrated = _migrate_v0_to_v1(migrated)
            current_version = 1
            continue
        if current_version == 1:
            migrated = _migrate_v1_to_v2(migrated)
            current_version = 2
            continue
        if current_version == 2:
            migrated = _migrate_v2_to_v3(migrated)
            current_version = 3
            continue
        if current_version == 3:
            migrated = _migrate_v3_to_v4(migrated)
            current_version = 4
            continue
        if current_version == 4:
            migrated = _migrate_v4_to_v5(migrated)
            current_version = 5
            continue
        if current_version == 5:
            migrated = _migrate_v5_to_v6(migrated)
            current_version = 6
            continue
        if current_version == 6:
            migrated = _migrate_v6_to_v7(migrated)
            current_version = 7
            continue
        if current_version == 7:
            migrated = _migrate_v7_to_v8(migrated)
            current_version = 8
            continue
        if current_version == 8:
            migrated = _migrate_v8_to_v9(migrated)
            current_version = 9
            continue
        if current_version == 9:
            migrated = _migrate_v9_to_v10(migrated)
            current_version = 10
            continue
        if current_version == 10:
            migrated = _migrate_v10_to_v11(migrated)
            current_version = 11
            continue
        if current_version == 11:
            migrated = _migrate_v11_to_v12(migrated)
            current_version = 12
            continue
        if current_version == 12:
            migrated = _migrate_v12_to_v13(migrated)
            current_version = 13
            continue
        if current_version == 13:
            migrated = _migrate_v13_to_v14(migrated)
            current_version = 14
            continue
        if current_version == 14:
            migrated = _migrate_v14_to_v15(migrated)
            current_version = 15
            continue
        if current_version == 15:
            migrated = _migrate_v15_to_v16(migrated)
            current_version = 16
            continue
        if current_version == 16:
            migrated = _migrate_v16_to_v17(migrated)
            current_version = 17
            continue
        break

    migrated_version = _get_config_version(migrated)
    did_migrate = migrated != original
    return migrated, _get_config_version(original), migrated_version, did_migrate


def _serialize_config_yaml(data: dict[str, Any]) -> str:
    import yaml

    return yaml.dump(data, default_flow_style=False, allow_unicode=True, sort_keys=False) + "\n"


def _atomic_write_text(path: Path, content: str) -> None:
    fd, tmp_name = tempfile.mkstemp(prefix=f"{path.name}.", suffix=".tmp", dir=path.parent)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(content)
        os.replace(tmp_path, path)
    except Exception:
        with contextlib.suppress(FileNotFoundError):
            tmp_path.unlink()
        raise


def _backup_and_write_migrated_config(config_file: Path, data: dict[str, Any]) -> Path:
    timestamp = datetime.now().strftime("%Y%m%d%H%M%S")
    backup_path = config_file.with_name(f"{config_file.name}.bak.{timestamp}")
    shutil.copy2(config_file, backup_path)
    _atomic_write_text(config_file, _serialize_config_yaml(data))
    return backup_path


# =================================================================================================
# Runtime Environment Capabilities
# TODO: Consider moving runtime capability detection and caching to a dedicated runtime.py module.
# =================================================================================================


AVAILABLE_BINARIES = _detect_available_binaries()


def update_available_binaries() -> None:
    AVAILABLE_BINARIES.clear()
    AVAILABLE_BINARIES.update(_detect_available_binaries())


# =================================================================================================
# Persisted Config Loading and Runtime Cache
# =================================================================================================


def _read_config_data(config_file: Path) -> dict[str, Any]:
    try:
        with open(config_file, encoding="utf-8") as f:
            return yaml.safe_load(f) or {}
    except (OSError, yaml.YAMLError) as exc:
        _record_config_warning(
            f"Invalid config at {config_file}: {exc}. Falling back to built-in defaults."
        )
        return {}


def _load_config() -> Config:
    config_file = _ensure_config_file()
    data = _read_config_data(config_file)

    try:
        migrated_data, from_version, to_version, did_migrate = _migrate_config_data(data)
        if did_migrate and data:
            try:
                backup = _backup_and_write_migrated_config(config_file, migrated_data)
                _record_config_warning(
                    f"Migrated config at {config_file} from v{from_version} to v{to_version}. "
                    f"Backup saved to {backup}."
                )
            except Exception as exc:
                _record_config_warning(
                    f"Failed to persist migrated config at {config_file}: {exc}. "
                    "Continuing with in-memory migrated config."
                )
        return Config(migrated_data)
    except ValidationError as exc:
        _record_config_warning(
            f"Invalid config values at {config_file}: {exc}. Falling back to built-in defaults."
        )
        return Config({})


def get_config() -> Config:
    """
    Get the current config instance.

    Returns the config from context variable if set, otherwise loads from file.
    The loaded config is cached in the context variable.
    """
    cfg = _config_var.get()
    if cfg is None:
        cfg = _load_config()
        _config_var.set(cfg)
        _sync_harness_settings(cfg)
    return cfg


def set_config(config: Config) -> None:
    """Set the config instance (useful for testing)."""
    _config_var.set(config)
    _sync_harness_settings(config)


def reload_config() -> Config:
    """Reload config from file and update the context variable."""
    cfg = _load_config()
    _config_var.set(cfg)
    _sync_harness_settings(cfg)
    # Sub-agent admission is sized by config, so a reload has to resize the
    # live queue too — otherwise a raised cap would only take effect on the
    # next process.
    with contextlib.suppress(Exception):
        from ctx.agent.subagents import set_limit

        set_limit(cfg.task.max_concurrent)
    return cfg


def _sync_harness_settings(cfg: Config) -> None:
    """Mirror user-facing knobs into the product-neutral harness engine."""
    apply_harness_settings(
        max_turns=cfg.agent.max_turns,
        default_context_window=cfg.agent.default_context_window,
        compaction_threshold_percent=cfg.compaction.threshold_percent,
        compaction_on_overflow=cfg.compaction.on_overflow,
        compaction_summary_max_tokens=cfg.compaction.summary_max_tokens,
        compaction_keep_recent_tokens=cfg.compaction.keep_recent_tokens,
        compaction_keep_max_tokens=cfg.compaction.keep_max_tokens,
        compaction_min_text_messages=cfg.compaction.min_text_messages,
        compaction_prune_tool_results=cfg.compaction.prune_tool_results,
        compaction_tool_results_to_keep=cfg.compaction.tool_results_to_keep,
        tool_call_idle_timeout_seconds=cfg.llm.tool_call_idle_timeout_seconds,
        request_timeout_seconds=cfg.llm.request_timeout_seconds,
    )


def _set_config_version(data: dict[str, Any]) -> None:
    meta = data.get("meta")
    if not isinstance(meta, dict):
        data["meta"] = {"config_version": CURRENT_CONFIG_VERSION}
    else:
        meta["config_version"] = CURRENT_CONFIG_VERSION


def set_theme(theme: str) -> Config:
    _get_theme(theme)

    config_file = _ensure_config_file()
    data = _read_config_data(config_file)

    ui = data.get("ui")
    if not isinstance(ui, dict):
        ui = {}
        data["ui"] = ui

    ui["theme"] = theme
    ui.pop("colors", None)
    _set_config_version(data)

    _atomic_write_text(config_file, _serialize_config_yaml(data))
    return reload_config()


def set_show_welcome_shortcuts(enabled: bool) -> Config:
    config_file = _ensure_config_file()
    data = _read_config_data(config_file)

    ui = data.get("ui")
    if not isinstance(ui, dict):
        ui = {}
        data["ui"] = ui

    ui["show_welcome_shortcuts"] = enabled
    _set_config_version(data)

    _atomic_write_text(config_file, _serialize_config_yaml(data))
    return reload_config()


def set_permissions_mode(mode: PermissionMode) -> Config:
    config_file = _ensure_config_file()
    data = _read_config_data(config_file)

    perms = data.get("permissions")
    if not isinstance(perms, dict):
        perms = {}
        data["permissions"] = perms

    perms["mode"] = mode
    _set_config_version(data)

    _atomic_write_text(config_file, _serialize_config_yaml(data))
    return reload_config()


def set_thinking_lines(lines: ThinkingLinesOption) -> Config:
    config_file = _ensure_config_file()
    data = _read_config_data(config_file)

    ui = data.get("ui")
    if not isinstance(ui, dict):
        ui = {}
        data["ui"] = ui

    ui["thinking_lines"] = lines
    _set_config_version(data)

    _atomic_write_text(config_file, _serialize_config_yaml(data))
    return reload_config()


def set_git_context(enabled: bool) -> Config:
    config_file = _ensure_config_file()
    data = _read_config_data(config_file)

    llm = data.get("llm")
    if not isinstance(llm, dict):
        llm = {}
        data["llm"] = llm

    system_prompt = llm.get("system_prompt")
    if not isinstance(system_prompt, dict):
        system_prompt = {}
        llm["system_prompt"] = system_prompt

    system_prompt["git_context"] = enabled
    _set_config_version(data)

    _atomic_write_text(config_file, _serialize_config_yaml(data))
    return reload_config()


def set_ponytail(enabled: bool) -> Config:
    config_file = _ensure_config_file()
    data = _read_config_data(config_file)

    llm = data.get("llm")
    if not isinstance(llm, dict):
        llm = {}
        data["llm"] = llm

    system_prompt = llm.get("system_prompt")
    if not isinstance(system_prompt, dict):
        system_prompt = {}
        llm["system_prompt"] = system_prompt

    system_prompt["ponytail"] = enabled
    _set_config_version(data)

    _atomic_write_text(config_file, _serialize_config_yaml(data))
    return reload_config()


def set_colored_tool_badge(enabled: bool) -> Config:
    config_file = _ensure_config_file()
    data = _read_config_data(config_file)

    ui = data.get("ui")
    if not isinstance(ui, dict):
        ui = {}
        data["ui"] = ui

    ui["colored_tool_badge"] = enabled
    _set_config_version(data)

    _atomic_write_text(config_file, _serialize_config_yaml(data))
    return reload_config()


def set_notifications_enabled(enabled: bool) -> Config:
    config_file = _ensure_config_file()
    data = _read_config_data(config_file)

    notifications = data.get("notifications")
    if not isinstance(notifications, dict):
        notifications = {}
        data["notifications"] = notifications

    notifications["enabled"] = enabled
    _set_config_version(data)

    _atomic_write_text(config_file, _serialize_config_yaml(data))
    return reload_config()


def set_recap_enabled(enabled: bool) -> Config:
    """Turn the idle session recap on or off."""
    config_file = _ensure_config_file()
    data = _read_config_data(config_file)

    recap = data.get("recap")
    if not isinstance(recap, dict):
        recap = {}
        data["recap"] = recap

    recap["enabled"] = enabled
    _set_config_version(data)

    _atomic_write_text(config_file, _serialize_config_yaml(data))
    return reload_config()


def set_recap_idle_seconds(seconds: float) -> Config:
    """How long a session sits quiet before a recap is drafted.

    Clamped to the model's own floor: a recap faster than a few seconds would
    fire between two thoughts of the same turn.
    """
    config_file = _ensure_config_file()
    data = _read_config_data(config_file)

    recap = data.get("recap")
    if not isinstance(recap, dict):
        recap = {}
        data["recap"] = recap

    recap["idle_seconds"] = max(5.0, float(seconds))
    _set_config_version(data)

    _atomic_write_text(config_file, _serialize_config_yaml(data))
    return reload_config()


def set_model_provider_filter(provider: str) -> Config:
    """Set the single provider slug shown in the /model picker.

    Pass ``""`` to clear the filter (show every provider). Unknown slugs
    are dropped so a typo never persists.
    """
    from ctx.ai.provider_catalog import _load as _load_providers

    cleaned = provider.strip()
    if cleaned and cleaned not in _load_providers():
        cleaned = ""

    config_file = _ensure_config_file()
    data = _read_config_data(config_file)

    ui = data.get("ui")
    if not isinstance(ui, dict):
        ui = {}
        data["ui"] = ui

    ui["model_provider_filter"] = cleaned
    _set_config_version(data)

    _atomic_write_text(config_file, _serialize_config_yaml(data))
    return reload_config()


def config_dump() -> dict[str, Any]:
    """The raw persisted config as a plain dict (for ``ctx config list``)."""
    return _read_config_data(_ensure_config_file())


def config_get(key: str) -> Any:
    """One dotted config key's raw value, or None when unset."""
    data: Any = config_dump()
    for part in key.split("."):
        if not isinstance(data, dict) or part not in data:
            return None
        data = data[part]
    return data


def config_set(key: str, value: Any) -> Config:
    """Set one dotted config key to a JSON value and persist it.

    ``None`` removes the key. The file is written through the same path every
    other setter uses, so migrations and the version stamp stay intact.
    """
    config_file = _ensure_config_file()
    data = _read_config_data(config_file)
    parts = key.split(".")
    node = data
    for part in parts[:-1]:
        child = node.get(part)
        if not isinstance(child, dict):
            child = {}
            node[part] = child
        node = child
    if value is None:
        node.pop(parts[-1], None)
    else:
        node[parts[-1]] = value
    _set_config_version(data)
    _atomic_write_text(config_file, _serialize_config_yaml(data))
    return reload_config()


def reset_config() -> None:
    """Reset config to uninitialized state (next get_config() will reload from file)."""
    _config_var.set(None)
    _config_warnings.clear()


def set_last_selected(
    model_id: str | None,
    provider: str | None,
    thinking_level: str | None,
    agent: str | None = None,
) -> None:
    """Save the last selected model, provider, thinking level, and agent."""
    config_file = _ensure_config_file()
    data = _read_config_data(config_file)

    last_selected = data.get("last_selected", {})
    if not isinstance(last_selected, dict):
        last_selected = {}

    last_selected["model_id"] = model_id
    last_selected["provider"] = provider
    last_selected["thinking_level"] = thinking_level
    last_selected["agent"] = agent

    data["last_selected"] = last_selected
    _set_config_version(data)
    _atomic_write_text(config_file, _serialize_config_yaml(data))


def get_last_selected() -> LastSelectedConfig:
    """Get the last selected model, provider, thinking level, and agent."""
    config_file = _ensure_config_file()
    data = _read_config_data(config_file)

    last_selected = data.get("last_selected", {})
    if not isinstance(last_selected, dict):
        last_selected = {}

    return LastSelectedConfig(
        model_id=last_selected.get("model_id"),
        provider=last_selected.get("provider"),
        thinking_level=last_selected.get("thinking_level"),
        agent=last_selected.get("agent"),
    )


def add_recent_model(provider: str, model_id: str) -> None:
    """Record a model as recently selected (deduped, at front, max 10 entries)."""
    config_file = _ensure_config_file()
    data = _read_config_data(config_file)

    # Read existing recent_models entries
    recent = data.get("recent_models", {})
    if not isinstance(recent, dict):
        recent = {}
    entries = recent.get("entries", [])
    if not isinstance(entries, list):
        entries = []

    # Remove any existing entry for this model
    entries = [
        e
        for e in entries
        if not (
            isinstance(e, dict) and e.get("provider") == provider and e.get("model_id") == model_id
        )
    ]

    # Insert at front
    entries.insert(0, {"provider": provider, "model_id": model_id})

    # Trim to 10
    entries = entries[:10]

    recent["entries"] = entries
    data["recent_models"] = recent
    _set_config_version(data)
    _atomic_write_text(config_file, _serialize_config_yaml(data))


def get_recent_models() -> list[tuple[str, str]]:
    """Return the list of recently selected (provider, model_id) pairs, most recent first."""
    config_file = _ensure_config_file()
    data = _read_config_data(config_file)

    recent = data.get("recent_models", {})
    if not isinstance(recent, dict):
        return []
    entries = recent.get("entries", [])
    if not isinstance(entries, list):
        return []

    return [
        (e["provider"], e["model_id"])
        for e in entries
        if isinstance(e, dict) and "provider" in e and "model_id" in e
    ]


class _ConfigProxy:
    """Proxy that delegates to get_config() for runtime reloading."""

    def __getattr__(self, name):
        return getattr(get_config(), name)


# Lives in this module (not the package __init__) so that cross-package
# imports (`from ctx.core.config import config`) resolve identically
# regardless of package initialization order.
config = _ConfigProxy()
