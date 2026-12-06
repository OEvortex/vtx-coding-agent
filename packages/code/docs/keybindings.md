# Key bindings

The composer's full key map, as listed under the commands in `/help` (`KEY_BINDINGS` in `packages/code/src/ctx/code/commands/__init__.py`). Rows marked *Keys* in `/help` are reference only — selecting one does not fill the composer.

## Swarm board

| Keys | Action |
|---|---|
| `left` | Open the swarm board when the composer is empty; `esc` leaves |
| `alt+s` | Open the swarm board from anywhere |

## Transcript and composer navigation

| Keys | Action |
|---|---|
| `ctrl+g` | Fold the sidebar's sections |
| `alt+t` | Hide / show the whole sidebar for this session |
| `alt+q` | Expand / collapse the queued prompts while a turn runs |
| `ctrl+f` | Search the transcript |
| `n` / `N` | Next / previous search match |
| `ctrl+end` | Jump to the latest message |
| `pgup` / `pgdn` | Scroll the transcript — or the composer once it fills the screen |
| wheel | Scroll the transcript |
| `shift+drag` | Select text |

## Editing

| Keys | Action |
|---|---|
| `ctrl+r` | Search prompt history |
| `ctrl+v` | Attach a clipboard image, or paste text |
| `ctrl+x` | Drop the attached images |
| `ctrl+z` / `ctrl+y` | Undo / redo the composer |
| `alt+b` / `alt+f` | Move by word |
| `ctrl+left` / `ctrl+right` | Move by word |
| `ctrl+y` | Yank the last kill |
| `alt+y` | Cycle the kill ring |
| `alt+enter` | New line without sending — or steer the running turn when it is busy |
| `ctrl+o` | Expand a `!cmd` shell block's output |

Note the newline key is `alt+enter`: terminals send a distinct sequence for it, while `shift+enter` usually arrives as plain `enter` and would submit. While a turn is running, `alt+enter` sends the composer's text into that turn instead (a steer), and plain `enter` queues it for after.

## Modes and exit

| Keys | Action |
|---|---|
| `tab` / `shift+tab` | Cycle reasoning effort / permission mode |
| `left` / `right` | In the `/model` picker: step the highlighted model's thinking effort down / up (per model, applied by `enter`; also `ctrl+b` / `ctrl+f`) |
| `esc` | Interrupt the turn, or clear the composer |
| `ctrl+d` | Exit when the composer is empty |
| `ctrl+c` twice | Exit |

The picker's arrows cycle only the levels that model can express — the catalog's
`thinking_level_map` intersected with the transport's effort enum — so a model
without a thinking surface falls through to the usual picker keys (`right`
confirms, `left` closes). A model that thinks but publishes no effort ladder
shows `effort fixed` in the cluster's column instead of an editable one — deepai's
own models (`deepai-cyber`, `mimo-2.6-*`, `minimax-m3`) are the shipped example,
since neither the provider nor models.dev lists a level for them. Each model keeps
its own pending level while the picker is open, the way prime-agent's selector
seeds `←`/`→` per catalog entry.
