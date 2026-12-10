# Changelog

All notable changes to ctx-sdk are documented in this file. The format is based on
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project
adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [2.0.4] - 2026-12-10

### Fixed

- **Tool-schema compatibility across providers** — Anthropic and OpenAI
  transports flatten `oneOf` tool schemas and retry once after a provider
  rejects them, improving support for gateways that do not accept that schema
  construct.


### Changed

- **`cryptography` is now a core ctx-sdk dependency** — DeepAI's `DAS1`
  secrets decryption needs it at runtime, but it was only in the `gh-app`
  extra, so a plain install (e.g. the `vx` tool environment) silently lost
  native DeepAI credentials. It was already required by `gh-app`.
- **Silent `except Exception: pass` now logs** — the OAuth, provider and agent
  paths that used to swallow a failure (`BaseProvider` stream close, provider
  catalog, model fetcher, credential probes, skill / `AGENTS.md` loading, SDK
  output validation) now log it at debug level with `exc_info=True` instead of
  hiding it. `ruff`'s `S110`/`S112` reject silent handlers and `BLE001` requires
  every remaining broad catch to carry an explicit `# noqa: BLE001` reason.

### Fixed

- **Junie model catalog no longer leaks a coroutine or returns unusable
  models** — `list_junie_models_sync()` evaluated `list_junie_models()` before
  `asyncio.run` raised inside a running loop, leaking a never-awaited
  coroutine (`RuntimeWarning`), and its urllib fallback returned the
  unfiltered listings (models the license answers `477` for) whenever the
  probe cache was cold. The wrapper now detects the running loop first and
  runs the async listing on a fresh loop in a helper thread, so both call
  contexts share the one probe-filtered path; the urllib fallback is gone.
- **System prompt keeps its initial git/env snapshot for the whole session**
  — rebuilds (tool promotion, model switch) re-rendered the git section
  (live `git status` subprocesses) and the env timestamp every time,
  churning the prompt prefix and busting provider prompt-cache reuse for
  the history behind it. The `git`/`env` sections now render once into a
  session-scoped snapshot (`section_snapshot` in `ctx.agent.prompts`)
  replayed verbatim on later rebuilds; the runtime clears it at session
  boundaries (new/load session, explicit context reload).
- **Binary Junie credential/cache files no longer crash their loaders** —
  `load_junie_credentials`, `_cached_license_free` and `_read_probe_cache`
  caught `json.JSONDecodeError` but not the `UnicodeDecodeError` that
  `read_text(encoding="utf-8")` raises first on non-UTF-8 bytes (e.g. byte
  `0x98` at position 4), so a corrupt auth file propagated instead of
  reading as absent. All three now catch `UnicodeDecodeError` too.
- **Streaming patch diffs now work on every provider** — Devin yielded
  tool-call fragments with no parsed snapshot (`partial_arguments=None`),
  and the TUI renders the `apply_patch` diff from snapshots only, so Devin
  showed no diff until the call ended while Chat/Responses/Anthropic
  streamed it live. Devin now computes partials with
  `ToolCallArgumentsStream` like the other providers (and finishes through
  its tolerant parser), and the turn runner derives a snapshot from the
  accumulated argument text whenever a provider omits one — covering
  batch-style `tool_calls` chunks and future transports that stream raw
  fragments only.
- **Session pruning no longer crashes on a naive timestamp** — a stored
  `modified` value without a timezone was compared to an aware `cutoff` and
  raised `TypeError`, aborting the prune for that bucket. Stored times are now
  read as UTC before the age check.

### Security

- **Hook `if_condition` runs through a whitelist, not `eval`** — the condition
  is parsed to an AST and evaluated against a fixed set of nodes (literals,
  context names, `and`/`or`/`not` and comparisons). Calls, attribute access and
  subscripts are refused, so a hostile condition such as
  `().__class__.__bases__[0].__subclasses__()` can no longer escape; an
  unsupported condition falls back to running the hook.

## [2.0.4] - 2026-12-06

### Added

- **`ctx.ai.oauth.freepi` mirrors free-pi-cli 0.6.30** — the credential file's
  `issuer` now sets the API origin (`FREEPI_BASE_URL` still overrides it), so a
  token minted for another deployment is used against the deployment that issued
  it. `fetch_freepi_ad()`, `fetch_freepi_me()` and `fetch_freepi_client_version()`
  expose the endpoints the CLI uses.
- **`/me` and `/client-version`** — read helpers for the account's standing
  (credits left of the day's allowance, dollar cap, tier, lane, refill time) and
  the client version document (`min`, `latest`, offered models).

### Changed

- **Ad requests carry the client the service was built for** — `/ads/next` now
  sends `x-client-version`, `x-client-os`, `x-client-arch`, `x-ad-layout: 2`,
  `x-turn-id`, `x-client-timezone`, `x-client-locale` and the base64url
  `x-ad-context` prompt context, capped at the 1 KB the server reads.
- **Impressions are acknowledged the CLI's way** — the Gravity `imp_url` is fired
  only for a `source: "gravity"` ad on a `trygravity.ai`/`.com` host, and
  `/ads/impression` is posted with `imp_fired` only after it actually fired.
- **`ensure_freepi_ad_impression` is now the TTL wrapper** over `fetch_freepi_ad`,
  so the ad-fetch and impression path has one implementation instead of two.
- **`ctx.ai.providers.openai_sdk`** passes the last user turn as creative
  targeting context on a FreePi turn.
- **`ctx.ai.provider_catalog`** reports `x-client-version` 0.6.30 and the pi
  user agent for FreePi.
- **FreePi models report the client's limits** — `/client-version` publishes no
  context or output sizes, so the `freepi` catalog now takes them from
  free-pi-cli 0.6.30's own table (`FREEPI_CONTEXT_WINDOWS`,
  `freepi_context_window()`): 420 000 for `particle` and the `deepseek-v4*` /
  `glm-5.3-flash` group, 262 144 for anything unnamed, and the CLI's
  32 768-token output cap — replacing models.dev's upstream figures
  (`particle` had been 1 048 576 / 131 072).

### Fixed

- **FreePi's ad-funded models no longer spend credits** — the server leaves a
  completion off the day's credit allowance only while its `User-Agent` is the
  pi SDK's, so `particle`, DeepSeek V4.1 Flash and the other
  `access: "free_unlimited"` models were billed from CTX while free-pi-cli ran
  them for nothing. The `freepi` provider now sends
  `pi (<os> <release>; <arch>)` from the new
  `ctx.ai.oauth.freepi.freepi_user_agent()`.
- **FreePi model metadata is read as published** — the catalog's `display_name`
  is the label and `free`/`access` say which models are free, but both parsers
  split the long `name` on its colon, listing `particle` as "limited time" with
  `is_free` false.

## [0.1.0] - 2026-11-24

### Added

- **Initial release** — ctx-sdk is the core agent harness extracted from the monolithic `vtx-coding-agent` package. It provides the agent loop, sessions, tools, plugin composition, MCP client, 65 LLM providers, and a Python SDK.
- **`ctx.protocol`** — leaf package: message, stream, and tool-contract types. Imports nothing from `ctx`.
- **`ctx.telemetry`** — leaf package: spans, processors, console and JSONL exporters.
- **`ctx.git`** — Git and GitHub integration: `gh` CLI wrapper, GitHub App auth.
- **`ctx.core`** — Agent events, permission gate, compaction, config schema and paths, theme registry.
- **`ctx.ai`** — The LLM layer: provider catalog, OAuth, SDK adapters, model catalog, tool parsing.
- **`ctx.agent`** — Product-neutral harness: loop, turn engine, sessions, tool registry, prompts, hooks, goals, SDK.
- **`ctx.mcp`** — Dependency-free MCP client with stdio, Streamable HTTP, and in-memory transports; OAuth sign-in for remote servers.
- **`ctx.codemode`** — Confined code-mode sandbox with enforced budgets (`max_tool_calls`, `max_output_tokens`, `memory_limit_bytes`).
- **`ctx.term`** (partial) — Product-neutral terminal UI primitives shared with ctx-term via `pkgutil.extend_path`.
- **Optional dependencies** — `[term]` for terminal UI building blocks, `[gh-app]` for GitHub App authentication.

### Changed

- **Monorepo split** — the harness was extracted from `vtx-coding-agent` and reorganized into ten focused packages under `ctx`. The dependency direction is `protocol`/`telemetry` → `core`, `git`, `ai` → `agent` → product packages.
- **One module path per concern** — all re-export shims and duplicate module paths were removed. Every name has a single home.
- **Lazy barrel imports** — `__init__.py` files now resolve lazily through PEP 562 `__getattr__`, cutting startup time roughly in half.
