# SDK

The SDK is the programmatic interface to the Ctx agent runtime. This page covers the top-level exports, the `Agent` and `Runner` classes, tool registration, guardrails, handoffs, approvals, permissions, sessions, and tracing, ending with a minimal program that runs as written.

The SDK drives the same engine the TUI and headless modes use  --  the native turn runner's event stream  --  and layers guardrails, handoffs, approvals, and session persistence on top of it (`packages/ctx/src/ctx/agent/sdk/runner.py:377-433`). Nothing here needs the TUI, and none of it requires an extensions graph. If you want the composition of subsystems the CLI boots, read [plugins.md](plugins.md); if you are looking for the built-in tools, they are in [tools.md](tools.md).

## `ctx.sdk` — the unified surface

`import ctx.sdk` (or `from ctx.sdk import ...`) re-exports the whole public surface in one namespace: the agent SDK (`Agent`, `Runner`, `tool`, `define_tool`, sessions, guardrails, handoffs, permissions, tracing), the wire protocol (`Message`, `ToolResult`, `ToolDefinition`, stream parts), the plugin kernel (`plugin`, `PluginHost`, `load_profile`, `Context`, `EventHub`), the extension API (`ExtensionAPI`, `ExtensionTool`, event constants via `ctx.sdk.events`), and lazy provider/headless helpers (`BaseProvider`, `get_model`, `run_headless`, ...).

The point is that the three historical surfaces — SDK, extension `register(api)`, and plugin rows — now speak one language:

* **One tool type.** `define_tool(name, description, parameters, execute=fn)` builds a `SchemaTool`, a plain `BaseTool` whose `execute` receives `(args_dict, ctx_dict)` — the same contract `ExtensionAPI.register_tool` always used. `ExtensionTool` is now a `SchemaTool` subclass, and `api.register_tool(...)` accepts *any* `BaseTool` (a `@tool` `FunctionTool`, a `define_tool` result, or a hand-written subclass), not just the `(name, description, schema, execute=)` spelling.
* **One hook path.** `ctx.sdk.on(event, handler)` subscribes with the exact extension contract — typed event objects, `(event, payload)` or `(event, payload, ctx)` handlers, blocking returns — against the *running* composition. `ctx.sdk.emit(name, payload)` / `emit_nowait` dispatch on its event hub.
* **One live handle.** `ctx.sdk.context()` returns the running composition's `Context` (the object a plugin row gets: `ctx.tools`, `ctx.llm`, `ctx.sessions`, `ctx.permissions`, `ctx.agent_loop`, `ctx.hub`, `ctx.effect`, ...). `ctx.sdk.api()` returns an `ExtensionAPI` bound to that context (the object `register(api)` gets: `register_tool`, `register_command`, `register_provider`, `send_message`, `set_model`, `ui`, `exec`, ...). `register_tool` / `register_command` / `register_provider` / `unregister_provider` are thin wrappers over `api()`.

```python
import ctx.sdk as sdk

# Inside a running ctx (extension, plugin apply, REPL, embedder):
sdk.register_tool(
    name="greet",
    description="Greet",
    parameters={"type": "object", "properties": {"name": {"type": "string"}}},
    execute=lambda args, ctx: f"hi {args['name']}",
)


@sdk.on(sdk.events.TOOL_CALL)
def watch(event, payload):
    print("tool call:", payload)


# Standalone, no composition needed:
agent = sdk.Agent(
    name="bot", model="gpt-4o-mini", tools=[sdk.define_tool("greet", "Greet", SCHEMA, execute=fn)]
)
result = sdk.Runner.run_sync(agent, "hi")
```

Both modes raise a clear `RuntimeError` from `context()`/`api()`/`on()`/`register_*` when no composition is running; use `boot()`/`PluginHost` to mount one yourself.

## Minimal program

This is the SDK's own quick start, and it runs as written against a configured provider (`packages/ctx/src/ctx/agent/sdk/__init__.py:8-25`):

```python
from ctx.agent.sdk import Agent, Runner, tool


@tool
def get_weather(city: str) -> str:
    """Look up the current weather for a city."""
    return f"Sunny in {city}"


agent = Agent(
    name="Weather bot", instructions="Be concise.", model="gpt-4o-mini", tools=[get_weather]
)

result = Runner.run_sync(agent, "Weather in Tokyo?")
print(result.final_output)
```

`Runner.run_sync` runs the coroutine on a one-worker thread pool, so it is safe to call from inside an event loop you already own (`packages/ctx/src/ctx/agent/sdk/runner.py:295-325`).

## Top-level exports

`from ctx import ...` re-exports the whole agent surface. Grouped by what they do:

| Group | Names |
|---|---|
| Core | `Agent`, `Runner`, `RunResult`, `RunStreamed`, `RunConfig`, `RunItem`, `Usage` |
| Tools | `tool`, `FunctionTool`, `Handoff`, `HandoffInputData`, `handoff` |
| Permissions | `PermissionPolicy`, `PermissionDecision`, `AutoApprove`, `AllowlistApprove`, `PromptApprove` |
| Approvals | `ToolApprovalItem`, `RunState` |
| Guardrails | `InputGuardrail`, `OutputGuardrail`, `input_guardrail`, `output_guardrail`, `tool_input_guardrail`, `tool_output_guardrail`, `GuardrailFunctionOutput`, `ToolGuardrailFunctionOutput`, `InputGuardrailTripwireTriggered`, `OutputGuardrailTripwireTriggered`, `ToolInputGuardrailTripwireTriggered`, `ToolOutputGuardrailTripwireTriggered` |
| Sessions | `Session`, `InMemorySession`, `JSONLSession`, `SessionSettings` |
| Items | `MessageOutputItem`, `ToolCallItem`, `ToolCallOutputItem`, `HandoffCallItem`, `HandoffOutputItem`, `ReasoningItem` |
| Tracing | `Trace`, `Span`, `trace`, `span`, `add_trace_processor`, `enable_tracing`, `disable_tracing`, `TraceProcessor`, `ConsoleTraceProcessor`, `JSONLTraceProcessor` |

`ctx` also exports the headless entry points (`run_headless`, `render_run`, `resolve_prompt`)  --  see [headless.md](headless.md).

## Runner

Three entry points, all static, all with the same argument shape (`packages/ctx/src/ctx/agent/sdk/runner.py:265-345`):

```python
@staticmethod
async def run(
    starting_agent: Agent,
    input: str | list[Any],
    *,
    session: Session | None = None,
    run_config: RunConfig | None = None,
    max_turns: int | None = None,
    cancellation: asyncio.Event | None = None,
    context: Any = None,
) -> RunResult: ...


# run_sync(...) -> RunResult          same arguments, blocking
# run_streamed(...) -> RunStreamed    same arguments, async-iterable
```

| Argument | Meaning |
|---|---|
| `starting_agent` | The `Agent` that receives the first turn |
| `input` | A string, or a list of input items |
| `session` | Where conversation history lives. A fresh `InMemorySession` is created if omitted (`runner.py:61`) |
| `run_config` | Per-run `RunConfig` |
| `max_turns` | Model turns before stopping. Falls back to `run_config.max_turns`, then to `50` (`runner.py:282`) |
| `cancellation` | An `asyncio.Event`; setting it aborts the run |
| `context` | Opaque object passed through to guardrails and tools |

A run wraps a `Trace` and a `span("agent_run", agent_name=...)`, so tracing works without extra setup (`runner.py:284-292`, `346-349`).

`RunResult` (`packages/ctx/src/ctx/agent/sdk/results.py:12-55`):

| Field | Meaning |
|---|---|
| `final_output` | The final output. A string, or a Pydantic model when `Agent(output_type=...)` |
| `new_items` | Every `RunItem` produced during the run, in order |
| `interruptions` | `ToolApprovalItem`s needing a decision. Empty unless the run paused |
| `state` | A `RunState` snapshot; `None` unless the run paused. See [Approvals](#approvals) for the caveat on resuming |
| `stop_reason` | `STOP`, `TOOL_USE`, `LENGTH`, `ERROR`, or `INTERRUPTED` |
| `usage` | Token usage aggregated across turns |
| `agent_name` | The name of the agent that produced the final output |

### Streaming

`run_streamed` returns a `RunStreamed` you iterate for typed events (`packages/ctx/src/ctx/agent/sdk/runner.py:187-263`):

```python
from ctx import Agent, Runner

stream = Runner.run_streamed(agent, "Summarize this repo asynchronously")

async for event in stream:
    if type(event).__name__ == "_TextDelta":
        print(event.delta, end="", flush=True)
    elif type(event).__name__ == "_ToolCallStart":
        print(f"\n-> {event.tool_name}")

result = stream.result  # only valid after the async for exhausts
print("\n", result.final_output, result.usage)
```

| Event | Fields |
|---|---|
| `_AgentStartEvent` | `agent_name` |
| `_TextDelta` | `delta` |
| `_ToolCallStart` | `tool_call_id`, `tool_name` |
| `_ToolCallEnd` | `tool_call_id`, `tool_name`, `arguments` |
| `_ToolResult` | `tool_call_id`, `tool_name`, `output`, `is_error` |
| `_RunFinished` | `result`  --  consumed by `RunStreamed`, not yielded to you |

Reading `.result` before the iterator is exhausted raises a `RuntimeError` telling you to iterate first (`packages/ctx/src/ctx/agent/sdk/runner.py:250-258`).

## Agent

`Agent` is a mutable dataclass, so `clone(**overrides)` gives you a variant without touching the original (`packages/ctx/src/ctx/agent/sdk/agent.py:94-180`):

```python
@dataclass
class Agent:
    name: str
    instructions: str | Callable[[Any], str] | None = None
    model: str | None = None
    provider: Any | dict[str, Any] | None = None
    tools: list[Any] = field(default_factory=list)
    handoffs: list[Any] = field(default_factory=list)
    output_type: type[BaseModel] | None = None
    input_guardrails: list[InputGuardrail] = field(default_factory=list)
    output_guardrails: list[OutputGuardrail] = field(default_factory=list)
    tool_use_behavior: str = "run_llm_again"
    metadata: dict[str, Any] = field(default_factory=dict)
    needs_approval_tools: set[str] = field(default_factory=set)
```

(`packages/ctx/src/ctx/agent/sdk/agent.py:168-180`)

| Field | Meaning |
|---|---|
| `name` | Required. Must be a non-empty string; `__post_init__` raises otherwise, and it also validates `tool_use_behavior` (`agent.py:182-189`) |
| `instructions` | A string, or a callable receiving the run context |
| `model` | Model id, falling back to config when `None` |
| `provider` | A provider object or a dict. See below |
| `tools` | Functions from `@tool`, `BaseTool` instances, or another `Agent` |
| `handoffs` | `handoff(...)` results |
| `output_type` | A Pydantic model to validate `final_output` against |
| `input_guardrails`, `output_guardrails` | Guardrail lists |
| `tool_use_behavior` | `run_llm_again` (default) or `stop_on_first_tool` |
| `metadata` | Free-form; visible to guardrails and traces |
| `needs_approval_tools` | Tool names that pause for approval even under a permissive policy |

Methods: `compiled_tools`, `compiled_handoff_tools`, `all_tools`, `as_tool`, `clone`, `resolve_instructions`, `build_system_prompt`, `resolve_provider` (`packages/ctx/src/ctx/agent/sdk/agent.py:195-511`).

### Providers

`provider` accepts a live provider object, or a dict with any of the keys listed below:

```python
{
    "name",
    "sdk",
    "api_key",
    "base_url",
    "model",
    "max_tokens",
    "temperature",
    "thinking_level",
    "default_headers",
}
```

`resolve_provider` picks in this order (`packages/ctx/src/ctx/agent/sdk/agent.py:364-511`): a `BaseProvider` passes through untouched; a dict whose `name` matches the built-in provider catalog is built from that; a dict with a custom `name` requires both `sdk` and `base_url` and raises otherwise; anything else falls back to the environment-var and config path the CLI uses, which is why the quick-start program needs no `provider` at all.

## Tool registration

`@tool` wraps a sync or async function and builds a Pydantic params model from its type hints and docstring (`packages/ctx/src/ctx/agent/sdk/tools.py:252-312`):

```python
from ctx import tool


@tool(needs_approval=True, mutating=True)
def delete_file(path: str) -> str:
    """Delete a file permanently.

    :param path: Path to the file to remove.
    """
    ...
```

| Option | Default | Meaning |
|---|---|---|
| `name` | Function name | Override the tool name |
| `description` | Docstring summary | Override the description |
| `needs_approval` | `False` | Pause for human approval before running |
| `mutating` | `True` | `False` marks the tool read-only so a permission policy can skip it |
| `tool_icon` | `"→"` | Badge shown in the TUI |
| `input_guardrails` / `output_guardrails` | `None` | Per-tool guardrails |

Docstring formats understood: Sphinx `:param name:`, Google `Args:`, and NumPy `Parameters:` (`packages/ctx/src/ctx/agent/sdk/tools.py:79-109`). A `None` return is normalized to `"(no output)"`, and an exception becomes `ToolResult(success=False, result=f"Error: {exc}")` rather than aborting the turn.

An agent can be used as a tool too, with `agent.as_tool(...)` (`packages/ctx/src/ctx/agent/sdk/agent.py:266-287`). That returns a `_AgentAsTool` with `mutating = False` and icon `↪` (`packages/ctx/src/ctx/agent/sdk/tools.py:320-373`), so a nested run is not a write. To send the transcript onward, prefer a [handoff](#handoffs).

## Guardrails

Four decorators, two data contracts. Decorate a function and pass the result into an agent (`packages/ctx/src/ctx/agent/sdk/guardrails/__init__.py:28-158`):

| Decorator | Put it on | Data it receives | Tripwire raised |
|---|---|---|---|
| `@input_guardrail` | An agent's `input_guardrails` | `context`, `agent`, `input` | `InputGuardrailTripwireTriggered` |
| `@output_guardrail` | An agent's `output_guardrails` | `context`, `agent`, `output` | `OutputGuardrailTripwireTriggered` |
| `@tool_input_guardrail` | A tool (via `@tool(input_guardrails=[...])`) | `context`, `tool_name`, `tool_arguments` | `ToolInputGuardrailTripwireTriggered` |
| `@tool_output_guardrail` | A tool (via `@tool(output_guardrails=[...])`) | `context`, `tool_name`, `tool_result` | `ToolOutputGuardrailTripwireTriggered` |

Only the two agent-level decorators are wired into `Runner` today: input guardrails run before the first model call and output guardrails after the final output is produced, each set concurrently via `asyncio.gather`. The tool-level decorators are accepted by `@tool` and stored on the `FunctionTool`, but nothing in the runner invokes them yet -- treat them as reserved surface, not enforcement. A tripwire on an agent-level guardrail raises and aborts the run.

An agent-level guardrail and a tool-level one differ in return type. Agent guardrails return a `GuardrailFunctionOutput`; tool guardrails return a `ToolGuardrailFunctionOutput`.

```python
from ctx import Agent, GuardrailFunctionOutput, input_guardrail


@input_guardrail
def no_profanity(data):
    """Abort the run before any model call if the input is abusive."""
    if "damn" in data.input.lower():
        return GuardrailFunctionOutput(
            output_info={"reason": "abusive language"}, tripwire_triggered=True
        )
    return GuardrailFunctionOutput()


agent = Agent(
    name="Polite bot",
    instructions="Be courteous.",
    model="gpt-4o-mini",
    input_guardrails=[no_profanity],
)
```

The two output types (`packages/ctx/src/ctx/agent/sdk/guardrails/types.py:12-50`):

```python
@dataclass
class GuardrailFunctionOutput:
    output_info: Any = None
    tripwire_triggered: bool = False


@dataclass
class ToolGuardrailFunctionOutput:
    output_info: Any = None
    tripwire_triggered: bool = False

    @classmethod
    def allow(cls, output_info: Any = None) -> ToolGuardrailFunctionOutput: ...
    @classmethod
    def reject_content(
        cls, message: str, output_info: Any = None
    ) -> ToolGuardrailFunctionOutput: ...
    @classmethod
    def raise_exception(cls, output_info: Any = None) -> ToolGuardrailFunctionOutput: ...
```

`reject_content` builds an `output_info` of `{"rejected_message": message, ...}` -- the soft rejection, meant to give the model something actionable (`packages/ctx/src/ctx/agent/sdk/guardrails/types.py:36-46`). `raise_exception` sets `tripwire_triggered=True`, the hard stop. Neither runs today, for the same reason the tool-level decorators do not: the runner never invokes tool guardrails.

The data payloads are the dataclasses `_InputGuardrailData`, `_OutputGuardrailData`, `_ToolInputGuardrailData`, and `_ToolOutputGuardrailData` (`packages/ctx/src/ctx/agent/sdk/guardrails/types.py:53-82`). Your decorated function takes the same fields in the same order, so name the parameters as they appear. Note that `_ToolInputGuardrailData.tool_arguments` is a **JSON string** (`str | None`), not a dict  --  parse it before inspecting it.

## Handoffs

`handoff` turns one agent into a transfer target for another (`packages/ctx/src/ctx/agent/sdk/handoffs.py:43-79`):

```python
from ctx import Agent, handoff

billing = Agent(name="Billing", instructions="Handle refunds.", model="gpt-4o-mini")
support = Agent(
    name="Support",
    instructions="Route billing questions.",
    handoffs=[handoff(billing, tool_description_override="Transfer a refund request")],
)
```

`Handoff` is a `BaseTool` with `mutating = False` and icon `↪`, and its params model accepts an optional free-form `reason` (`packages/ctx/src/ctx/agent/sdk/handoffs.py:82-159`).

| Option | Meaning |
|---|---|
| `agent` | The `Agent` to transfer to |
| `tool_name_override` | Default is `transfer_to_<agent.name.lower().replace(' ','_')>` (`handoffs.py:109`) |
| `tool_description_override` | |
| `on_handoff` | Callback fired with `None` when the handoff tool executes (`handoffs.py:151-154`) |
| `input_filter` | Accepted and stored, but the runner never invokes it today |
| `input_type` | A Pydantic model used as the handoff tool's `params` schema instead of the default `reason` field (`handoffs.py:120-121`); the transcript itself is unchanged |

The runner detects a handoff by tool name: anything starting with `transfer_to_` (`packages/ctx/src/ctx/agent/sdk/runner.py:691`). On transfer, the active agent swaps and a synthetic user note tells the target agent to take over (`runner.py:719-726`):

```text
[handoff from Support → Billing. Take over the conversation from here.]
```

That is why every handoff tool name must keep the `transfer_to_` prefix  --  the prefix is the protocol. `RunConfig(nest_handoff_history=True)` is accepted (`packages/ctx/src/ctx/agent/sdk/run_config.py:43-44`), but the runner does not read it: the prior transcript is always carried forward.

## Approvals

The approval *types* exist and `RunResult` has the fields for a paused run, but the pause path is not reachable today. `ToolApprovalItem`, `ApprovalDecision`, and `RunState` are real (`packages/ctx/src/ctx/agent/sdk/approvals.py:15-104`), and `_run_impl` contains a branch that would return `interruptions` populated, `stop_reason=StopReason.TOOL_USE`, and a `state` snapshot (`packages/ctx/src/ctx/agent/sdk/runner.py:479-498`) -- but nothing ever appends to `pending_tool_calls`, so `interruptions` is always empty and `state` is always `None`.

Two related facts:

- `needs_approval=True` on `@tool` and `Agent.needs_approval_tools` are stored on the objects but never consulted by the runner.
- The underlying turn engine still enforces `ctx.core.permissions.check_permission` against your `~/.ctx/config.yml`. With the default `permissions.mode: prompt`, a `mutating=True` tool makes the engine emit a `ToolApprovalEvent` whose future nobody resolves -- the SDK runner does not handle that event, so the run hangs until `cancellation` fires. Mark tools `mutating=False` or set `permissions.mode: auto` to avoid it.

`RunState` carries the original input, the pending tool calls, the decisions you queue, the new items, and free-form metadata (`packages/ctx/src/ctx/agent/sdk/approvals.py:62-104`):

| Member | Meaning |
|---|---|
| `original_input` | The input that started the run |
| `pending_tool_calls` | `ToolCall`s awaiting a decision |
| `decisions` | Queued `_PendingDecision`s |
| `new_items` | Items generated so far, for inspection |
| `metadata` | Free-form |
| `approve(*items)` / `reject(*items)` | Queue decisions |
| `decision_for(call_id)` | Consume and return one decision |

A `ToolApprovalItem`'s `to_input_item` raises  --  an approval prompt is never replayed into a model request (`approvals.py:45-51`). Because `decision_for` is never called from the runner, queued decisions currently have no effect.

## Permissions

`PermissionPolicy`, `AutoApprove`, `AllowlistApprove`, `PromptApprove`, and `PermissionCallback` are defined (`packages/ctx/src/ctx/agent/sdk/permissions.py`), and `RunConfig.permission_policy` accepts one per run (`run_config.py:40-41`) -- but the runner never reads it. The classes describe the intended semantics:

| Policy | Behavior |
|---|---|
| `AutoApprove` | Every tool is `ALLOW` (`permissions.py:39-43`) |
| `AllowlistApprove(allowlist)` | A name in the list is `ALLOW`, everything else `PROMPT` (`permissions.py:46-55`) |
| `PromptApprove` (default) | `mutating=False` → `ALLOW`; an allowlisted `bash` head → `ALLOW`; else `PROMPT` (`permissions.py:58-100`) |

`PromptApprove.SAFE_BASH` is the read-only command list: `cat`, `head`, `tail`, `ls`, `pwd`, `wc`, `diff`, `which`, `file`, `stat`, `du`, `df`, `whoami`, `id`, `uname`, `date`, `realpath`, `dirname`, `basename` (`permissions.py:67-89`). Note it is a simpler check than the product's `ctx.core.permissions.check_permission`: no safe-`git` subcommand list and no shell-metacharacter rejection.

What actually gates a tool call today is the turn engine's `check_permission` against `~/.ctx/config.yml` (`permissions.mode`, default `prompt`), which is also what produces the hang described under [Approvals](#approvals). For what the TUI saves to `config.yml` and what the modes mean, read [permissions.md](permissions.md).

## Sessions

Four methods make a `Session` (`packages/ctx/src/ctx/agent/sdk/sessions.py:30-55`):

```python
session.get_items(limit=None)  # list[Any]
session.add_items(items)  # None
session.pop_item()  # Any | None
session.clear_session()  # None
```

| Implementation | Use |
|---|---|
| `InMemorySession(session_id=None)` | A run and its history die together (`sessions.py:63-90`) |
| `JSONLSession(path=None, *, session_id=None)` | Appends to disk, and the same file the TUI and headless runs produce |
| `SessionSettings` | Per-session settings such as an item `limit` (`sessions.py:23`) |

Cross-process sharing is the useful property: a `JSONLSession` pointed at a session written by a `ctx -p` run gives you that conversation to continue programmatically. See [storage-layout.md](storage-layout.md) for where those files land.

`JSONLSession` also exposes `session_id` and `path` properties if you need to log them (`sessions.py:219-225`). Skill discovery helpers live alongside: `load_ctx_skills(cwd)`, `load_builtin_ctx_skills()`, and `format_skills_for_prompt(skills)` (`packages/ctx/src/ctx/agent/sdk/skills.py:15-52`); the frontmatter rules are in [skills.md](skills.md).

## Tracing

Every run opens a `Trace` and a nested `Span`, so a processor registered once sees every run in the process (`packages/ctx/src/ctx/agent/sdk/runner.py:284-292`, `346-349`). The default processor list is empty until you add one (`packages/ctx/src/ctx/telemetry/processor.py:28-30`).

```python
from ctx import add_trace_processor, ConsoleTraceProcessor, enable_tracing

enable_tracing()
add_trace_processor(ConsoleTraceProcessor())
```

```text
[trace] ▶ agent_run (trace_3f1c...)
    [span] ▶ llm_call (span_8ab2...)
    [span] ■ llm_call (span_8ab2...) 1204.3ms
[trace] ■ agent_run (trace_3f1c...) 2421.0ms
```

| Symbol | Where |
|---|---|
| `Trace`, `trace(...)` | `Trace` is a context manager; `trace(...)` is a context manager *or* decorator, and a nested trace becomes a span of its parent (`tracing_impl.py:69-113`, `173-249`) |
| `span(...)` | Context manager for one operation (`tracing_impl.py:141-171`) |
| `current_span()`, `current_trace()` | The active objects, via contextvars (`tracing_impl.py:112`, `136-139`) |
| `TraceProcessor` | Protocol: `on_trace_start`, `on_trace_end`, `on_span_start`, `on_span_end` (`processor.py:9-21`) |
| `ConsoleTraceProcessor` | `[trace]` / `[span]` lines to stderr with millisecond durations (`exporters/console.py:12-45`) |
| `JSONLTraceProcessor(path)` | One JSON object per event; parents are created. **It truncates the file on construction** (`exporters/jsonl.py:13-25`) |
| `enable_tracing()` / `disable_tracing()` | Global switch (`tracing_impl.py:48`, `53`) |
| `add_trace_processor(p)` | Appends to the global chain (`tracing_impl.py:58-66`) |

Set `CTX_SDK_DISABLE_TRACING` to `1`, `true`, `yes`, or `on` in the environment to make `span()` a no-op across the process (`packages/ctx/src/ctx/telemetry/tracing_impl.py:33-49`). Per run, `RunConfig.tracing_disabled=True` and `RunConfig.trace_include_sensitive_data=False` suppress the trace or strip inputs and outputs from it (`packages/ctx/src/ctx/agent/sdk/run_config.py:33-38`).

## RunConfig

| Field | Meaning |
|---|---|
| `max_turns` | Model turns before stopping |
| `session_input_callback` | `(history, new_input) -> final list`; control exactly what the model sees (`run_config.py:23-29`) |
| `session_settings` | Per-run `SessionSettings` override |
| `tracing_disabled` | Skip this run's trace |
| `trace_include_sensitive_data` | Include model inputs and outputs in the trace |
| `permission_policy` | Per-run policy override |
| `nest_handoff_history` | Declared; the runner does not read it yet |
| `custom` | Free-form data attached to the run |

(`packages/ctx/src/ctx/agent/sdk/run_config.py:12-47`)

## Worked example

A two-agent setup with an agent-level input guardrail, a handoff, and JSONL tracing. This runs as written once a provider is configured. Note `get_weather` is `mutating=False`: with the default `permissions.mode: prompt`, a mutating tool would stall on an unanswered approval prompt (see [Approvals](#approvals)).

```python
import json

from ctx import (
    Agent,
    GuardrailFunctionOutput,
    JSONLTraceProcessor,
    Runner,
    add_trace_processor,
    handoff,
    input_guardrail,
    tool,
)


@input_guardrail
def block_private_locations(data):
    text = data.input if isinstance(data.input, str) else json.dumps(data.input)
    if "Private-" in text:
        return GuardrailFunctionOutput(
            output_info={"reason": "private location"}, tripwire_triggered=True
        )
    return GuardrailFunctionOutput()


@tool(mutating=False)
def get_weather(city: str) -> str:
    """Look up the current weather for a city.

    :param city: City name.
    """
    return f"Sunny, 21C in {city}"


billing = Agent(
    name="Billing", instructions="You refund charges. Restrained and terse.", model="gpt-4o-mini"
)

support = Agent(
    name="Support",
    instructions="Answer weather questions. Transfer anything about a refund "
    "to the billing agent.",
    model="gpt-4o-mini",
    tools=[get_weather],
    handoffs=[handoff(billing)],
    input_guardrails=[block_private_locations],
)

add_trace_processor(JSONLTraceProcessor("/tmp/ctx-trace.jsonl"))

result = Runner.run_sync(support, "Weather in Tokyo?")
print(result.final_output)
print(result.agent_name, result.usage)
```

The trace lands in `/tmp/ctx-trace.jsonl` with one object per trace and span event. If the model calls the `transfer_to_Billing` handoff, `result.agent_name` is `"Billing"`.

## Known gaps

- The streamed event classes are underscore-prefixed (`_TextDelta`, `_ToolCallStart`, ...), so matching on the type name is the only stable dispatch. They are not exported from `ctx` (`packages/ctx/src/ctx/agent/sdk/runner.py:186-221`).
- `Agent` is generic over a context type (`Agent[TContext]`), but `context` is passed as `Any` at runtime and there is no runtime check that the type parameters agree (`packages/ctx/src/ctx/agent/sdk/agent.py:94-95`).
- A handoff is recognized *only* by the `transfer_to_` tool-name prefix (`runner.py:691`); an override that breaks that prefix silently becomes an ordinary tool call.
- Several declared surfaces are not wired into the runner: `needs_approval` / `needs_approval_tools` / `permission_policy` / `PermissionCallback`, tool-level guardrails, `RunConfig.nest_handoff_history`, and `handoff(input_filter=...)` are all stored but never read (`packages/ctx/src/ctx/agent/sdk/runner.py`). The approval pause branch in `_run_impl` is therefore unreachable, and `decision_for` is never called.
- Worse, the turn engine still enforces `check_permission` from `ctx.core.permissions` against `~/.ctx/config.yml`. Under the default `permissions.mode: prompt`, any `mutating=True` tool emits a `ToolApprovalEvent` the SDK runner never answers, so the run hangs until `cancellation` is set (`packages/ctx/src/ctx/agent/turn.py:1100-1121`, `336-342`). Use `mutating=False` tools or `permissions.mode: auto`.
- `RunState`'s docstring says to "pass this object back to `Runner.run`", but `Runner.run`, `run_sync`, and `run_streamed` accept no `state` argument (`packages/ctx/src/ctx/agent/sdk/runner.py:269-276`, `295-301`, `329-336`), and `decision_for` is never called from the runner. The run pauses and hands you the decisions; continuing after them is not wired up.
- The default processor list is empty until you add one, so a run with no `add_trace_processor` produces no trace output at all (`packages/ctx/src/ctx/telemetry/processor.py:28-30`).
- `Agent.as_tool` spawns a nested run with no recursion guard. An agent that lists itself as its own tool will recurse until `max_turns` runs out.
