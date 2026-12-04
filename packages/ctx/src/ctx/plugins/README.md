# ctx.plugins

The plugin kernel: one composition is a list of addressable plugin rows.

Read [../docs/plugins.md](../../docs/plugins.md) for the full contract. This page
covers the public surface of the package itself.

## Layout

| Module | Owns |
|---|---|
| `context.py` | `Context`: the service table, reversible effects, scoped children, typed service accessors |
| `events.py` | `DispatchMode` and `EventHub`: one dispatch mode per event name, waterfall middleware |
| `event_contract.py` | The event names `api.on` accepts, their dispatch modes, and how blocking returns merge |
| `plugin.py` | `Plugin`, the `plugin()` decorator, the `Service` base class, `as_plugin` |
| `loader.py` | `Row`, patch layers (`insert`/`set`/`replace`/`override`/`remove`), config validation, the import resolver |
| `host.py` | `PluginHost`: mount, unmount, dispose, status |
| `profile.py` | Profiles, bundles, `load_profile`, `dump_config` |
| `bootstrap.py` | `boot`, `active_host`, `active_context`, `reset` — the running composition |
| `install.py` | The `ctx plugin install` gate: compatibility check, exact-pair exemptions |
| `bus.py` | `EventBus` — the bus-shaped view of the composition's `EventHub` the agent loop emits through |
| `tui.py` | `TUIChannel` + `install`/`uninstall` — the TUI as a `ctx.ui` provider |
| `services.py` | The typed façades: `ToolService`, `LLMService`, `SessionService`, … |
| `builtins/` | CTX's own subsystems as rows: `services/` provide `ctx.<key>`, `tools/` register one tool each |
| `errors.py` | `PluginError` and its subclasses |

## Minimal use

```python
from ctx.plugins import PluginHost, load_profile

host = PluginHost(load_profile("base"))
ctx = host.mount()
tools = ctx.tools.assemble()
host.dispose()
```

## Rules the kernel enforces

- A row that names a service nobody provides fails the whole mount, naming the key.
- A config that does not satisfy the plugin's pydantic schema fails with every
  offending field and the row id.
- Two rows in one layer with the same id fail; across layers the later wins.
- Re-declaring an event's dispatch mode with a different mode fails.
- `override` has no meaning in a bundle layer, which starts from an empty list.

Nothing here imports `ctx.code`. `context.py`, `events.py`, `plugin.py`,
`loader.py`, `host.py`, and `errors.py` import nothing from `ctx` at all;
`services.py`, `profile.py`, and `builtins/` reach upward deliberately.

There is no extension system: everything that wants to add a tool, a command,
an event handler, or a service is a plugin row in a profile. See
[docs/plugins.md](../../docs/plugins.md).

## The agent loop as stages

The loop itself is composed from services, so a profile can swap any stage
without touching `ctx.agent`:

| Service | Stage | Default |
|---|---|---|
| `ctx.agentLoop` | build + run one engine | `ctx.agent.loop.Agent` |
| `ctx.turnEngine` | one turn (stream + tool batch + recovery) | `ctx.agent.agent_runner.run_agent_turn` |
| `ctx.toolExecutor` | one tool call (gate, approval, hook, execute) | the turn runner's stock pipeline |
| `ctx.permissions` | the approval decision (`allow`/`prompt`/`deny`) + `guard()` owner policy | `check_permission` + tightening rules |
| `ctx.compaction` | overflow check + summary between turns | `ctx.agent.compaction_check.check_overflow` |
| `ctx.agentInstances` | live-agent registry (`create`/`resume`/`dispose`) | tracks runtime-built agents |

`ctx.agentLoop` hands the engine the composition's context, and the engine
resolves each stage from it. A standalone engine (the SDK, tests) has no
composition and uses every default. To replace a stage, provide the service
from a row with the same `ctx.<key>`; the loop picks it up on the next run.

## Loop extension events

Inside those stages the loop dispatches dsh-style waterfall events through
`ExtensionBus.waterfall(event, value, **payload)` — handlers subscribe with
`bus.on(event, fn)` as `fn(event, value, next_, **payload)`, call `await
next_()` to delegate downstream, or return without it to short-circuit.
Plugin rows can subscribe to the same events through `ctx.on(name, fn)` on
the hub directly; those handlers use the hub's own waterfall signature
`fn(value, next_, **payload)` — both doors run in one chain in
subscription order:

| Event | Fires | Decision keys |
|---|---|---|
| `agent_pre_step` | before each model turn | `reject`, `system_prompt`, `inject`, `compact` |
| `agent_request` | before the provider stream opens | `system_prompt`, `messages`, `tools` |
| `agent_request_error` | on a failed stream attempt | `retry`, `abort`, `compact` |
| `tools_pre_execute` | after approval, before execute | `deny`, `arguments` |
| `tools_post_execute` | after execute, before result | `result` |
| `tools_result` | serial observe of each result | — |
| `agent_turn_stopping` | serial, after the last step | — |
| `step_start` / `step_end` | serial, around each model turn | — |
| `agent_inbox_inserted` / `agent_inbox_claimed` | serial, inbox lane mutations | — |

`Agent.followup`/`steer`/`inject` feed the two-lane inbox (`next_turn` /
`next_step`); `ConversationRuntime` exposes the same methods as passthroughs.
