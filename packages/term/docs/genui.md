# ctx.term.genui — generative UI for the terminal

A model answers with a small declarative program instead of (or inside)
prose, and the host paints it as styled rows **while it streams**. This is
the terminal port of the "Intelligent UI" pattern: a fixed component
catalog, `$variables` for state, `@functions` for computation, and actions
for what the page cannot compute itself.

Pure stdlib, no terminal required to render: `render(source, cols)` is a
function of text and width, like `markdown.render`.

## The language (OpenUI Lang 1.0 subset)

One assignment per line; `root` is the entry point and should be written
first so the shell appears immediately during streaming. References may be
used before they are defined (hoisting) — during streaming they render as
nothing until their definition arrives.

```text
root = Card([head, slider, total])
$years = 30
head = Title("Savings over " + $years + " years", "lg")
slider = Slider($years, 1, 50, 1, "Years")
total = Text(@Format(10000 * @Pow(1.05, $years), "currency", 0))
```

- Literals: strings (`"..."`, with `\n` escapes), numbers, `true`/`false`/`null`, arrays, objects (`{key: value}`).
- Operators: `+ - * / %`, comparisons, `&& || !`, ternary `cond ? a : b`, parentheses. `+` concatenates when either side is a string. Division by zero and other bad operations evaluate to `null`, never raise.
- `$name` is mutable state (defaults are literals); a plain `name` is a definition other statements reference. `list.field` extracts a field from every row.
- Components are positional calls: `Title("Hi", "lg")`, `Row([a, b], 2)`. See `system_prompt()` for the full terminal catalog.
- `@functions` compute; `@Each(list, "x", template)` maps a list (the loop variable exists **only** inside the template). A bad argument makes a call evaluate to `null`.
- Actions: `@Set($var, value)`, `@Reset($vars...)`, `@ToAssistant(msg, context?)`, `@CopyToClipboard(text)`, `@OpenUrl(url)`, combined with `Action([...])`. A `Button` with no action sends its label via `@ToAssistant`.

## API

| Symbol | Purpose |
|---|---|
| `GenUI(source="")` | One program under construction (see below). |
| `render(source, cols, *, streaming=False)` | Stateless one-shot paint. |
| `parse_mouse_event(event)` | `mouse:wheelup:10:5` → `("wheelup", row, col)` 0-based, or `None`. |
| `extract_segments(text)` | Split a markdown reply into `Segment("text" \| "genui", text, closed)` around ```` ```genui ```` fences; an unclosed final fence is still streaming. |
| `system_prompt(*, extra_rules=None)` | Full-program prompt (the model's whole reply is one program). Also shipped as a copy-paste file: [genui-prompt.md](genui-prompt.md). |
| `fence_prompt()` | Snippet for hosts that let the model mix prose with ```` ```genui ```` blocks. |
| `Segment` | Frozen dataclass: `kind`, `text`, `closed`. |

### `GenUI`

Plain state, host owns the loop — the same contract as `Menu`/`Composer`:

```python
ui = genui.GenUI()
ui.feed(chunk)                     # per streamed token chunk
rows = ui.render(width, streaming=True)   # display-only while streaming

# stream ended:
rows = ui.render(width, interactive=True)
while ui.handle_key(key):          # Tab/shift+tab cycle focus
    rows = ui.render(width, interactive=True)
    for action in ui.drain_actions():     # "@ToAssistant" / "copy" / "open_url"
        ...
```

- `is_complete` — parses with no skipped lines and every reference resolves.
- `errors` — skipped (half-written) lines, `line N: ...`. Empty when complete.
- `state` — the `$variables`, readable/writable by the host if it must.
- `focusables` — widgets registered by the most recent `render`, in order.
- `handle_key(key)` — one `ctx.term.keys` event; returns `True` if consumed. Arrows operate the focused widget (slider step, choice selection), Tab cycles buttons/pressables/inputs, typing edits a focused `Input`, Enter/Space activates. Unfocused keys return `False` so the host's composer keeps them.
- `activate()` — run the focused widget's action.
- `handle_mouse(action, row, col)` — one mouse report in the rendered
  frame's coordinates (see `parse_mouse_event`): clicking focuses and
  applies the widget under the cell (sliders take their value from the
  column and drag while held, segmented/radio/select pick the clicked
  option, buttons/pressable/checkbox activate, inputs focus), `move`
  hovers (and drags a held slider), wheel steps the widget under the
  pointer. Returns whether the widget consumed it.
- `drain_actions()` — `[{"kind", "text", "context"}]` in order. `copy` is also written to the terminal clipboard immediately; `assistant`/`open_url` are the host's to act on.
- `reset_state()` — restore every `$variable` to its declared default (what `@Reset` does per-variable).

## Terminal adaptations (vs. the web reference)

| Web | Terminal here |
|---|---|
| Mouse click / hover | Keyboard focus ring (`▸`), `Tab`/`Shift-Tab`, arrows, Space/Enter, typing |
| Pixels, CSS flex | Terminal cells via `ansi` widths; `Row` scales/truncates, `wrap` packs lines |
| `Map` (MapLibre) | Numbered place list with coordinates + `A → B` route line |
| `SearchImage` / `Image` | `[image: subject]` placeholder (no network fetches from a renderer) |
| `Chart` (canvas) | ASCII bars grouped by series, sparklines for line/area, `*` scatter grid, stacked proportion bar + legend for pie/donut |
| `Svg` / `HtmlView` / `YouTube` | Caption / text stub — contents the terminal cannot honestly run are labelled, not executed |
| `Carousel` / `Popover` / `Flashcard` | Flattened to their content (no scroll-snap, hover or flip) |
| Empty coloured `Box` (progress bar) | One row of `█` at the requested width |
| `height: 64` (px) | At most 12 rows (~16px per row), never a screenful of blanks |

Unsupported components/functions degrade to their first content argument
and are recorded, never raised — a finished answer must always paint.

## Host integration (the host's job, not wired in `ctx`)

`ctx-term` stays product-neutral and this module has no consumer in the
`ctx` agent today — genui lives in `ctx-term` only. A host that wants
model-streamed UI wires it in three places, mirroring the patterns a TUI
already has (the demo's `LiveReply` is a worked miniature):

1. **Prompt**: add `system_prompt()` (whole-reply mode) or
   `fence_prompt()` (mixed prose + ```` ```genui ```` blocks) to the
   agent's instructions, gated by a setting so plain chat stays plain.
2. **Block**: split the streamed reply with `extract_segments`; render
   prose as markdown as before and each program through a persistent
   `GenUI` fed only the newly streamed suffix, so `$state` survives
   across frames and key/mouse presses.
3. **Keys/mouse**: pick a focus gesture that does not steal the composer
   (e.g. a toggle key onto the latest finished interactive answer);
   while focused, route keys to `handle_key` and mouse reports (via
   `parse_mouse_event`) to `handle_mouse` first, let unconsumed input
   fall through to the composer, and turn drained actions into effects:
   `@ToAssistant` submits the next turn, `@CopyToClipboard` notices,
   `@OpenUrl` opens the browser. Starting a new run should exit focus.

## Demo

`examples/genui_demo.py` streams a built-in reply (prose + a savings
calculator exercising every interactive widget: sliders, segmented
control, radio group, select, checkbox, text input, pressable card, icon
and regular buttons, chart and table) character by character in a real
terminal, then hands you the mouse and keys — click/drag/wheel widgets,
hover highlights, wheel or PgUp/PgDn scrolls — no model or API key involved:

```bash
uv run python packages/term/examples/genui_demo.py            # live, interactive
uv run python packages/term/examples/genui_demo.py --static 80  # finished frame only
uv run python packages/term/examples/genui_demo.py --speed 3 --source reply.txt
```
