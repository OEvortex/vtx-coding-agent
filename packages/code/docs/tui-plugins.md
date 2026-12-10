# Patching the TUI

Every drawing point in vx's terminal UI is addressable. A plugin row can wrap one
function, rewrite one block's rows, or replace a whole panel — and undo it — without
importing `ctx.code`.

## The rows vx contributes

vx adds three rows to the harness's `tui` bundle at boot, so any profile stacking `tui`
has them. None of them is special-cased in `app.py`: they register through `ctx.tui`
like any third-party row would, and removing a row removes its pixels:

| Row | Service | What it does |
|---|---|---|
| `tui-ext` | `ctx.tui` | The patch surface this document describes |
| `ads` | `ctx.ads` | The FreePi sponsor banner, and its ticket on the next request |
| `credits` | `ctx.credits` | The FreePi credit meter the statusline shows |

## The service

A row that declares `inject=("tui",)` receives `ctx.tui`:

```python
def apply(ctx, config):
    tui = ctx.require("tui")
    tui.wrap("footer.hint_row", add_session_clock)
```

Nothing else changes: the row is inserted in a profile patch like any other.

```yaml
# ~/.ctx/profiles/default/cordis.yml
- insert:
    - id: my-tui
      name: my_package.plugins:PLUGIN
```

## Three operators

| Operator | Receives | Use it for |
|---|---|---|
| `wrap(slot, fn)` | the next callable | Delegate, or replace around it |
| `replace(slot, fn)` | — | Drop the original entirely |
| `observe(slot, fn)` | each result | Metering, logging, telemetry |

`wrap` is the one to reach for: `fn(next_callable)` returns the replacement, and
calling `next_callable(...)` with the same arguments runs everything the patch is
stacked on.

```python
def add_session_clock(next_row):
    def row(**kwargs):
        return f"{kwargs.get('right', '')} · {time.strftime('%H:%M')} · " + next_row(**kwargs)
    return row

ctx.tui.wrap("footer.hint_row", add_session_clock)
```

Ops apply in registration order, so a later op sees what an earlier one returned.
Every op returns a disposer; a plugin that unloads must call it, or register it on
the composition:

```python
ctx.effect(ctx.tui.wrap("footer.hint_row", add_session_clock))
```

## The seams

A seam is a named callable. `ctx.tui.slots` lists the ones loaded so far, and the
module that owns a slot is imported on demand, so a patch may arrive before the
frame first draws.

| Seam | Signature |
|---|---|
| `footer.hint_row` | `(*, cols, permission, model, effort, context_used, context_total, workspace, branch, right) -> str` |
| `footer.context_meter` | `(used, total, cells=10) -> str` |
| `footer.compact_model` | `(model) -> str` |
| `footer.effort_cluster` | `(levels, current) -> str` |
| `footer.activity_note` | `(label, started, now, queued=0) -> str` |
| `footer.attachment_row` | `(attachments, cols) -> str` |
| `footer.model_panel` | the `/model` picker rows |
| `sidebar.rows` | `(self, width, height) -> list[str]` |
| `sidebar.cols` | `(cols, rows) -> int` |
| `panels.rows` | `(self, width, height) -> list[str]` |
| `panels.rule` | `(corner, left, right, width) -> str` |
| `blocks.spacing` | `(previous_kind, kind) -> int` |
| `blocks.tool_row` | `(block, width, lead) -> str` |
| `blocks.tool_group_header` | `(calls, width) -> str` |
| `blocks.usage_cards` | `(session, report, width) -> list[str]` |
| `splash.paint` | `(term, *, cwd, note) -> Painter` |
| `splash.welcome` | `(width) -> list[str]` |
| `swarm.tool_glyph` / `swarm.spinner` / `swarm.duration` | per-tool glyph, spinner frame, duration label |
| `swarm.person_style` | `(name, index=None) -> str` |
| `styles.sheet` | `() -> str` (the whole stylesheet) |
| `usage.aggregate` | `(days, *, today=None) -> UsageReport` |
| `width.resolve` | `(term) -> bytes` |

## Everywhere else

Anything without a seam is still patchable by address, `"module:attr"`:

```python
ctx.tui.patch("ctx.code.tui.blocks:Welcome.rows", lambda rows: rows)
ctx.tui.patch("ctx.code.tui.footer:CONTEXT_CELLS", 4, kind="replace")
```

Callables are wrapped (your function receives the original); any other value is
installed as given, so constants, `@dataclass` defaults and module-level tables
work too. Dotted paths reach into a class, which is how every block type is
covered — `Welcome`, `ToolGroup`, `RecapCard`, and the ones your own package adds.

## Every transcript block at once

`tui.block_rows(fn)` transforms the rows of every block as it is added:

```python
def stamp(block, width, rows):
    return [f"{time.strftime('%H:%M')} {row}" for row in rows]

ctx.effect(ctx.tui.block_rows(stamp))
```

Return `None` to leave a block alone. Block transforms compose with per-class
patches instead of shadowing them.

## Contributing to the frame

Patching changes what is drawn. **Contributing** adds to the frame, and is how the
FreePi panel and meter exist at all — `app.py` decides nothing provider-specific, it
asks the composition and draws what comes back.

Three contributors, all registered on `ctx.tui` and all returning a disposer:

| Method | Shape | Where it lands |
|---|---|---|
| `frame_rows(fn)` | `fn(frame) -> list[str]` | Above the composer, out of the transcript's rows |
| `status_segment(fn)` | `fn(frame) -> str` | In the statusline, after the context meter |
| `tick(fn)` | `fn(frame) -> None` | Every ticker pass (~20 fps), for fetching |

The argument is a fact sheet, never the frame itself:

```python
ext.Frame(
    cols=100, height=26,          # room, so a contributor can fold itself down
    provider="freepi",            # the provider serving this turn
    model="particle",             # the model in use
    prompt="refactor the parser", # the last human turn, when asked for
)
```

The ticker is hot, so a contributor that fetches must schedule rather than await:
`ctx.code.tui.poll.Polled` is the small helper both FreePi rows use — one request in
flight, never two, and no work at all without a loop.

```python
def apply(ctx, config):
    ctx.provide("clock", CLOCK)
    tui = ctx.require("tui")
    ctx.effect(tui.frame_rows(lambda frame: [CLOCK.render(frame.cols)]))
    ctx.effect(tui.tick(lambda frame: CLOCK.refresh_if_due()))
```

A contributor decides for itself whether a frame concerns it. That is the whole point:
the gate for FreePi lives in the FreePi rows, not in the app.

## What a patch may rely on

- **Repaints happen.** Any accepted op bumps `ext.generation` and invalidates the
  viewport, so a patch applied in a running session shows on the next frame.
- **A broken patch loses only itself.** A `wrap` factory that raises, or an op that
  does not return a callable, is skipped with a warning; a patched call that raises
  falls back to the unpatched function, so the terminal keeps drawing.
- **Rows stay cached.** Block transforms run inside the row cache; a block is
  re-rendered when its own revision, the width, or the patch generation changes.
- **Headless is unaffected.** Without the `tui` bundle there is no `ctx.tui` row and
  no UI work is done at all.

## Testing a patch

```python
from ctx.code.tui import ext, footer

def test_clock_row():
    ext.reset()
    dispose = ext.wrap("footer.hint_row", add_session_clock)
    assert footer.hint_row(cols=80, permission="", model="", effort="",
                           context_used=0, context_total=None, workspace="/tmp")
    dispose()
```

`ext.reset()` undoes every patch and is what vx's own suite does between cases.

## The sponsor banner

FreePi's free tier will not serve a completion until the session has shown an ad
(`403 ads_required`). So while the model in use is a FreePi model, the frame carries
the sponsor card above the input bar, and the ad that was actually **painted** sends
its ticket on the next request as `x-freepi-ad-token` — once, for the turn it paid
for. That is the CLI's rule, and `ctx.ads` implements it:

```
┌ AD ░▒▓ ───────────────────────────────────────────────┐
│ Ship faster with FreePi                               │
│ Unlimited free tokens across the models you already use.│
│                                ▸ Open the dashboard    │
└───────────────────────────────────────────────────────┘
```

- The card sits **above the input bar**, so the transcript reads down into it and
  the ad stands next to the composer it pays for.
- `ctx.ads` is the same `Banner` the frame draws, so the ticket and the card can
  never disagree about which ad is on screen.
- Below 60 columns — or 20 rows — the card folds to the CLI's one-line form: `AD ▚ …`.
- An empty slot is refetched every two minutes rather than every ten, so a blank
  banner does not read as broken.
- Nothing is drawn when the slot comes back `204`: an empty frame is the honest
  answer, and `Banner.note` carries the reason for anyone debugging it.

The card appears while a FreePi turn is in flight on an account the service is
filling ads for:

```sh
uv run vx --provider freepi --model particle
uv run python scripts/tui_snapshot.py --cols 100 --rows 26 --wait 10 \
    --out snap.png -- uv run vx --provider freepi --model particle
```

A plugin may replace the banner wholesale — `ctx.ads` is an ordinary service and the
card is drawn by `ctx.code.tui.ad.render_rows`, which is a plain function.

### The side of this that is not an ad

A FreePi account is metered per day, so the same model gate adds one segment to the
statusline:

```
auto · particle · high · 4k/4k cr · ~/project (main)
```

That reading is `GET /me` — credits left of the day's allowance, or the dollar cap when
credits are not reported — refreshed once a minute and never polled after a failure.
`ctx.credits` holds it, and `footer.hint_row(..., extra=[...])` is what puts it in the
row, so any plugin can add a segment the same way.

Inside the last hour of the day the reset joins the row, and the moment it passes the
reading is refetched rather than left to age:

```
auto · particle · high · 4k/4k cr · refills 42m · ~/project (main)
```

### The gate: provider **and** model

`ctx.code.tui.freepi.is_freepi_turn(provider, model)` is the only condition that shows
either the card or the meter, checked on every frame and every tick:

- the provider must be `freepi`, and
- the model in use must be one FreePi serves — answered from FreePi's own catalog (the
  cached id set plus its fixed known models), falling back to the provider's word only
  for an id no catalog knows.

Either half alone is not enough: a FreePi model routed through another provider is not
ad-gated, and another provider's model on a FreePi account has no credits of its own.
Switching to either kind of mismatch takes the card down on the next frame, clears the
meter on the next tick, and `x-freepi-ad-token` is only ever stamped on a FreePi
request — so nothing leaks onto another provider's wire.
