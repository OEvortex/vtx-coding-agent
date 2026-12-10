# Changelog

All notable changes to vx are documented in this file. The format is based on
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project
adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [2.0.3] - 2026-12-10

### Added

- **Tool-schema compatibility for patch operations** — provider transports now
  flatten unsupported `oneOf` schemas and retry once when a provider rejects the
  schema, preventing otherwise valid `apply_patch` calls from failing.

- **`alt+t` closes the sidebar** — a session-wide toggle for the whole panel,
  alongside `ctrl+g` which folds its sections. It is the only thing that closes
  the panel now: it opens when work appears and stays open (even after the plan
  or the tasks finish) until `alt+t` closes it.
- **`bash` status/kill/send_input default to the latest task** — omitting
  `task_id` acts on the most recent *running* task instead of erroring, so the
  model can read, answer or stop "the thing that is running" without first
  copying a `jN` out of `list`.
- **Drag the sidebar divider to resize it** — hold left-click on the rule and
  drag to set the panel width for the session (clamped so the transcript keeps
  at least 24 columns). The width resets with the session. While dragging, the
  transcript is rendered at its last width and reflowed once on release, so the
  edge tracks the pointer without re-wrapping the whole transcript per motion.
- **Live turn stats as a quiet footer line** — the foot of the sidebar shows
  `182 tok/s · 92%` (decode speed and prompt-cache hit), no header or bars. It
  streams while a turn runs (tps counts from a char estimate until the provider
  reports real usage) and keeps the last turn's numbers when idle; it disappears
  when there is nothing measured yet.
- **Queued prompts and mid-turn steering** — while a turn runs, a prompt you
  submit queues for after it (`↩`), shown as `▸ N queued (alt+q to view)` above
  the composer; `alt+q` expands the list. `alt+enter` instead steers the running
  turn (delivered before its next model call), and a hint line above the composer
  says which key does which.
- **`bash` takes a `cwd`** — run a command in another directory with `cwd=`
  instead of prefixing `cd … && …`; relative paths resolve against the session
  cwd, and a missing directory is refused. It applies to foreground runs, the
  foreground-then-background promotion, and `background=true` jobs alike.

### Changed

- **`apply_patch` ops are now a discriminated union; field aliases removed**
  — each op sets `"op": "replace" | "insert" | "create"` and the schema
  requires exactly that variant's fields (`old_str`+`new_str`,
  `insert_line`+`new_str`, or `new_file_content`), instead of one flat
  object with four optional fields where wrong combinations silently ran a
  different operation (a stray `new_file_content` overwrote the whole
  file). The guess-the-field-name aliases (`file_path`, `old`, `new`,
  `content`, …) and flattened key/value-pair `ops` shapes are gone — wrong
  shapes now fail validation naming the missing field. Descriptions also
  state first-occurrence replace, 1-based insert indexing, and
  create-overwrites semantics. The union is emitted as `anyOf`, not
  `oneOf` — several providers and grammar-compiled gateways reject
  `oneOf` in tool schemas outright — and the Chat/Responses/Anthropic
  transports flatten any remaining `oneOf` tool schemas and retry once
  when a provider 400s on them, instead of failing the turn.
- **Notices render as a gutter line** — a tone-coloured glyph behind a `│`
  rule, with the body after it. When a notice has more (a log tail, an error
  body) a right-aligned `▸ detail` chip folds it; `ctrl+o` expands it inline
  under the rule and flips the chip to `▾`.
- **A finished terminal lingers, then drops** — a task that exits stays in the
  Terminals list for a few seconds so its final state is readable, then drops;
  once nothing is running or lingering the section hides on its own. The
  registry still keeps finished jobs so `bash` status can read their output.
- **A finished plan leaves the panel on its own** — once the model closes the
  plan (every step done, or cleared) the PLAN section lingers a few seconds so
  the final state is readable, then hides. A new open plan brings it back; the
  panel itself stays open.
- **A gap between the transcript and the sidebar rule** — the panel sits two
  columns off the transcript, so wrapped lines stop short of the divider instead
  of butting against it. Adjustable via `_RULE_GAP` in `app.py`.
- **The composer stops at the sidebar's rule** — when the panel is open the
  input bar and its rules are laid out to the transcript column instead of
  running full-width underneath the sidebar.
- **The panel's bottom hint line is gone** — the `ctrl+g fold · click ›` footer
  no longer eats a row; the chevrons and the `ctrl+g` / `alt+t` keys already say
  what is foldable.
- **Silent `except Exception: pass` now logs** — swallowed failures in the CLI,
  tools and TUI report at debug level (`exc_info=True`) instead of vanishing.
  `ruff`'s `S110`/`S112` now reject silent handlers, and `BLE001` requires every
  remaining broad catch to carry an explicit `# noqa: BLE001` justification.
- **Section headers carry an inline progress meter** — the PLAN header is now one
  line (`▾ PLAN ━━━━━━━━──────── 2/4`): the name, a filled/dim meter through the
  middle and the count on the right, replacing the header plus a full-width rule
  row. The active step renders bold so the current work stands out from the dim
  done/pending rows.
- **An empty panel shows a live dashboard** — with no plan and no tasks the
  sidebar centres a `● LIVE` / `○ IDLE` dot, the tok/s sparkline and the
  `182 tok/s · 92% cache` figures instead of a bare rule column with a lone
  footer line at the bottom.

### Fixed

- **Browser launches no longer scribble on the TUI** — `webbrowser.open`
  spawned xdg-open/Chromium with the terminal's stdout/stderr inherited, so
  launcher diagnostics (Chromium's zygote `write: Broken pipe`) painted
  straight over the frame when a transcript link was clicked or a login
  opened the browser. Launches now go through `ctx.code.browser`, which
  detaches the child's stdio and session (honoring `$BROWSER` templates).
- **`/login` no longer dies on one provider's broken credential file** — the
  menu probes every provider's signed-in check before opening, and a loader
  raising (e.g. `UnicodeDecodeError` reading DeepAI's binary `DAS1` secrets
  file as UTF-8 in the 2.0.2 build: `can't decode byte 0x98 in position 4`)
  killed the command with `/login failed: …`. Each check now reads as
  signed-out on failure (logged at debug), so the picker always opens.
- **A single interrupt shows one `⊘ interrupted` notice** — the agent emits
  `InterruptedEvent` from more than one layer, so a ctrl+c could stack two or
  three identical notices. The panel now collapses them to one per run.
- **The credit-meter tests no longer depend on a hardcoded date** — the fixture's
  `refill_at` is a day ahead of "now" instead of a frozen literal, so the meter
  does not read as due once the calendar passes the old date.
- **The cache bar no longer fakes 100%** — the hit rate is
  `cache_read / (input + cache_read + cache_write)` from the last request. A
  provider that reports cache reads but omits the uncached prompt count gave a
  denominator of just the cached tokens, pinning it to 100%. That ambiguous
  sample is now skipped instead of drawn.

### Removed

- **The `/tree` command** — the in-session conversation-tree navigator and its
  backing runtime helpers (`navigate_tree`, `Session.get_tree`, and the entry
  boundary resolver) are gone. Rewinding is still `/undo` and `/redo`.

## [2.0.3] - 2026-12-06

### Changed

- **`footer.hint_row` takes `extra`** — a sequence of segments appended after the
  context meter and before the workspace identity, so a contributor can add to the
  statusline without patching the function. Empty segments cost no separator.
- **Bash runs a fresh process again** — the kept-open pty shell, `ctx.code.terminals`,
  the `t1` task ids and the `terminal` action are gone: every call is its own
  process tree, killed with the call, with `wait_ms` promoting it to a job
  (agy's `WaitMsBeforeAsync`) and `background=true` for anything that must
  outlive one. Stdout and stderr are separate streams again, so a failure can be
  labelled; `cd` and exports do not survive between calls, which is what a
  command line is for.
- **Fewer bash fields** — `daemon` (the same thing as `background`), `sandbox_network`,
  `timeout_notify` (a watcher nobody asked for) and `terminal` are gone.
- **No sandbox** — `ctx.code.sandbox`, the bwrap wrapper, `sandbox=true` and the
  `VX_BASH_SANDBOX` default are removed. `jobs` lost its `sandbox`/`network`
  plumbing with it.
- **One board tool** — `post_message`, `read_board` and `swarm_wait` are now one
  `board{action:"post"|"read"|"wait"}` tool. They were three schemas for one
  object, and the board is one conversation: posting, reading and parking are
  the same thing with a different verb. `wait` still parks the turn and still
  says so in the transcript, and it refuses to run without `since` rather than
  returning history as if it were news. The swarm went from five tools to three
  (`delegate_subagent`, `swarm`, `board`).

### Added

- **A patchable TUI** — `ctx.code.tui.ext` names every drawing point a plugin may
  rewrite: 24 seams (`footer.hint_row`, `footer.context_meter`, `sidebar.rows`,
  `panels.rule`, `blocks.tool_row`, `blocks.spacing`, `splash.paint`,
  `swarm.spinner`, `styles.sheet`, `width.resolve`, …) plus
  `patch_attr("module:attr")` for anything without one — class methods and plain
  values included. Three ops (`wrap`/`replace`/`observe`) apply in registration
  order, each returns a disposer, every accepted op repaints, and a patch that
  cannot be built or that raises falls back to the unpatched callable instead of
  taking the frame down.
- **Frame contributions** — `ctx.tui.frame_rows`, `ctx.tui.status_segment` and
  `ctx.tui.tick` let a row add rows above the composer, a statusline segment and a
  ticker pass without importing vx. They are handed an `ext.Frame` fact sheet
  (provider, model, room, last human turn) and decide for themselves whether a
  frame concerns them, which is what keeps provider-specific pixels out of
  `app.py`.
- **`tui-ext`, `ads` and `credits` rows** — vx contributes its own rows to the
  harness's `tui` bundle at boot, so a profile that stacks `tui` has `ctx.tui`,
  `ctx.ads` and `ctx.credits` available to every row above them.
- **FreePi sponsor card** — while the turn is served by FreePi, the frame draws
  free-pi-cli's `pi-ads` card above the input bar: five rows, the `AD ░▒▓` label, a
  bold headline, the body, a right-aligned `▸ cta`, every row an OSC-8 link to the
  creative's `click_url`. Below 60 columns or 20 rows it folds to the CLI's
  one-line `AD ▚ …` form, and the ticket for the ad that actually **painted** rides
  the next FreePi request as `x-freepi-ad-token`, once. An empty slot draws nothing
  and says why in `Banner.note`.
- **FreePi credit meter** — the statusline carries `4k/4k cr` (or the dollar cap
  when credits are not reported) from `GET /me`, and says `refills 42m` inside the
  last hour; the day rolling over forces a fresh read instead of ageing
  yesterday's numbers.
- **`ctx.code.tui.freepi`** — one gate for both: the provider must be FreePi *and*
  the model must be one it serves, answered from FreePi's own catalog and falling
  back to the provider's word only for an id no catalog knows.
- **`docs/tui-plugins.md`** — the seams, the three ops, frame contributions, the
  sponsor card and the credit meter, with the run-and-snapshot recipe.
- **Sub-agents** — the `delegate_subagent` tool runs one isolated agent (own
  session and tools) for a self-contained side task and returns its final text,
  in the foreground or as a background task. Dispatch machinery stays in the
  ctx harness (`ctx.agent.subagent`).
- **Swarms** — `swarm` and `board` tools plus
  `ctx.code.swarm`: several real agents working in parallel, each its own conversation,
  coordinating through one append-only board (`board.jsonl`, `members.json`,
  `channels.json` in `~/…/swarms/<id>/`). Members park in `board{action:"wait"}`
  (free, no
  polling) and wake on `@name` / `@#channel` / `@all` posts; `status` reports
  waiting/working/stopped/killed, and `kill` is final. Workers get the coding
  tools minus the conversation-only ones, auto-approve their own tool prompts,
  and are capped at 8 live members.
- **Swarm channels** — `swarm{action:"channel"}` creates work areas
  (create/list/subscribe/unsubscribe/archive). Everyone is in `#main`; a worker
  follows `#main` plus its areas and only sees those, so unrelated work stops
  waking it. `board{action:"post", channel}`, `board{action:"read", channel:"*"}` and `@#area`
  calls complete the split.
- **Worker workspaces and forks** — `add{workspace:"share"|"branch"}` gives a
  worker its own `git worktree` (share) or clone (branch), deleted by `kill`;
  `add{fork:"<member>"|"coordinator"}` seeds it with an existing conversation's
  words. `add{role:"verifier"}` marks report-only members, and workers can add,
  kill and re-model their own helpers.
- **Swarm models** — `swarm{action:"models"}` lists what `add` accepts;
  `swarm{action:"model"}` switches a member's model, applied at its next turn so
  it keeps its conversation.
- **The swarm board** — `left` on an empty composer (or `alt+s`, or `/board`)
  opens a page that draws the room: a header counting working/waiting/idle/killed
  and naming the board head, a channel strip, a roster where every member is a
  card with its model, channel, workspace and what it is doing right now, and the
  board feed underneath, bottom-anchored and filtered by channel. `⏎` on a member
  turns the right column into that member's own panel — its activity and its
  posts — so "what is this one doing" never means scrolling. `ctx.code.tui.swarm` holds
  the page; it reads a `SwarmView` snapshot, so it draws and is tested without a
  model. An empty conversation says how to start a swarm instead of showing a
  fake one.
- **Worker permissions** — with the board open, a worker's tool call is put to you
  on the page (`◆ needs you` at the top of the roster, the exact command, and
  `approve once / allow for this swarm / deny`), and the worker waits for the
  answer instead of approving itself. Closing the board denies whatever it was
  showing and hands the workers back to their own judgement; `swarm.approval_hook`
  is the seam, and a hook that fails or answers nothing never strands a worker.
- **Built-in skills, shipped in the package** — `vx/builtin_skills/` is
  registered into the harness by `register_skills_package("ctx.code")` at import, the
  same mechanism `ctx.code` uses: ctx copies the tree into `~/.ctx/skills` for
  reading and merges it into the prompt catalog and the `/` commands, so a skill
  arrives with the install and a project or user skill of the same name shadows
  it. There is no `pip`-less side door and nothing to put in a repo.
- **`/swarm` skill** — `builtin_skills/meta/swarm/SKILL.md` documents the
  coordinator loop (size the swarm, brief each worker, hand out work with
  `@name`, verify, answer `needs you`), takes the task as `$ARGUMENTS`, and
  registers as the `/swarm` command with the blurb "run several agents at once".

## [0.1.0] - 2026-11-24

### Added

- **Initial release** — vx is a minimal branded coding agent built on the [ctx-sdk](https://pypi.org/project/ctx-sdk/) harness and [ctx-agent](https://pypi.org/project/ctx-agent/) product. It provides the `vx` console script with the same flags and behavior as `ctx`, but with its own branding and terminal UI.
- **`vx` CLI** — drop-in replacement for `ctx` with identical flags: `--model`, `--provider`, `--prompt`, `--api-key`, `--base-url`, `--continue`, `--resume`, `--extension`, `--agent`, `--profile`, etc.
- **Branding** — italic wordmark `𝒗x` and standalone program name, version, and welcome screen.
- **Dependencies** — depends on `ctx-sdk>=0.1.0` and `ctx-agent>=0.1.0` for the full agent harness and coding agent functionality.

### Changed

- **Monorepo split** — vx was extracted from the monolithic `vtx-coding-agent` package as a lightweight branded entry point. The heavy lifting is delegated to ctx-sdk and ctx-agent.
