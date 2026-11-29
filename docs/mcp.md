# MCP

MCP connects Ctx to external tool servers over the Model Context Protocol. This page covers the config format, the three transports, authentication including OAuth, how a project's servers are started, how tools are exposed to the model, resource access, and the `/mcp` commands that manage it all.

The agent loop never imports `ctx.mcp`; the product layer wires a manager and registers each server's tools into the tool registry as ordinary `BaseTool` instances (`packages/code/src/ctx/mcp/manager.py:500`), so a remote call flows through the same permission gate, argument validation, and TUI rendering as a local one (`packages/code/src/ctx/mcp/tool.py:1-11`).

Read [codemode.md](codemode.md) for what `exposure: codemode` means in practice, [configuration.md](configuration.md) for the file settings this page shares, and [headless.md](headless.md) for how servers connect in a scripted run.

## Configuration

Ctx reads two files, both shaped the same:

| Scope | Path | Read when |
|---|---|---|
| Global | `~/.ctx/mcp.json` | Always |
| Project | `<cwd>/.ctx/mcp.json` | Always, on the same start |

Both hold a single top-level `mcpServers` key. A project entry **replaces** a global entry with the same name; the project file is read second, so the replacement is the precedence rule (`packages/code/src/ctx/mcp/config.py:289-291`).

```json
{
  "mcpServers": {
    "fs": {
      "command": "npx",
      "args": ["-y", "@modelcontextprotocol/server-filesystem", "."],
      "timeout": 60
    },
    "linear": {
      "url": "https://mcp.linear.app/mcp",
      "headers": {"Authorization": "Bearer $LINEAR_TOKEN"},
      "oauth": {"scope": "read write"},
      "exposure": "codemode",
      "tool_exposure": {
        "create_issue": "codemode",
        "delete_*": "hidden"
      }
    },
    "disabled-one": {
      "command": "some-server",
      "enabled": false
    }
  }
}
```

Server names must match `[A-Za-z0-9_-]+` (`packages/code/src/ctx/mcp/config.py:183`).

### Server fields

| Field | Type | Default | Notes |
|---|---|---|---|
| `command` | string | - | stdio launch. Mutually exclusive with `url` |
| `args` | string[] | `[]` | |
| `url` | string | - | HTTP launch. Mutually exclusive with `command` |
| `env` | object of strings | `{}` | `$VAR` and `${VAR}` expanded (`packages/code/src/ctx/mcp/config.py:63`) |
| `cwd` | string | - | stdio only |
| `headers` | object of strings | `{}` | HTTP only, same `$VAR` expansion |
| `oauth` | object | `null` | HTTP only. See [Auth](#auth) |
| `enabled` | boolean | `true` | A disabled server is still listed so it can be re-enabled (`packages/code/src/ctx/mcp/config.py:302`) |
| `timeout` | integer | `60` | Seconds |
| `exposure` | string | `null` | Server default. See [Tool exposure](#tool-exposure) |
| `tool_exposure` | object | `{}` | Per-tool overrides keyed by name or pattern |

Setting both `command` and `url`, or neither, fails with `set exactly one of "command" or "url"` (`packages/code/src/ctx/mcp/config.py:189`). A stdio server that also declares `url`, `headers`, or `oauth` fails (`packages/code/src/ctx/mcp/config.py:221`). An unset `$VAR` expands to empty rather than raising, so a missing optional token starts the server and lets it answer 401 (`packages/code/src/ctx/mcp/config.py:120-127`).

Env and header expansion resolve later, not at parse time: call `config.resolved_env()` and `config.resolved_headers()` (`packages/code/src/ctx/mcp/config.py:117-126`).

`expose` fields, not config: a value that is not one of the four exposures is reported as an error rather than silently coerced (`packages/code/src/ctx/mcp/exposure.py:105-143`).

## The three transports

Pick a transport by how the server is described in config, not by an explicit choice. `McpServerConnection` decides from `config.is_stdio` (`packages/code/src/ctx/mcp/manager.py:78`).

### stdio

Launches the server as a child process and speaks line-delimited JSON on its stdin/stdout (`packages/code/src/ctx/mcp/transports/stdio.py:119`).

| `StdioTransportOptions` field | Default | Meaning |
|---|---|---|
| `command` | - | Executable |
| `args` | `[]` | Arguments |
| `cwd` | `None` | |
| `env` | `None` | The child's environment |
| `inherit_env` | `True` | `False` gives the child only `env`, not ctx's environment |
| `stderr` | `"pipe"` | `"inherit"` sends the server's stderr to ctx's own |
| `on_stderr` | `None` | Callback for captured stderr |
| `max_message_bytes` | `DEFAULT_MAX_MESSAGE_BYTES` | |
| `max_stderr_bytes` | `DEFAULT_MAX_STDERR_BYTES` | |
| `close_timeout_ms` | `DEFAULT_CLOSE_TIMEOUT_MS` | Between SIGTERM and SIGKILL on shutdown |

(`packages/code/src/ctx/mcp/transports/stdio.py:103-118`)

### streamable HTTP

POSTs JSON-RPC to a URL, with an optional GET stream for server-initiated messages (`packages/code/src/ctx/mcp/transports/streamable_http.py:146`).

| `StreamableHttpTransportOptions` field | Default | Meaning |
|---|---|---|
| `url` | - | The MCP endpoint |
| `headers` | `{}` | Sent on every request |
| `client` | `None` | Injected `aiohttp.ClientSession`; one is created if absent |
| `open_get_stream` | `True` | Keep a GET stream open for server-initiated messages |
| `max_message_bytes` | `DEFAULT_MAX_MESSAGE_BYTES` | |
| `auth_provider` | `None` | See [Auth](#auth) |
| `reconnect` | `None` | `ReconnectOptions`: `initial_delay_ms`, `max_delay_ms`, `max_retries` |

HTTP failures are typed so the caller can react: `McpAuthRequiredError(www_authenticate, body)` for 401, `McpSessionExpiredError` for an expired session, and the generic `McpHttpError(status, message, body)` (`packages/code/src/ctx/mcp/transports/streamable_http.py:53-78`).

### in-memory

A loopback pair for tests and for servers hosted inside your own process: `create_in_memory_transport_pair()` returns two connected `InMemoryTransport` instances (`packages/code/src/ctx/mcp/transports/in_memory.py:18,65`).

## Auth

For a plain bearer token, use config:

```json
"headers": {"Authorization": "Bearer $MY_TOKEN"}
```

That covers static credentials and needs no code. The `AuthProvider` protocol exists for anything that must refresh, and the HTTP transport accepts one (`packages/code/src/ctx/mcp/auth.py:29-34`):

```python
@runtime_checkable
class AuthProvider(Protocol):
    async def token(self) -> str | None: ...
    async def on_unauthorized(self, context: UnauthorizedContext) -> None: ...
```

`UnauthorizedContext` carries `response`, `server_url`, `token`, and `fetch` (`packages/code/src/ctx/mcp/auth.py:14`). If `context.token` is already **different** from the token that just failed, a concurrent refresh won and there is nothing to do  --  the transport re-runs the request rather than re-authenticating (`packages/code/src/ctx/mcp/auth.py:13-26`).

The transport re-authenticates on a 401, and on a 403 whose `WWW-Authenticate` advertises a scope, as a step-up.

### OAuth

`ctx.mcp.oauth` is a self-contained OAuth 2.1 client for remote servers, kept in its own package so a session that never authenticates never imports it (`packages/code/src/ctx/mcp/oauth/__init__.py:3-4`). It implements the protected-resource and authorization-server metadata discovery from the MCP spec, adaptive discovery from the server URL when discovery itself is unavailable, PKCE, dynamic client registration, and token refresh.

In config, `oauth` carries the client settings for a server that does not support dynamic client registration. Without `client_id`, the flow registers a client with the authorization server first (`packages/code/src/ctx/mcp/config.py:76-85`):

```json
"oauth": {
  "client_id": "abc123",
  "client_secret": "$CLIENT_SECRET",
  "scope": "read write",
  "callback_port": 8974
}
```

Credentials land in `~/.ctx/mcp-auth.json` through `FileOAuthStateStore` (`CREDENTIALS_FILENAME = "mcp-auth.json"`, `packages/code/src/ctx/mcp/oauth/provider.py:45,98`). Swap in `MemoryOAuthStateStore` for tests (`packages/code/src/ctx/mcp/oauth/provider.py:75,90`).

Let a remote server drive the browser by wiring the flow to a transport:

```python
from ctx.mcp.oauth import McpOAuthProvider, adapt_oauth_provider

transport = StreamableHttpTransport(
    StreamableHttpTransportOptions(
        url="https://mcp.example.com/mcp",
        auth_provider=adapt_oauth_provider(
            McpOAuthProvider(server_url="https://mcp.example.com/mcp"), open_url=open_in_browser
        ),
    )
)
```

Or drive the whole thing yourself with `OAuthCallbackServer.listen()`, `authorize_mcp(provider, OAuthFlowOptions(...))`, `generate_pkce`, `exchange_authorization_code`, `refresh_authorization`, `register_client`, and `start_authorization` (`packages/code/src/ctx/mcp/oauth/__init__.py:9-23`). Treat an authorization error as terminal only when it is one of `OAuthInsecureEndpointError` (a plaintext endpoint), `OAuthIssuerMismatchError` (the metadata issuer does not match the server), or `OAuthRegistrationError` (`packages/code/src/ctx/mcp/oauth/__init__.py:52-59`).

## What runs when

Both files are read on every start and their servers connect, so a project that
checks in a `.ctx/mcp.json` is configured the moment you open it -- there is no
grant to give and nothing to confirm.

That is a deliberate trade, and it is worth being explicit about: a project
`mcp.json` names commands, so opening a repository runs whatever it declares.
The controls that remain are the ones that were always about *what* runs rather
than *whether* to look:

- `"enabled": false` on a server keeps it from starting (`/mcp disable <name>` writes exactly that).
- `exposure` and `tool_exposure` decide what its tools can reach -- `codemode`, `codemode-deferred`, `deferred`, or `hidden` (see [Tool exposure](#tool-exposure)).
- `/mcp` lists every configured server with its state, and a project entry is marked `[project]` so you can see which file it came from.

## Tool exposure

Every tool a server offers is script-reachable unless its exposure is `hidden`. Exposure controls whether it is also **listed in the codemode catalog**, because listing a two-hundred-tool server in the catalog costs two hundred signatures on every turn (`packages/code/src/ctx/mcp/exposure.py:50-86`).

There is no `direct` exposure: `DECLARED_TO_MODEL` is empty, so no MCP tool is ever declared to the model as an ordinary tool call - every non-hidden MCP tool is reached by writing a script, and `tool_search` is the route that promotes one to a declared call on demand.

| Exposure | In codemode catalog | Findable by in-sandbox `tools.search` | Findable by `tool_search` |
|---|---|---|---|
| `codemode` (default) | yes | yes | yes |
| `codemode-deferred` | no | yes | yes |
| `deferred` | no | yes | yes |
| `hidden` | no | no | no |

(`packages/code/src/ctx/mcp/exposure.py:50-86`)

Only `codemode` is listed in the catalog: advertising a deferred tool there would describe something the model cannot see anyway. A deferred tool is unlisted but still findable, or "deferred" would mean "unfindable" and the only route left would be guessing the name (`packages/code/src/ctx/mcp/exposure.py:68-86`).

The two discovery routes differ in what they can *do*. `tools.search` runs inside a script, so a tool it finds is callable in that script and nowhere else. `tool_search` runs as an ordinary tool call and **loads** its matches, so they are offered to the model on the next call -- which is the only way a `deferred` tool ever becomes a direct call (`packages/code/src/ctx/code/tools/tool_search.py:180-200`). It is declared only when there is something to find: a session whose servers are all `hidden` never sees it (`packages/ctx/src/ctx/agent/runtime.py:813`).

An individual tool's exposure resolves exact-name-beats-pattern, then first-pattern-in-declaration-order among the patterns, then the server's own `exposure`, then `codemode` (`packages/code/src/ctx/mcp/exposure.py:158-172`). The ordering rule is stated rather than left to dict order: `{"delete_*": "hidden", "*": "codemode"}` reads as "everything codemode except deletes", which is the opposite of what flipped iteration order would mean (`packages/code/src/ctx/mcp/exposure.py:161-165`).

### Tool naming

A tool is named `mcp__<server>__<tool>`, sanitized to `[A-Za-z0-9_-]` and capped at 64 characters for provider limits. Sanitizing can collide (`a.b` and `a_b` both become `a_b`), so a name already taken or too long gets an 8-character hash suffix derived from the *original* server and tool, which keeps it unique rather than merely shorter (`packages/code/src/ctx/mcp/tool.py:52-75`).

Results are capped at `MCP_OUTPUT_MAX_BYTES = 20 * 1024` and truncated in the middle so both ends survive (`packages/code/src/ctx/mcp/tool.py:42`, `114-132`). A large opaque payload is written to a file and replaced with a resource link the model can read instead  --  strictly more useful than the first 20K of a dump (`packages/code/src/ctx/mcp/tool.py:96-113`, `164-174`).

Two annotations change behavior rather than display: `readOnlyHint` makes the tool non-mutating so it skips the approval prompt, and `destructiveHint` forces one even under a permissive mode (`packages/code/src/ctx/mcp/tool.py:8-11`).

## Resources

Three session-level tools let the model use a server's resources without declaring each URI (`packages/code/src/ctx/mcp/resources.py:35-37`):

| Tool | Argument | Returns |
|---|---|---|
| `list_mcp_resources` | `server` | The server's resources |
| `list_mcp_resource_templates` | `server` | Its URI templates |
| `read_mcp_resource` | `server`, `uri` | The contents |

MCP App resources  --  `ui://` URIs, or a mime type carrying `profile=mcp-app`  --  are filtered out of resource listings because they are UI payloads, not model-readable content (`packages/code/src/ctx/mcp/resources.py:44-55`). A resource tool spanning several servers resolves to its **widest** member's exposure, so a group never resolves to its narrowest (`packages/code/src/ctx/mcp/exposure.py:90-105`).

## The `/mcp` commands

There is no `ctx mcp` CLI subcommand. MCP is managed from the TUI.

| Command | Aliases | Effect |
|---|---|---|
| `/mcp` | `list`, `ls` | Report every server, its state, and its tool count |
| `/mcp reload` | | Re-read `mcp.json` and reconnect |
| `/mcp reconnect <name>` | | Reconnect one server |
| `/mcp signin <name>` | `sign-in`, `login`, `auth` | Authorize a remote server; opens a browser |
| `/mcp signout <name>` | `sign-out`, `logout` | Discard the server's stored credentials |
| `/mcp enable <name>` | | Enable and save to its `mcp.json` |
| `/mcp disable <name>` | | Disable and save |

(`packages/code/src/ctx/term/commands/mcp.py:7-16`, `packages/code/src/ctx/term/commands/mcp.py:42-78`)

`/mcp signin` on a stdio server is refused with `runs as a local process, so there is nothing to sign in to` (`packages/code/src/ctx/term/commands/mcp.py:166-170`). The authorize URL is echoed either way: a browser is a convenience, the terminal is the channel that is certain to be readable (`packages/code/src/ctx/term/commands/mcp.py:175-186`). A sign-in that reached a redirect but never finished leaves `authorization_url` on the status so `/mcp` can show the link again (`packages/code/src/ctx/term/commands/mcp.py:175-189`).

Every server is reported, including a project one and the file it came from, so a checked-in `mcp.json` never looks like it had no effect.

## Statuses

`McpServerStatus` is what `/mcp` prints, and it never raises because it is a report (`packages/code/src/ctx/mcp/manager.py:50-71`):

| Field | Meaning |
|---|---|
| `name` | Server name |
| `state` | `disabled`, `connected`, `connecting`, `needs-auth`, `error` |
| `error` | Failure detail |
| `tool_count` | Tools the server contributed |
| `instructions` | Server-provided usage instructions |
| `source` | Which `mcp.json` the entry came from |
| `scope` | `global` or `project` |
| `authorization_url` | The URL a pending sign-in needs |

`startup_wait_seconds` bounds `connect_all`. A server still connecting at the deadline reports `connecting`, keeps running in the background, and contributes its tools when it lands  --  one slow server must not hold up a session (`packages/code/src/ctx/mcp/manager.py:452-457`, `500-514`).

## Worked example

Stand up a local filesystem server and a remote OAuth one, then connect from Python.

First `<repo>/.ctx/mcp.json`:

```json
{
  "mcpServers": {
    "fs": {
      "command": "npx",
      "args": ["-y", "@modelcontextprotocol/server-filesystem", "."],
      "timeout": 30,
      "tool_exposure": {"delete_file": "hidden"}
    },
    "linear": {
      "url": "https://mcp.linear.app/mcp",
      "exposure": "codemode-deferred",
      "tool_exposure": {"list_issues": "codemode-deferred"}
    }
  }
}
```

Then connect and list the resulting tools:

```python
import asyncio

from ctx.mcp.manager import McpManager


async def main():
    # global `~/.ctx/mcp.json` plus `<cwd>/.ctx/mcp.json`, both validated on read
    manager = McpManager(cwd=".")
    print("config dir:", manager.config_dir)
    for message in manager.errors:
        print("config error:", message)
    tools = await manager.connect_all()

    for status in manager.statuses():
        print(f"{status.name} [{status.scope}] {status.describe()}")

    for tool in tools:
        print("tool:", tool.name, "| mutating:", tool.mutating)

    await manager.close()


asyncio.run(main())
```

In a TUI session the same configuration is confirmed with `/mcp`: both servers are listed, `[project]` marking the ones from `<cwd>/.ctx/mcp.json`. In a CI run, codemode connects the servers before the agent starts and prints `mcp: N tool(s) from M server(s)` to stderr  --  see [headless.md](headless.md).

## Known gaps

- MCP management is TUI-only. There is no `ctx mcp` subcommand and no headless flag to sign in to a remote server; `/mcp signin` must be run from the interactive session first, after which `~/.ctx/mcp-auth.json` carries the tokens. Servers still connect in headless and ACP runs - they just have no sign-in path of their own.
- `validate_exposures` reports the first bad field rather than all of them, so fixing one misconfigured `tool_exposure` may surface another on the next reload (`packages/code/src/ctx/mcp/exposure.py:117-155`).
- `adapt_tool`-style OAuth wiring needs you to supply `open_url` or your own browser plumbing; nothing in `ctx.mcp` opens a browser on its own except the TUI command path (`packages/code/src/ctx/term/commands/mcp.py:175-186`).
