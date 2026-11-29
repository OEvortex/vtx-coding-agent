# Development

This page covers the repository layout, the commands used to format, lint, type-check and test, and how to extend the harness by adding a tool or a plugin row.

Read [plugins.md](plugins.md) for the composition model in depth, [tools.md](tools.md) for the built-in tool surface, and [storage-layout.md](storage-layout.md) for where each piece writes on disk. For the user-facing command surface, read [cli.md](cli.md); for what `config.yml` can hold, read [configuration.md](configuration.md).

## Repository layout

The repository is a `uv` workspace with separate packages under `packages/` (`pyproject.toml`).

| Path | Owns |
|---|---|
| `packages/ctx/src/ctx/` | The `ctx-sdk` harness: agent loop, sessions, providers, plugins, protocol, telemetry, git |
| `packages/code/src/ctx/` | The `ctx-agent` product: CLI, headless runner, tools, codemode, MCP client, and app-specific TUI modules |
| `packages/term/src/ctx/term/` | Product-neutral Textual widgets, blocks, formatting, and input primitives |
| `packages/vx/` | The standalone `vx` distribution, with its own source and tests |
| `vtx-vscode/` | VS Code integration |

Each Python package carries a `README.md` describing its public surface and internals; consult it before changing a subsystem.

## Set up

Python 3.12 or newer and [`uv`](https://docs.astral.sh/uv/). From a clone:

```bash
uv sync
uv run ctx --version
```

`uv sync` installs the workspace and the root `dev` dependency group. The `ctx` console script is declared by `packages/code/pyproject.toml` and maps to `ctx.code.cli:main`.

`scripts/install.sh` is the end-user installer, not a development entry point; it installs `ctx-agent` from PyPI or a GitHub URL.

## The four commands

| Command | What it does |
|---|---|
| `uv run ruff format .` | Formats every file. Run it after editing or creating any file (`AGENTS.md:6`) |
| `uv run ruff check .` | Lints with the rule set in `pyproject.toml:118-129` |
| `uvx ty check .` | Type-checks the workspace source roots configured in `ty.toml` |
| `uv run python -m pytest <paths>` | Runs the named test files |

The settings that matter:

- Line length 99, target Python 3.12, and the lint/format rules are in the root `pyproject.toml`.
- `ty.toml` adds the three package source roots for type checking.

### Test policy

- Never run the full test suite unless you were explicitly asked to. It is slow and resource intensive (`AGENTS.md:12`).
- Run only the files that cover what changed; ask when you cannot tell which ones apply (`AGENTS.md`).
- Use `uv run python`, not `python`, for any script you generate (`AGENTS.md:7`).
- Checked-in tests currently live under `packages/ctx/tests/` and `packages/vx/tests/`; verify a relevant test exists before selecting a test command.

## How a composition boots

`boot()` is the single entry point for mounting a composition (`packages/ctx/src/ctx/plugins/bootstrap.py:23-53`):

```python
from ctx.plugins import boot, active_context, shutdown

host = boot()  # profile default, or $CTX_PROFILE
ctx = active_context()  # host.base
...
shutdown()
```

What it does, in order:

1. Picks the profile name from the argument, then `CTX_PROFILE`, then `default` (`packages/ctx/src/ctx/plugins/bootstrap.py:38`).
2. Composes the row list with `load_profile(name, patches)` (`packages/ctx/src/ctx/plugins/bootstrap.py:39`, `packages/ctx/src/ctx/plugins/profile.py:123-139`).
3. Runs extension discovery *before* mount so discovered rows mount in the same pass (`packages/ctx/src/ctx/plugins/bootstrap.py:43-50`).
4. Mounts and stores the host as the active one (`packages/ctx/src/ctx/plugins/bootstrap.py:51-52`).

### Bundles and profiles

A profile is an ordered list of bundles; a bundle is a list of rows.

| Bundle | Contents |
|---|---|
| `base` | 13 harness service rows plus 14 coding-product rows: 11 tools and 3 support rows (`packages/ctx/src/ctx/plugins/builtins/__init__.py`, `packages/code/src/ctx/code/builtin_rows.py`) |
| `tui` | `ui` and `commands` rows (`packages/ctx/src/ctx/plugins/builtins/__init__.py:65-68`) |
| `headless` | Adds nothing; a serverless run boots `base` alone (`packages/ctx/src/ctx/plugins/builtins/__init__.py:72`) |
| `minimal` | `tools`, `llm`, `tool-read`, `tool-bash`  --  the smallest composition with a registry, a provider seam and a shell (`packages/ctx/src/ctx/plugins/builtins/__init__.py:76-85`) |

| Profile | Bundles |
|---|---|
| `default` | `base`, `tui` |
| `headless` | `base` |
| `minimal` | `minimal` |

A profile with no shipped template starts from `("base", "tui")` (`packages/ctx/src/ctx/plugins/profile.py:74-82`). Templates live on disk per profile; `ctx plugin init NAME` creates one (`packages/code/src/ctx/code/plugin_cmd.py:217-221`).

### Rows and patch layers

A row is `id`, `name`, `disabled`, `config`, `meta` (`packages/ctx/src/ctx/plugins/loader.py:108-115`). Layers apply in order and the last write for an id wins (`packages/ctx/src/ctx/plugins/profile.py:5-15`). The patch operations (`packages/ctx/src/ctx/plugins/loader.py:241-251`):

| Op | Effect |
|---|---|
| `insert` | Append a row; if the id exists it is a whole replacement |
| `set` | Same as `insert`, spelled for readability at the top of a layer |
| `replace` | Requires the id to exist |
| `override` | Requires the id to exist; replaces only the named fields, merging `config` |
| `remove` | Drops the id; fails if it does not exist |

To see the composed row list for a profile:

```bash
ctx --dump-config
ctx plugin profiles
ctx plugin path default
```

`--dump-config` prints the profile layers and then the extension rows discovered at boot, which are not stored in the profile (`packages/code/src/ctx/code/cli.py:329-355`).

## Add a tool

A tool is a `BaseTool` subclass plus one row that mounts it. Two files.

### 1. The tool

`BaseTool` declares `name`, `params`, `description`, `mutating`, `tool_icon`, `prompt_guidelines`, `needs_approval`, `ui_block` (`packages/ctx/src/ctx/agent/tools/base.py:35-57`) and one abstract `execute` (`packages/ctx/src/ctx/agent/tools/base.py:59-62`).

```python
# mypkg/tools.py
from __future__ import annotations

import asyncio

from pydantic import BaseModel

from ctx.agent.tools.base import BaseTool
from ctx.protocol.types import ToolResult


class WordCountParams(BaseModel):
    text: str


class WordCountTool(BaseTool[WordCountParams]):
    name = "wordcount"
    params = WordCountParams
    mutating = False
    description = "Count the whitespace-separated words in a string."

    async def execute(
        self, params: WordCountParams, cancel_event: asyncio.Event | None = None
    ) -> ToolResult:
        return ToolResult(success=True, result=str(len(params.text.split())))
```

`ToolResult` takes `success`, `result`, and the optional UI fields (`packages/ctx/src/ctx/protocol/types.py:196-227`). `ui_summary` is the one line appended to the tool header and `ui_details` / `ui_details_full` are the collapsed and expanded body; a tool that ships its own `ui_block` hands it the run itself through `ui_data`, a JSON-safe dict the block lays out however it likes (`CodemodeToolBlock` is the reference).

### 2. The row

```python
# mypkg/plugins.py
from __future__ import annotations

from ctx.plugins.builtins.tools._register import mount_tool
from ctx.plugins.plugin import plugin

from mypkg.tools import WordCountTool


@plugin(name="tool-wordcount", inject=("tools",))
def apply(ctx, config):
    mount_tool(ctx, WordCountTool(), is_default=False, parent_only=False)


PLUGIN = apply
```

`mount_tool` registers the tool and unwinds the registration with the row, so disabling and re-enabling leaves exactly one `wordcount` instead of two (`packages/ctx/src/ctx/plugins/builtins/tools/_register.py:13-18`). `inject=("tools",)` is what delays the row until `ctx.tools` exists: a row whose injected keys are missing waits, and if nothing can progress the host fails with the blockers named (`packages/ctx/src/ctx/plugins/host.py:80-96`).

### 3. Mount it in your profile

Append an `insert` to `~/.ctx/profiles/default/cordis.yml`:

```yaml
- insert:
    - id: tool-wordcount
      name: mypkg.plugins:PLUGIN
```

That is the same instruction `ctx plugin install` prints after a successful install (`packages/code/src/ctx/code/plugin_cmd.py:141-146`). Then toggle and verify:

```bash
ctx --dump-config | grep wordcount
ctx plugin disable tool-wordcount     # writes disabled: true into cordis.yml
ctx plugin enable tool-wordcount
```

`enable` and `disable` rewrite only the `disabled` flag of the matching row (`packages/code/src/ctx/code/plugin_cmd.py:78-100`).

Tool rows register tools as reversible effects, so unmounting a row unregisters its tool.
See [plugins.md](plugins.md) for the row lifecycle.

### 4. Test it

```python
# tests/test_wordcount.py
import asyncio

from mypkg.tools import WordCountTool, WordCountParams


def test_wordcount():
    result = asyncio.run(WordCountTool().execute(WordCountParams(text="one two  three")))
    assert result.success
    assert result.result == "3"
```

Run only that file:

```bash
uv run python -m pytest tests/test_wordcount.py
```

## Add a service row

A service row provides one `ctx.<key>`. The fourteen standard keys are `STANDARD_KEYS` in `packages/ctx/src/ctx/plugins/context.py:24-41`; most have a typed property on `Context` (`:203-254`), and any other key works too. The rows in `packages/ctx/src/ctx/plugins/builtins/services` are the reference implementations  --  each claims exactly one key.

```python
# mypkg/services.py
from __future__ import annotations

from pydantic import BaseModel

from ctx.plugins.plugin import plugin


class SlugConfig(BaseModel):
    prefix: str = "run"


class SlugService:
    def __init__(self, prefix: str) -> None:
        self.prefix = prefix
        self.calls = 0

    def slug(self, name: str) -> str:
        self.calls += 1
        return f"{self.prefix}-{name}"


@plugin(name="slug", config=SlugConfig)
def apply(ctx, config: SlugConfig):
    ctx.provide("slug", SlugService(config.prefix))


PLUGIN = apply
```

`config` arrives as the validated instance of whatever model the plugin declares, because the host validates the row's config before calling `apply` (`packages/ctx/src/ctx/plugins/host.py:99-103`, `packages/ctx/src/ctx/plugins/loader.py:295-300`). Override just the fields you care about:

```yaml
- override:
    - id: slug
      config:
        prefix: "job"
```

Mounting the two rows above and printing `host.base["slug"].slug("nightly")` gives `job-nightly`, because `override` merges `config` instead of replacing it (`packages/ctx/src/ctx/plugins/loader.py:275-279`).

## Hot reload

`/reload` re-applies config, extensions, agents, tools, skills and MCP in place (`packages/code/src/ctx/term/commands/reload.py:54-195`). The order is the safety property (`packages/code/src/ctx/term/commands/reload.py:10-14`):

1. Refuse while a turn is running, rather than swapping the tool set under a live loop (`packages/code/src/ctx/term/commands/reload.py:62-68`).
2. Emit `session_shutdown` so extensions can release what they cached (`packages/code/src/ctx/term/commands/reload.py:79-85`).
3. Drop imported extension modules  --  everything prefixed `ctx_ext_`, which is what makes a new submodule visible (`packages/code/src/ctx/term/commands/reload.py:93`, `:288-295`).
4. Reload config first, because extension and agent discovery read it (`packages/code/src/ctx/term/commands/reload.py:97-98`).
5. Reload extensions with `fresh=True`, which also drops each package's `__pycache__` (`packages/code/src/ctx/term/commands/reload.py:105-107`).
6. Reload agents and re-register them on the new bus (`packages/code/src/ctx/term/commands/reload.py:116-122`).
7. Rebuild the tool set and rebind the runtime, so a tool edit in `config.yml` switches the live surface over (`packages/code/src/ctx/term/commands/reload.py:143-159`).
8. Call `refresh()` on any tool that has it; `codemode` snapshots the tool set to build its sandbox and needs to be told (`packages/code/src/ctx/term/commands/reload.py:164-167`).
9. Reconnect MCP in a worker, because a connection can take seconds and `mcp.json` is not part of `config.yml` (`packages/code/src/ctx/term/commands/reload.py:173-179`).
10. Push the settings that live outside the config object  --  theme, permission mode, thinking lines, tool badge, notifications, ponytail, git context (`packages/code/src/ctx/term/commands/reload.py:182`, `:253-286`).
11. Emit `session_start` so extensions re-initialize against the new module objects (`packages/code/src/ctx/term/commands/reload.py:187-193`).

The command then prints a before/after diff: added and removed tools, skill and agent counts, and which settings were applied (`packages/code/src/ctx/term/commands/reload.py:297-324`).

## Known gaps

- A plugin row's code is resolved with `importlib.import_module` and never invalidated (`packages/ctx/src/ctx/plugins/loader.py:82-88`), so editing an installed plugin package needs a restart. Only extensions get the `sys.modules` treatment, and only for the `ctx_ext_` prefix (`packages/code/src/ctx/term/commands/reload.py:288-295`).
- `/reload` is refused outright while a turn is running; there is no queueing, so a long turn delays your reload (`packages/code/src/ctx/term/commands/reload.py:62-68`).
- The reload report only names tools, skills, agents, slash commands and seven settings. Everything else that config.yml controls is re-read silently, with no confirmation that it took effect (`packages/code/src/ctx/term/commands/reload.py:297-324`).
- There is no task runner, Makefile or CI entry point in the repo. The four commands above are the whole interface, and `scripts/` holds an end-user installer plus ad-hoc scripts that pytest does not collect (`pyproject.toml:151-155`).
- `ty.toml` excludes `tests/`, so type errors in test code are never reported by the documented check (`ty.toml:1-5`).
