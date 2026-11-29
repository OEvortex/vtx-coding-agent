# Configuration

Ctx keeps one user-level configuration file, `~/.ctx/config.yml`, written as YAML. This page covers where that file lives, every field in the schema with its real default, how CLI flags and environment variables override it, and how the file is migrated when the schema changes.

## Where the config lives

The config directory is resolved by `get_config_dir()` in `packages/ctx/src/ctx/core/paths.py:7`. The directory name is the constant `CONFIG_DIR_NAME = "ctx"` (`packages/ctx/src/ctx/core/config.py:40`).

| Order | Source | Resulting config file |
|---|---|---|
| 1 | `XDG_CONFIG_HOME` is set and absolute | `$XDG_CONFIG_HOME/ctx/config.yml` (`packages/ctx/src/ctx/core/paths.py:13`) |
| 2 | `HOME` is set and is not `/` | `$HOME/.ctx/config.yml` (`packages/ctx/src/ctx/core/paths.py:20`) |
| 3 | `Path.home()` resolves to a non-`/` path | `~/.ctx/config.yml` (`packages/ctx/src/ctx/core/paths.py:27`) |
| 4 | The pwd database entry for the current uid | `~/.ctx/config.yml` (`packages/ctx/src/ctx/core/paths.py:34`) |
| 5 | Fallback | `<cwd>/.ctx/config.yml` (`packages/ctx/src/ctx/core/paths.py:44`) |

Ctx creates the file the first time the config is loaded. `_ensure_config_file()` writes the shipped `packages/ctx/src/ctx/core/defaults/config.yml` (after the legacy-key shim) to the config path if the file does not exist (`packages/ctx/src/ctx/core/config.py:415`-`packages/ctx/src/ctx/core/config.py:426`). Nothing else writes this file except the setters described below, so you can edit it by hand.

There is no project-level config file. Project-scoped settings live in other files: `.ctx/mcp.json`, `.ctx/hooks.yml`, `.ctx/extensions/`, `.ctx/agent/`, `.ctx/providers/`, and `.agents/skills/` for project skills (`packages/code/src/ctx/mcp/config.py:5`-`packages/code/src/ctx/mcp/config.py:6`, `packages/code/src/ctx/term/app.py:323`, `packages/ctx/src/ctx/plugins/extensions.py:8`, `packages/ctx/src/ctx/ai/provider_catalog.py:440`, `packages/ctx/src/ctx/agent/context/skills.py:380`).

Other paths under the config directory that the code reads and writes:

| Path | Responsibility |
|---|---|
| `~/.ctx/providers/*.yaml` and `.ctx/providers/*.yaml` | Custom provider definitions, global and project-local (`packages/ctx/src/ctx/ai/provider_catalog.py:439`-`packages/ctx/src/ctx/ai/provider_catalog.py:441`) |
| `~/ctx/dynamic_auth.yml` (see below) | API keys pasted through `/login` |
| `~/.ctx/models/<slug>.json` | Cached provider model catalogs (`packages/ctx/src/ctx/ai/model_fetcher.py:53`-`packages/ctx/src/ctx/ai/model_fetcher.py:61`) |
| `~/.ctx/models_dev_limits.json` | Cached models.dev context/output limits (`packages/ctx/src/ctx/ai/context_length.py:23`, `packages/ctx/src/ctx/ai/context_length.py:82`-`packages/ctx/src/ctx/ai/context_length.py:85`) |
| `~/.ctx/codex_auth.json`, `~/.ctx/openai_auth.json` | OpenAI Codex OAuth credentials (`packages/ctx/src/ctx/ai/oauth/codex.py:66`-`packages/ctx/src/ctx/ai/oauth/codex.py:69`) |
| `~/.ctx/copilot_auth.json` | GitHub Copilot OAuth credentials (`packages/ctx/src/ctx/ai/oauth/copilot.py:47`) |
| `~/.ctx/cline_auth.json` | Cline OAuth credentials (`packages/ctx/src/ctx/ai/oauth/cline.py:67`) |
| `~/.ctx/config.yml.bak.<YYYYMMDDHHMMSS>` | Backup written before an in-place migration (`packages/ctx/src/ctx/core/config.py:892`-`packages/ctx/src/ctx/core/config.py:897`) |
| `~/.ctx/token_usage.json` | Durable per-session token ledger; survives session deletion (`packages/ctx/src/ctx/core/token_usage.py:58`-`packages/ctx/src/ctx/core/token_usage.py:60`) |

Keys pasted through `/login` for a keyed provider are stored in the dynamic auth file. `get_dynamic_auth_path()` prefers `~/ctx/dynamic_auth.yml` when it exists, then `$XDG_CONFIG_HOME/ctx/dynamic_auth.json` when that exists, then `dynamic_auth.json` under the config dir (`packages/ctx/src/ctx/ai/oauth/dynamic.py:52`-`packages/ctx/src/ctx/ai/oauth/dynamic.py:72`).

## Config version and migration

Every config file carries `meta.config_version`. The current version is read out of the shipped defaults file at import time: `CURRENT_CONFIG_VERSION = int(_DEFAULT_CONFIG_DATA.get("meta", {}).get("config_version", 13))` (`packages/ctx/src/ctx/core/config.py:65`). `packages/ctx/src/ctx/core/defaults/config.yml` sets it to `17`.

On load, `_migrate_config_data()` walks the file forward one step at a time until it reaches the current version (`packages/ctx/src/ctx/core/config.py:792`-`packages/ctx/src/ctx/core/config.py:870`). If anything changed and the file had content, Ctx copies the original to `config.yml.bak.<timestamp>` and rewrites the file atomically, then records a warning you can read with `consume_config_warnings()` and see in the TUI launch warnings (`packages/ctx/src/ctx/core/config.py:434`-`packages/ctx/src/ctx/core/config.py:437`, `packages/code/src/ctx/term/app.py:744`).

The migration chain and what each step does:

| From | To | Change |
|---|---|---|
| 0 | 1 | Stamp `meta.config_version` (`packages/ctx/src/ctx/core/config.py:462`) |
| 1 | 2 | Stamp `meta.config_version` (`packages/ctx/src/ctx/core/config.py:472`) |
| 2 | 3 | Add `ui.theme = "gruvbox-dark"`, drop a legacy `ui.colors` block (`packages/ctx/src/ctx/core/config.py:482`) |
| 3 | 4 | Add `llm.auth.openai_compat` and `llm.auth.anthropic_compat`, both `"auto"` (`packages/ctx/src/ctx/core/config.py:500`) |
| 4 | 5 | Add `notifications.volume`, default `0.5` (`packages/ctx/src/ctx/core/config.py:523`) |
| 5 | 6 | Drop `system_prompt.content`, add `system_prompt.git_context` (`packages/ctx/src/ctx/core/config.py:540`) |
| 6 | 7 | Add the top-level `extensions:` list, coercing the older `{paths: [...]}` dict shape (`packages/ctx/src/ctx/core/config.py:563`) |
| 7 | 8 | Add `ui.model_provider_filter`, default `""` (`packages/ctx/src/ctx/core/config.py:589`) |
| 8 | 9 | Add the `agents:` block and `last_selected.agent` (`packages/ctx/src/ctx/core/config.py:608`) |
| 9 | 10 | No-op. Docstring says sub-agent presets removed; the key itself is dropped at v14 (`packages/ctx/src/ctx/core/config.py:641`) |
| 10 | 11 | No-op. Docstring says goal config removed; nothing is removed here (`packages/ctx/src/ctx/core/config.py:654`) |
| 11 | 12 | Add the `recent_models` block (`packages/ctx/src/ctx/core/config.py:666`) |
| 12 | 13 | Add a top-level `mode` key (`packages/ctx/src/ctx/core/config.py:685`) |
| 13 | 14 | Drop the top-level `mode` key. The RLM runtime mode is gone (`packages/ctx/src/ctx/core/config.py:701`) |
| 14 | 15 | Drop `task.subagent_presets`, add `task.max_concurrent: 4` (`packages/ctx/src/ctx/core/config.py:721`) |
| 15 | 16 | Drop the `refine` block (`packages/ctx/src/ctx/core/config.py:746`) |
| 16 | 17 | Add the `session_retention` block (`packages/ctx/src/ctx/core/config.py:765`) |

A migration never silently rewrites a value you should have to agree to: `mode` and `refine` were deleted rather than normalised so a stale key cannot sit in the file suggesting a choice that no longer exists (`packages/ctx/src/ctx/core/config.py:710`-`packages/ctx/src/ctx/core/config.py:711`, `packages/ctx/src/ctx/core/config.py:754`-`packages/ctx/src/ctx/core/config.py:755`).

If the file is unreadable YAML, or a value fails pydantic validation, Ctx records a warning and falls back to the built-in defaults rather than refusing to start (`packages/ctx/src/ctx/core/config.py:919`-`packages/ctx/src/ctx/core/config.py:927`, `packages/ctx/src/ctx/core/config.py:949`-`packages/ctx/src/ctx/core/config.py:953`).

## Field reference

All sections of `ConfigSchema` (`packages/ctx/src/ctx/core/config.py:260`) are listed below. Defaults are the effective values: `Config.merge_with_defaults` deep-merges your file over `packages/ctx/src/ctx/core/defaults/config.yml`, and pydantic fills whatever is still missing (`packages/ctx/src/ctx/core/config.py:345`-`packages/ctx/src/ctx/core/config.py:347`), so a field the file omits can still have a non-empty default. The schema carries almost no `Field(description=...)` text; the descriptions below are taken from the code comments in `packages/ctx/src/ctx/core/config.py` and `packages/ctx/src/ctx/core/defaults/config.yml`.

### `meta`

| Field | Type | Default | Description |
|---|---|---|---|
| `config_version` | int | `17` | Schema version, used by the migration chain (`packages/ctx/src/ctx/core/config.py:75`, `packages/ctx/src/ctx/core/defaults/config.yml:2`) |

### `llm`

| Field | Type | Default | Description |
|---|---|---|---|
| `default_provider` | str | `"openai-codex"` | Provider slug used at session start when nothing else selects one (`packages/ctx/src/ctx/core/config.py:137`, `packages/ctx/src/ctx/core/defaults/config.yml:5`) |
| `default_model` | str | `"gpt-5.5"` | Model id used at session start (`packages/ctx/src/ctx/core/config.py:138`, `packages/ctx/src/ctx/core/defaults/config.yml:6`) |
| `default_base_url` | str | `""` | Base URL override. Empty means "use the provider's own" (`packages/ctx/src/ctx/core/config.py:139`) |
| `default_thinking_level` | str | `"low"` | Starting reasoning effort (`packages/ctx/src/ctx/core/config.py:140`) |
| `tool_call_idle_timeout_seconds` | float | `180` | Idle timeout for a tool call (`packages/ctx/src/ctx/core/config.py:142`) |
| `request_timeout_seconds` | float | `600` | Request timeout, also used for the HTTP client when TLS verification is off (`packages/ctx/src/ctx/core/config.py:143`, `packages/ctx/src/ctx/ai/base.py:139`) |
| `auth` | `AuthConfig` | `AuthConfig()` | Compatibility-endpoint auth modes (`packages/ctx/src/ctx/core/config.py:144`) |
| `tls` | `TLSConfig` | `TLSConfig()` | TLS settings (`packages/ctx/src/ctx/core/config.py:145`) |
| `system_prompt` | `SystemPromptConfig` | required | System-prompt toggles (`packages/ctx/src/ctx/core/config.py:141`) |

### `llm.system_prompt`

| Field | Type | Default | Description |
|---|---|---|---|
| `git_context` | bool | `true` | Include repository git context in the system prompt (pydantic default `false` at `packages/ctx/src/ctx/core/config.py:122`; the shipped file sets `true` at `packages/ctx/src/ctx/core/defaults/config.yml:20`) |
| `ponytail` | bool | `false` | Enable ponytail mode (`packages/ctx/src/ctx/core/config.py:123`) |
| `todo_context` | bool | `false` | Include todo state in the system prompt (`packages/ctx/src/ctx/core/config.py:124`) |

The legacy key `llm.system_prompt_git_context` is folded into `system_prompt.git_context` on load (`packages/ctx/src/ctx/core/config.py:334`-`packages/ctx/src/ctx/core/config.py:340`).

### `llm.auth`

| Field | Type | Default | Description |
|---|---|---|---|
| `openai_compat` | `"auto"` \| `"required"` \| `"none"` | `"auto"` | Auth mode for OpenAI-compatible endpoints (`packages/ctx/src/ctx/core/config.py:128`) |
| `anthropic_compat` | `"auto"` \| `"required"` \| `"none"` | `"auto"` | Auth mode for Anthropic-compatible endpoints (`packages/ctx/src/ctx/core/config.py:129`) |

See [providers.md](providers.md#auth-modes-for-compatible-endpoints) for what each mode does.

### `llm.tls`

| Field | Type | Default | Description |
|---|---|---|---|
| `insecure_skip_verify` | bool | `false` | Skip TLS certificate verification (`packages/ctx/src/ctx/core/config.py:133`) |

The flag is stored on the live config object, but the built-in providers construct their own HTTP clients and do not read it; TLS verification therefore follows each SDK's default. `llm.request_timeout_seconds` remains the shared request timeout.

### `ui`

| Field | Type | Default | Description |
|---|---|---|---|
| `theme` | str | `"gruvbox-dark"` | Theme id. Validated against the shipped theme list; an unknown name fails validation (`packages/ctx/src/ctx/core/config.py:83`, `packages/ctx/src/ctx/core/config.py:108`-`packages/ctx/src/ctx/core/config.py:114`) |
| `collapse_thinking` | bool | `true` | Collapse finalized thinking blocks to a one-line summary (`packages/ctx/src/ctx/core/config.py:86`) |
| `thinking_lines` | `"1"` \| `"2"` \| `"3"` \| `"4"` \| `"5"` \| `"none"` | `"1"` | Lines shown when thinking is collapsed. `"none"` means no truncation (`packages/ctx/src/ctx/core/config.py:88`) |
| `colored_tool_badge` | bool | `true` | Tool icon and name use the badge label color on success (`packages/ctx/src/ctx/core/config.py:90`) |
| `show_welcome_shortcuts` | bool | `true` | Show the keyboard-shortcuts panel in the welcome section (`packages/ctx/src/ctx/core/config.py:93`) |
| `hidden_models` | list[str] | `[]` | Models hidden from `/model`. A bare provider slug hides all of its models; `"provider:model"` hides one (`packages/ctx/src/ctx/core/config.py:97`) |
| `merged_turn_summary` | bool | `true` | Summarize each burst of thoughts/tools in its own row before the commentary that follows (`packages/ctx/src/ctx/core/config.py:100`) |
| `collapse_after_turn` | bool | `true` | Collapse thoughts and tools after a turn completes (`packages/ctx/src/ctx/core/config.py:102`) |
| `model_provider_filter` | str | `""` | Restrict `/model` to a single provider slug. Empty shows every provider (`packages/ctx/src/ctx/core/config.py:106`) |

### `compaction`

| Field | Type | Default | Description |
|---|---|---|---|
| `on_overflow` | `"continue"` \| `"pause"` | `"continue"` | What happens when the context window overflows (`packages/ctx/src/ctx/core/config.py:149`) |
| `threshold_percent` | float | `80.0` | Percentage of the context window that triggers overflow compaction (`packages/ctx/src/ctx/core/config.py:150`) |

Overflow is computed as `input + output + cache_read + cache_write tokens >= (threshold_percent / 100) * context_window` (`packages/ctx/src/ctx/core/compaction.py:180`-`packages/ctx/src/ctx/core/compaction.py:189`).

### `agent`

| Field | Type | Default | Description |
|---|---|---|---|
| `max_turns` | int | `500` | Maximum agent turns (`packages/ctx/src/ctx/core/config.py:154`) |
| `default_context_window` | int | `200000` | Context window used when the catalog has no entry for the active model (`packages/ctx/src/ctx/core/config.py:155`, `packages/ctx/src/ctx/agent/loop.py:556`) |

### `permissions`

| Field | Type | Default | Description |
|---|---|---|---|
| `mode` | `"prompt"` \| `"auto"` | `"prompt"` | `"prompt"` asks before mutating tool calls, `"auto"` allows them (`packages/ctx/src/ctx/core/config.py:159`, `packages/ctx/src/ctx/core/permissions.py:186`) |

See [permissions.md](permissions.md) for the approval flow.

### `notifications`

| Field | Type | Default | Description |
|---|---|---|---|
| `enabled` | bool | `false` | Play notification sounds (`packages/ctx/src/ctx/core/config.py:163`) |
| `volume` | float | `0.5` | Volume, constrained `ge=0.0, le=1.0` (`packages/ctx/src/ctx/core/config.py:164`) |

### `recap`

| Field | Type | Default | Description |
|---|---|---|---|
| `enabled` | bool | `true` | Draft an idle "where you left off" summary using the current model (`packages/ctx/src/ctx/core/config.py:170`) |
| `idle_seconds` | float | `60` | Idle time before the recap is drafted, constrained `ge=5` (`packages/ctx/src/ctx/core/config.py:171`) |

### `session_retention`

Old session logs are pruned automatically. A file is removed only when it is
both untouched for `max_age_days` and outside the `keep_recent` newest files in
its project directory. Token usage is folded into `~/.ctx/token_usage.json`
before deletion, so `/usage` keeps reporting lifetime totals.

| Field | Type | Default | Description |
|---|---|---|---|
| `enabled` | bool | `true` | Run retention at startup (`packages/ctx/src/ctx/core/config.py:181`) |
| `max_age_days` | int | `90` | Untouched for longer than this before a file is eligible; `0` disables the age gate, constrained `ge=0` (`packages/ctx/src/ctx/core/config.py:184`) |
| `keep_recent` | int | `20` | The newest N sessions per project directory always survive, constrained `ge=0` (`packages/ctx/src/ctx/core/config.py:186`) |

### `last_selected`

| Field | Type | Default | Description |
|---|---|---|---|
| `model_id` | str \| null | `null` | Last selected model (`packages/ctx/src/ctx/core/config.py:190`) |
| `provider` | str \| null | `null` | Last selected provider (`packages/ctx/src/ctx/core/config.py:191`) |
| `thinking_level` | str \| null | `null` | Last selected thinking level (`packages/ctx/src/ctx/core/config.py:192`) |
| `agent` | str \| null | `null` | Last selected handoff agent (`packages/ctx/src/ctx/core/config.py:193`) |

This block is written by ctx, not by you. `set_last_selected()` records it on every model, thinking-level, or agent change (`packages/ctx/src/ctx/core/config.py:1225`-`packages/ctx/src/ctx/core/config.py:1246`).

### `recent_models`

| Field | Type | Default | Description |
|---|---|---|---|
| `entries` | list of `{provider, model_id}` | `[]` | Recently selected models, most recent first, deduped, capped at 10 (`packages/ctx/src/ctx/core/config.py:202`, `packages/ctx/src/ctx/core/config.py:1266`-`packages/ctx/src/ctx/core/config.py:1297`) |

Entries with a falsy `model_id` are dropped on load instead of failing the config (`packages/ctx/src/ctx/core/config.py:204`-`packages/ctx/src/ctx/core/config.py:216`).

### `extensions`

| Field | Type | Default | Description |
|---|---|---|---|
| `extensions` | list[str] | `[]` | Extra `.py` files or package directories to load as extensions. Directories `.ctx/extensions/` and `~/.ctx/agent/extensions/` are always loaded too, unless `--no-extensions` is passed (`packages/ctx/src/ctx/core/config.py:272`-`packages/ctx/src/ctx/core/config.py:276`) |

See [extensions.md](extensions.md) and `/plugin` profiles in [plugins.md](plugins.md).

### `agents`

| Field | Type | Default | Description |
|---|---|---|---|
| `default` | str | `""` | Agent activated at session start when `--agent` and `CTX_AGENT` are both unset. Empty means no agent (`packages/ctx/src/ctx/core/config.py:235`) |
| `switch_mode` | `"lock"` \| `"hot"` | `"lock"` | How Shift+Tab and `/agent <name>` switch. `"lock"` starts a new session JSONL; `"hot"` re-renders the system prompt and tools in place (`packages/ctx/src/ctx/core/config.py:236`) |
| `files` | list[str] | `[]` | Extra agent-file paths. `.ctx/agent/` and `~/.ctx/agent/` are always discovered (`packages/ctx/src/ctx/core/config.py:237`-`packages/ctx/src/ctx/core/config.py:240`) |

### `task`

| Field | Type | Default | Description |
|---|---|---|---|
| `max_concurrent` | int | `4` | Cap on concurrent `Task` sub-agents. Constrained `ge=0`; `0` disables the cap and everything runs at once (`packages/ctx/src/ctx/core/config.py:257`) |

Sub-agent profiles are not configurable here. A `subagent_type` is resolved against the agents in `.ctx/agent/<name>.py`; an unknown name falls back to a bare sub-agent with the parent's tool surface (`packages/ctx/src/ctx/core/config.py:246`-`packages/ctx/src/ctx/core/config.py:249`).

## Example config

This file is valid YAML, parses against `ConfigSchema`, and only changes fields from their shipped defaults.

```yaml
meta:
  config_version: 17

llm:
  default_provider: "anthropic"
  default_model: "claude-sonnet-4-20250514"
  default_base_url: ""
  default_thinking_level: "medium"
  tool_call_idle_timeout_seconds: 180
  request_timeout_seconds: 600

  auth:
    openai_compat: "auto"
    anthropic_compat: "auto"

  tls:
    insecure_skip_verify: false

  system_prompt:
    git_context: true
    ponytail: false

compaction:
  on_overflow: "continue"
  threshold_percent: 80

agent:
  max_turns: 500
  default_context_window: 200000

ui:
  theme: "gruvbox-dark"
  collapse_thinking: true
  thinking_lines: "1"
  colored_tool_badge: true
  show_welcome_shortcuts: true
  hidden_models: []
  model_provider_filter: ""

permissions:
  mode: "prompt"

notifications:
  enabled: false
  volume: 0.5

recap:
  enabled: true
  idle_seconds: 60

session_retention:
  enabled: true
  max_age_days: 90
  keep_recent: 20

extensions: []

agents:
  default: ""
  switch_mode: "lock"
  files: []

task:
  max_concurrent: 4

last_selected:
  model_id: null
  provider: null
  thinking_level: null
  agent: null

recent_models:
  entries: []
```

To point at a local Ollama server instead, change `default_provider` to `ollama`, `default_model` to a model that server serves, and set the auth mode so no key is required:

```yaml
llm:
  default_provider: "ollama"
  default_model: "qwen3-coder"
  default_base_url: "http://localhost:11434/v1"
  auth:
    openai_compat: "none"
```

`"none"` short-circuits key resolution to a placeholder, so the request goes out with a dummy `Authorization` header (`packages/ctx/src/ctx/ai/base.py:158`-`packages/ctx/src/ctx/ai/base.py:159`). `"auto"` reaches the same result because `is_local_base_url()` treats `localhost`, `127.0.0.1`, `::1`, `0.0.0.0`, `*.local`, and loopback/private/link-local addresses as local (`packages/ctx/src/ctx/ai/base.py:107`-`packages/ctx/src/ctx/ai/base.py:127`, `packages/ctx/src/ctx/ai/base.py:160`-`packages/ctx/src/ctx/ai/base.py:161`).

## Precedence

There is no layered config: one YAML file, plus CLI flags that win over it, plus a small number of environment variables. Where two sources both apply, the CLI flag wins.

### Model, provider, thinking level

| Setting | Order of resolution |
|---|---|
| model | `--model` > `last_selected.model_id` > `llm.default_model` (`packages/code/src/ctx/term/app.py:144`, `packages/code/src/ctx/code/headless.py:140`) |
| provider | `--provider` > `last_selected.provider` > `llm.default_provider` (only when `--model` was not passed) (`packages/code/src/ctx/term/app.py:145`-`packages/code/src/ctx/term/app.py:153`) |
| thinking level | `last_selected.thinking_level` > `llm.default_thinking_level`. There is no CLI flag for this (`packages/code/src/ctx/term/app.py:164`-`packages/code/src/ctx/term/app.py:166`) |
| base URL | `--base-url` > `llm.default_base_url` > the provider's own `base_url` from the catalog (`packages/code/src/ctx/term/app.py:161`, `packages/ctx/src/ctx/agent/runtime.py:981`-`packages/ctx/src/ctx/agent/runtime.py:994`) |
| API key | `--api-key` only. There is no config-file fallback and no `last_selected` fallback; after that the provider's env var, then a key stored by `/login` (`packages/code/src/ctx/term/app.py:154`-`packages/code/src/ctx/term/app.py:158`, `packages/ctx/src/ctx/ai/providers/openai_sdk.py:50`-`packages/ctx/src/ctx/ai/providers/openai_sdk.py:57`) |
| OpenAI-compat auth mode | `--openai-compat-auth` > `llm.auth.openai_compat` (`packages/code/src/ctx/term/app.py:167`-`packages/code/src/ctx/term/app.py:169`) |
| Anthropic-compat auth mode | `--anthropic-compat-auth` > `llm.auth.anthropic_compat` (`packages/code/src/ctx/term/app.py:170`-`packages/code/src/ctx/term/app.py:172`) |
| agent | `--agent` > `CTX_AGENT` > `last_selected.agent` > `agents.default` (`packages/code/src/ctx/term/app.py:267`-`packages/code/src/ctx/term/app.py:270`) |

Resumption overrides the model side of this: a resumed session records its own provider, model, and base URL, and those win unless you pass an explicit override (`packages/ctx/src/ctx/agent/runtime.py:1079`-`packages/ctx/src/ctx/agent/runtime.py:1102`).

Headless mode (`-p/--prompt`) forces `permissions.mode = "auto"` for the run and writes that back to the config file, restoring the previous value afterwards. Approval prompts cannot be shown without a TUI (`packages/code/src/ctx/code/headless.py:129`-`packages/code/src/ctx/code/headless.py:136`).

### Environment variables

| Variable | Effect |
|---|---|
| `CTX_PROVIDER` | Selects the provider before any API key is inspected by `detect_provider_from_env()` (`packages/ctx/src/ctx/ai/provider_catalog.py:275`-`packages/ctx/src/ctx/ai/provider_catalog.py:281`) |
| `CTX_MODEL` | Fallback model id inside the SDK layers (`packages/ctx/src/ctx/ai/sdk/openai.py:344`, `packages/ctx/src/ctx/ai/sdk/openai_responses.py:166`, `packages/ctx/src/ctx/ai/sdk/anthropic.py:249`) |
| `CTX_BASE_URL` | Overrides the default OpenAI SDK base URL (`packages/ctx/src/ctx/agent/runtime.py:72`) |
| `CTX_AGENT` | Selects the active handoff agent (`packages/code/src/ctx/term/app.py:267`) |
| `CTX_PROFILE` | Plugin profile to boot (`packages/ctx/src/ctx/plugins/bootstrap.py:38`) |
| `CTX_MODELS_CACHE_DIR` | Directory for cached provider catalogs (`packages/ctx/src/ctx/ai/model_fetcher.py:56`-`packages/ctx/src/ctx/ai/model_fetcher.py:57`) |
| `CTX_UPDATE_USE_PIP` | Forces the pip installer for `ctx update` (`packages/code/src/ctx/code/self_update.py:49`-`packages/code/src/ctx/code/self_update.py:50`) |
| `XDG_CONFIG_HOME` | Relocates the config directory (`packages/ctx/src/ctx/core/paths.py:13`) |

Provider API keys are environment variables too, one per provider; the full list is in the provider table in [providers.md](providers.md#the-catalog).

## Changing settings from inside the TUI

`/settings` opens a picker over nine rows: `colored-tool-badge`, `git-context`, `notifications`, `ponytail`, `show-shortcuts`, `permissions`, `themes`, `thinking`, and `thinking-lines` (`packages/code/src/ctx/term/commands/settings.py:239`-`packages/code/src/ctx/term/commands/settings.py:271`). Each row writes through a dedicated setter in `packages/ctx/src/ctx/core/config.py` that reads the file, edits one key, stamps the config version, and rewrites the file atomically before reloading.

| Setting | Setter | Slash command |
|---|---|---|
| `ui.theme` | `set_theme()` (`packages/ctx/src/ctx/core/config.py:1011`) | `/themes [id]` (`packages/code/src/ctx/term/commands/settings.py:51`) |
| `ui.thinking_lines` | `set_thinking_lines()` (`packages/ctx/src/ctx/core/config.py:1062`) | `/settings` > `thinking-lines` (`packages/code/src/ctx/term/commands/settings.py:192`-`packages/code/src/ctx/term/commands/settings.py:212`) |
| `ui.show_welcome_shortcuts` | `set_show_welcome_shortcuts()` (`packages/ctx/src/ctx/core/config.py:1030`) | `/settings` > `show-shortcuts` |
| `ui.colored_tool_badge` | `set_colored_tool_badge()` (`packages/ctx/src/ctx/core/config.py:1120`) | `/settings` > `colored-tool-badge` |
| `ui.model_provider_filter` | `set_model_provider_filter()` (`packages/ctx/src/ctx/core/config.py:1152`) | `/provider` (`packages/code/src/ctx/term/commands/providers.py:16`) |
| `permissions.mode` | `set_permissions_mode()` (`packages/ctx/src/ctx/core/config.py:1046`) | `/permissions [prompt\|auto]` (`packages/code/src/ctx/term/commands/settings.py:76`) |
| `notifications.enabled` | `set_notifications_enabled()` (`packages/ctx/src/ctx/core/config.py:1136`) | `/notifications [on\|off]` (`packages/code/src/ctx/term/commands/settings.py:214`) |
| `llm.system_prompt.git_context` | `set_git_context()` (`packages/ctx/src/ctx/core/config.py:1078`) | `/settings` > `git-context` |
| `llm.system_prompt.ponytail` | `set_ponytail()` (`packages/ctx/src/ctx/core/config.py:1099`) | `/ponytail [on\|off]` (`packages/code/src/ctx/term/commands/settings.py:284`) |

`set_model_provider_filter()` drops an unknown slug instead of persisting it (`packages/ctx/src/ctx/core/config.py:1160`-`packages/ctx/src/ctx/core/config.py:1162`). After editing the file by hand, run `/reload`, which re-reads the config, extensions, agents, tools, and skills, and re-applies a theme change to the live CSS (`packages/code/src/ctx/term/commands/reload.py:72`-`packages/code/src/ctx/term/commands/reload.py:116`, `packages/code/src/ctx/term/commands/reload.py:341`-`packages/code/src/ctx/term/commands/reload.py:346`). For scripted edits, `ctx config set KEY VALUE` writes the same file (`packages/ctx/src/ctx/core/config.py:1194`-`packages/ctx/src/ctx/core/config.py:1216`).

## `ctx --dump-config`

`--dump-config` does not print the config file. It prints the composed plugin row list for the selected profile, one row per line as `<id>\t[enabled|disabled]\t<name>` (`packages/code/src/ctx/code/cli.py:352`-`packages/code/src/ctx/code/cli.py:355`).

```bash
ctx --dump-config
ctx --dump-config --profile headless
```

```text
tools	[enabled]	ctx.plugins.builtins.services.tools:PLUGIN
llm	[enabled]	ctx.plugins.builtins.services.llm:PLUGIN
permissions	[enabled]	ctx.plugins.builtins.services.permissions:PLUGIN
tool-read	[enabled]	ctx.code.tools.read:PLUGIN
```

The listing includes extension rows discovered at boot, which are not stored in the profile (`packages/code/src/ctx/code/cli.py:337`-`packages/code/src/ctx/code/cli.py:351`). Every row printed here is replaceable through a plugin patch; see [plugins.md](plugins.md).

To read the actual configuration, print the file:

```bash
cat ~/.ctx/config.yml
```

Use `XDG_CONFIG_HOME` if you relocated the config directory:

```bash
cat "${XDG_CONFIG_HOME:-$HOME/.config}/ctx/config.yml"
```

## Known gaps

- There is no `ctx --dump-config` (or equivalent flag) that prints the merged, validated config. `ctx config list` dumps the persisted file as JSON, but to see resolved values you have to read `~/.ctx/config.yml` yourself, and a value that failed validation silently falls back to the built-in default (`packages/ctx/src/ctx/core/config.py:949`-`packages/ctx/src/ctx/core/config.py:953`).
- `ConfigSchema` carries no `Field(description=...)` text, so nothing generates a schema reference. The defaults in `packages/ctx/src/ctx/core/defaults/config.yml` are the only machine-readable summary and they omit several fields that have defaults in code, such as `ui.thinking_lines`, `ui.colored_tool_badge`, `ui.merged_turn_summary`, `ui.collapse_after_turn`, `llm.system_prompt.todo_context`, and the whole `last_selected` and `recent_models` blocks (`packages/ctx/src/ctx/core/defaults/config.yml:31`-`packages/ctx/src/ctx/core/defaults/config.yml:36`).
- The unknown-key story is inconsistent: unknown keys survive the deep merge into `ConfigSchema.model_validate` and are ignored, while unknown *values* for a known key (an unknown theme name, a bad float) fail validation for the whole file and drop you back to defaults (`packages/ctx/src/ctx/core/config.py:314`-`packages/ctx/src/ctx/core/config.py:322`, `packages/ctx/src/ctx/core/config.py:311`).
- `llm.default_thinking_level` is a free-form string with no validation, so a typo is only caught later, when the provider clamps it (`packages/ctx/src/ctx/ai/base.py:280`-`packages/ctx/src/ctx/ai/base.py:288`).
- `--api-key` has no config-file counterpart. A key can only come from the flag, the environment, or `/login` (`packages/code/src/ctx/term/app.py:154`-`packages/code/src/ctx/term/app.py:158`).
- Migration warnings are collected in a module-level list and consumed by the first caller. Anything that loads the config before the TUI starts can swallow them (`packages/ctx/src/ctx/core/config.py:69`, `packages/ctx/src/ctx/core/config.py:434`-`packages/ctx/src/ctx/core/config.py:437`).
- There is no project-level config file, so per-repository model or permission defaults require an agent file in `.ctx/agent/` or a plugin patch rather than a config value.

Related pages: [providers.md](providers.md), [theming.md](theming.md), [cli.md](cli.md), [permissions.md](permissions.md), [skills.md](skills.md), [plugins.md](plugins.md).
