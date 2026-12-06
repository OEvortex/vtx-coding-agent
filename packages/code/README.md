# ctx-agent

The coding agent built on the [ctx](https://github.com/OEvortex/ctx-coding-agent) harness (`ctx-sdk`) and the `ctx-term` toolkit: keyboard-driven TUI, headless CLI, sessions, providers, tools, and permissions.

Requires Python 3.12+.

## Install and run

```bash
uv tool install ctx-agent        # or: pipx install ctx-agent / pip install ctx-agent

ctx                              # terminal UI
ctx -p "fix the failing test"    # headless: one prompt, one answer, exit
```

Connect a model with `--provider`/`--model`, or export a provider key (`ANTHROPIC_API_KEY`, etc.) and start. Resume work with the session commands inside the TUI (`/session`, `/tree`, `/handoff`).

## Headless mode

`ctx -p <prompt>` (or `ctx -p` / `ctx -p -` to read the prompt from stdin) runs one turn without the alternate screen: the answer goes to stdout, diagnostics to stderr, so it pipes cleanly. `--verbose` prints each tool call to stderr.

Approvals cannot be answered headlessly — every tool approval is denied and agent questions get an empty response — so run with the permission mode you intend.

Exit codes:

| Code | Meaning |
|---|---|
| 0 | Finished (`StopReason.STOP`) |
| 1 | Error, interrupted, or any other stop reason |
| 2 | Empty prompt, provider error, or agent init failure |
| 3 | Output hit the length limit (`StopReason.LENGTH`) |

## Environment variables

| Variable | Effect |
|---|---|
| `VX_AGENT` | Active agent profile for headless runs (falls back to last selection / config default) |
| `VX_THEME` | Pin the TUI palette by name at startup |
| `VX_BOOT_TRACE` | Path to a file; each boot phase appends a timestamp for startup-latency measurement |
| `VX_DEBUG_FRAME` | Path to a file; every rendered frame is appended as JSON for debugging the TUI |
| `VX_AMBIGUOUS_WIDTH` | `wide`/`narrow`: how the terminal draws East-Asian-Ambiguous glyphs (`·`, `─`, `│`, `→`, `●`), which every rule and border ctx prints is made of. Normally measured at startup by asking the terminal for its cursor position around one glyph, then remembered per terminal in `vx-prefs.json` (refreshed monthly), falling back to a CJK `LC_ALL`/`LC_CTYPE`/`LANG` signal. Set it to skip all of that |
| `VX_UPDATE_USE_PIP` | Set to force `/update` down the `pip install --upgrade ctx-agent` path |

`VTX_PET_SHEET` / `VTX_PETS_DIR` configure the animated-pet graphics prototype (`pet.py`, `pet_demo.py`); they are a development demo, not shipped UI surface.

## Demos

`pet_demo.py` is a standalone program that drives the graphics backends against a real terminal:

| Command | What it shows |
|---|---|
| `uv run python pet_demo.py` | sprite-sheet animation across the cell and pixel graphics backends |

## Documentation

- [docs/commands.md](docs/commands.md) — every slash command, aliases, and the command router
- [docs/keybindings.md](docs/keybindings.md) — the composer's full key map
- [docs/tools.md](docs/tools.md) — the built-in tool surface
- [docs/swarm.md](docs/swarm.md) — parallel agents on a shared board
- [docs/permissions.md](docs/permissions.md) — ask/auto modes, grants, and gating
- [docs/skills.md](docs/skills.md) — bundled and on-disk skill discovery
- [docs/tui-plugins.md](docs/tui-plugins.md) — patching any footer, block or panel from a plugin row
- [CHANGELOG.md](CHANGELOG.md) — release notes
