# Tools

A tool is the only way the model acts on the world beyond talking. This page is the
complete reference: every tool Ctx registers, its exact parameter schema, and a worked
example. Read [how-ctx-works.md](how-ctx-works.md) for how a tool reaches the model in
the first place.

## The tool set

The shipped coding-agent composition exposes ten default tools. Profiles and extensions
can change the available set; the list below distinguishes default tools from optional
or on-demand helpers.

Inspect the rows in your selected profile with:

```bash
ctx --dump-config
```

| Tool | Default on | Mutating | Purpose |
|---|---|---|---|
| `read` | yes | no | Read a file or list a directory |
| `apply_patch` | yes | **yes** | Create, update, delete, or move files |
| `bash` | yes | **yes** | Run a shell command |
| `grep` | yes | no | Search file contents |
| `skill` | yes | **yes** | Load, create, and patch skills |
| `todo` | yes | no | Track a task list for multi-step work |
| `web` | yes | no | Web search via Exa (no API key) |
| `ask_user` | yes | no | Ask the user a question mid-turn |
| `delegate_subagent` | yes | no | Run a sub-agent, foreground or background |
| `codemode` | yes | **yes** | Run a Python script in a separate worker process |
| `web_search` | no | no | Alternate web-search tool name |
| `tool_search` | on demand | no | Find a tool by what it does |

`web_search` is registered but not on by default. `tool_search` is declared when the
session has tools the model has not yet been offered; see [Codemode](codemode.md) for
the related tool-discovery behavior. `find` is not a registered tool; use `bash` for
file discovery.

A tool marked **mutating** changes state and is therefore routed through the permission
gate before it runs. See [permissions.md](permissions.md).

## How a tool is described to the model

Each tool carries a JSON Schema derived from its `params` pydantic model
(`json_schema_to_pydantic`, `packages/ctx/src/ctx/agent/tools/schema.py`), plus the tool's
description string. The model sees the name, the description, and the schema - never
the docstring. That is why the parameter descriptions below matter: they are the only
contract the model has.

---

## `read`

Read a file or list a directory. Non-mutating, so it never prompts.

| Parameter | Type | Default | Description |
|---|---|---|---|
| `path` | `str` | required | Absolute path of file or directory |
| `offset` | `int \| None` | `None` | Start line (for large files) |
| `limit` | `int \| None` | `None` | Line count (for large files) |

Reads are capped at 2000 lines and 2000 characters per line
(`packages/code/src/ctx/code/tools/read.py:19-20`), and a directory listing at 1000 entries. Use
`offset` and `limit` to page through anything larger.

```json
{"path": "/etc/nginx/nginx.conf"}
```

```json
{"path": "packages/ctx/src/ctx/agent", "limit": 40}
```

Listing a directory returns its entries rather than file contents.

## `apply_patch`

Apply a list of file operations atomically. Mutating; if any operation fails, none of
the changes are written.

| Parameter | Type | Default | Description |
|---|---|---|---|
| `ops` | `list[PatchOp]` | required | Ordered `update`, `create`, `delete`, or `move` operations |

An `update` uses `path` plus either `old`/`new` or a list of `edits`; `create` uses
`path` and `content`; `delete` uses `path`; and `move` uses `path` and `new_path`.
Each text replacement is exact, and `replace_all` defaults to `False`.

```json
{
  "ops": [
    {"op": "update", "path": "README.md", "old": "Old title", "new": "New title"},
    {"op": "create", "path": "notes.md", "content": "# Notes\n"}
  ]
}
```

## `bash`

Run a shell command. Mutating, and the tool most worth reading the permissions page
about.

| Parameter | Type | Default | Description |
|---|---|---|---|
| `command` | `str` | required | Command line string to execute |
| `timeout` | `int` | `180` | Timeout in seconds |

The default timeout is 180 seconds (`packages/code/src/ctx/code/tools/bash.py:21`). Output
is tail-truncated to the last 2000 lines and 50 KB, with the full log written to a temp
file (`packages/code/src/ctx/code/tools/bash.py:22-23`, `:92`, `:376-378`).

```json
{"command": "git status --short"}
```

```json
{"command": "uv run ruff check src/ && uv run ruff format --check src/", "timeout": 120}
```

There is no shell state between calls. `cd` in one call does not persist to the next;
chain with `&&` inside a single command.

## `grep`

Search file contents by regular expression or literal text. Default-on and non-mutating.

| Parameter | Type | Default | Description |
|---|---|---|---|
| `pattern` | `str` | required | Regular expression or literal text to search for |
| `path` | `str \| None` | `None` | Directory to search within (defaults to cwd) |
| `glob` | `str \| None` | `None` | Restrict matches to paths matching this glob |

```json
{"pattern": "is_kernel_skill"}
```

```json
{"pattern": "def test_", "path": "tests", "glob": "test_skills*.py"}
```

For a semantic or ranked search rather than an exact one, use `tool_search` or the
repo's `vortexa` index described in [development.md](development.md).

## `web`

Search the web through Exa's MCP endpoint. No API key required.

| Parameter | Type | Default | Description |
|---|---|---|---|
| `query` | `str` | required | Search query string or question |
| `num_results` | `int` | `8` | Number of results (1-20) |
| `search_type` | `str` | `"auto"` | `auto` (hybrid), `neural` (concept), `keyword` (exact) |
| `livecrawl` | `str` | `"fallback"` | `fallback` (cached/live), `always` (fresh), `never` (cached) |

```json
{"query": "Cloudflare Durable Objects SQLite storage limits", "num_results": 5}
```

`web_search` is the same tool under a second name, registered but off by default
(`packages/code/src/ctx/code/tools/web.py:135`, mounted with `is_default=False` at
`packages/code/src/ctx/code/tools/web.py:13`). It exists so a provider that reserves
`web` can still reach the capability.

## `todo`

Track a task list for multi-step work. Default-on, and `mutating=False` in the
code (`packages/code/src/ctx/code/tools/todo.py:182`) because it only mutates its own
task state, never the filesystem - so it never prompts.

| Parameter | Type | Default | Description |
|---|---|---|---|
| `action` | enum | `"create"` | `set`, `create`, `update`, `list`, `get`, `delete`, `clear` |
| `subject` | `str \| None` | `None` | Task title (required for `create`) |
| `id` | `int \| None` | `None` | Target task ID (`update`/`get`/`delete`) |
| `status` | enum \| None | `None` | `pending`, `in_progress`, `completed`, `deleted` |
| `description` | `str \| None` | `None` | Long-form detail |
| `active_form` | `str \| None` | `None` | Present-continuous label shown while running |
| `owner` | `str \| None` | `None` | Agent/owner assigned |
| `blocked_by` | `list[int] \| None` | `None` | Dependency task IDs |
| `add_blocked_by` / `remove_blocked_by` | `list[int] \| None` | `None` | Merge into / remove from `blockedBy` |
| `metadata` | `dict \| None` | `None` | Key-value metadata; `null` deletes a key |
| `todos` | `list \| None` | `None` | Batch plan for `set`; replaces the list |
| `include_deleted` | `bool` | `False` | Include deleted tasks in `list` |

`action` may be omitted: it is inferred from which fields are present
(`packages/code/src/ctx/code/tools/todo.py:116-147`). Plan the whole list in one
`set` call rather than creating tasks one at a time - the tool's own guidelines
say so.

```json
{"action": "set", "todos": [{"subject": "Find the bug", "activeForm": "Finding the bug"}, {"subject": "Fix it", "activeForm": "Fixing it"}]}
```

## `ask_user`

Ask the user a question and block the turn until they answer. Non-mutating, and the
only tool that stops the agent to get input.

| Parameter | Type | Default | Description |
|---|---|---|---|
| `question` | `str \| None` | `None` | Single question (legacy shape; prefer `questions`) |
| `options` | `list[AskUserOptionParam] \| None` | `None` | 2-4 options; omit for free text |
| `multi_select` | `bool` | `False` | Allow multiple selections |
| `header` | `str \| None` | `None` | Short noun tag for the modal (max 16 chars) |
| `questions` | `list[AskUserQuestionParam] \| None` | `None` | 1-4 questions asked together in one tabbed dialog |

Use `questions` when you need several answers at once; use the single-question shape
only for a genuinely one-off. Options need 2-4 entries with a label and an
explanation (`packages/code/src/ctx/code/tools/ask_user.py:112`).

```json
{
  "header": "Deploy target",
  "question": "Which environment should this deploy to?",
  "options": [
    {"label": "staging", "description": "Deploy to the staging cluster and run smoke tests."},
    {"label": "production", "description": "Deploy to production immediately, no smoke tests."}
  ]
}
```

```json
{
  "questions": [
    {"header": "Scope", "question": "Which packages does this change touch?",
     "options": [{"label": "src only"}, {"label": "src + tests"}]},
    {"header": "Tests", "question": "Run the full suite?",
     "options": [{"label": "targeted only"}, {"label": "full suite"}]}
  ]
}
```

## `delegate_subagent`

Run a sub-agent in an isolated session. Non-mutating from the parent's perspective.

| Parameter | Type | Default | Description |
|---|---|---|---|
| `description` | `str` | required | Concise 3-5 word imperative label, 1-128 chars |
| `prompt` | `str` | required | Detailed task instructions; the sub-agent cannot see this chat |
| `subagent_type` | `str` | `""` | Agent from `.ctx/agent/<name>.py`; empty runs the default with the parent's tool surface |
| `model` | `str \| None` | `None` | Model override (defaults to the parent agent's model) |
| `background` | `bool` | `False` | Return a `task_id` immediately; completion arrives next turn |

The prompt is the only context the sub-agent gets, so put everything it needs in
there (`packages/code/src/ctx/code/tools/subagent.py:30`).

```json
{
  "description": "Find the auth bug",
  "prompt": "In /repo, locate why /login returns 500 on an empty password. Read src/auth/, report the file and line of the root cause. Do not change anything.",
  "subagent_type": "researcher"
}
```

With `background: true` the call returns a task id instead of blocking. Do not poll;
the result arrives on a later turn.

```json
{"description": "Audit dependencies", "prompt": "List every dependency in pyproject.toml with a newer release.", "background": true}
```

## `codemode`

Run a Python script in a separate worker process with the current user's filesystem,
network, and subprocess access. It is not a security sandbox. Default-on. Use it
whenever a task needs two or more tool calls: one script costs one turn, while a
chain of direct calls costs one turn each.

| Parameter | Type | Default | Description |
|---|---|---|---|
| `code` | `str` | required | Python written as a function body. Call tools with `await tools.<name>(...)`; top-level `return` and `await` work |

Tools are reached as `tools.<identifier>(**kwargs)` inside the script, so a gated tool
needs an admission the first time. `tools.search(query=..., limit=...)` lists what is
available (`packages/code/src/ctx/code/tools/codemode.py`).

```json
{"code": "import os\npath = os.path.abspath('pyproject.toml')\ntext = await tools.read(path=path)\nreturn {'path': path, 'lines': len(text.splitlines())}"}
```

The sandbox is a subprocess, not a persistent interpreter. There is no state between
two `codemode` calls, except the explicit `store`/`load` pair. See
[codemode.md](codemode.md).

In the TUI the call renders as the run itself: the script appears before execution,
the nested calls show `✓`/`✗` with arguments and durations, and the output and
returned value follow. The collapsed view previews the script head, the last calls,
and the output head; `ctrl+o` expands each list. Details in
[codemode.md](codemode.md#how-a-run-is-displayed).

## `tool_search`

Find a tool by describing what you need, rather than guessing its name. Ranks the
tools this session has not been offered with the same BM25 ranker as the sandbox's
`tools.search`, and *loads* a match so it is declared on your next call -- which is
why this exists at all: `tools.search` can call a tool from inside a script, and
only this one can change what you are offered.

| Parameter | Type | Default | Description |
|---|---|---|---|
| `query` | `str` | required | What the tool should do, in words. An empty query is refused, not answered with nothing |
| `limit` | `int` | `8` | Maximum matches to return (1-50) |

```json
{"query": "replace text inside an existing file", "limit": 3}
```

This is the right first move when a capability might exist but the name is not
obvious - it is cheaper than a wrong call.

A call returns the loaded count, one line per match naming the tool and the first
line of its description, and the rendered signature, so finding it and calling it
are one step:

```text
Loaded 1 tool. They are available from your next call:

read: Read a file or list a directory
def tools.read(path: str, offset: int = 0, limit: int = 2000) -> str:
    """Read a file or list a directory"""
    # path: Path to read
    # offset: Start line
```

The collapsed block in the TUI shows just the one-line-per-tool list; `ctrl+o`
expands it to the signatures. Both shapes follow pi-mono's `tool_search`, whose
call carries the same `{loaded: [...]}` detail.

## `skill`

Load, create, and patch skills. Mutating, because `create`, `edit`, `patch`, and
`delete` write files.

| Parameter | Type | Default | Description |
|---|---|---|---|
| `action` | enum | `"load"` | `load`, `list`, `view`, `create`, `patch`, `edit`, `delete` |
| `name` | `str \| None` | `None` | Skill name (lowercase/hyphens). Required except for `list` |
| `content` | `str \| None` | `None` | Full SKILL.md content; required for `create` and `edit` |
| `old_string` | `str \| None` | `None` | Unique exact text to replace; required for `patch` |
| `new_string` | `str \| None` | `None` | Replacement text; required for `patch` |
| `file_path` | `str \| None` | `None` | Supporting file to target (defaults to `SKILL.md`) |
| `scope` | `"project" \| "global"` | `"project"` | Target scope for `create` |

```json
{"action": "load", "name": "ctx-self-extend"}
```

```json
{"action": "list"}
```

```json
{"action": "create", "name": "my-skill", "content": "---\nname: my-skill\ndescription: Do X when the user asks for X\n---\n\n# My Skill\n\nSteps.\n", "scope": "project"}
```

```json
{"action": "patch", "name": "my-skill", "old_string": "Steps.", "new_string": "1. Do this."}
```

See [skills.md](skills.md) for the full authoring contract.

---

## Known gaps

- There is no filesystem watcher. A skill or extension written mid-session is picked
  up by `/reload` or a restart, never automatically.
- `bash` shares no state between calls, so multi-step shell work must be one command.
- `codemode` is a subprocess per call; there is no persistent interpreter to hold
  variables across calls.
- `find` is not a registered tool; use `bash` for file discovery. `web_search` is
  registered but off by default, and `tool_search` is conditional/on demand.
- A tool that a plugin registers by overriding a built-in's name replaces it
  (`ToolService.assemble`, `packages/ctx/src/ctx/plugins/services.py:118`), which also
  means a buggy plugin can silently take `bash` away.
