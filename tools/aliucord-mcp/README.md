# aliucord-mcp

A **DIY [Model Context Protocol](https://modelcontextprotocol.io) server** for this Aliucord checkout.
No SDK, no dependencies, no build step — one Python file that speaks JSON-RPC 2.0 over stdio and
answers questions about the repository it sits in.

It exists because Aliucord is hard to reason about from the outside: patches are smali diffs keyed by
obfuscated class names, features are installed through a reified hook API (`patcher.before<T>`), and
almost everything interesting is only discoverable by grepping. An agent with these tools can find the
real hook site instead of inventing one.

```
tools/aliucord-mcp/
├── server.py        # the whole server: transport, tools, resources, prompts
├── test_server.py   # protocol-level tests (drives the real process)
├── mcp.example.json # client config to copy
└── README.md
```

## Quick start

```bash
python3 tools/aliucord-mcp/server.py --check   # root, tools, resources, prompts
python3 tools/aliucord-mcp/test_server.py      # 27 tests, no dependencies
```

Then point a client at it. The server finds the repo by walking up from its own location; set
`ALIUCORD_ROOT` to override that.

```json
{
  "mcpServers": {
    "aliucord": {
      "command": "python3",
      "args": ["/absolute/path/to/Aliucord/tools/aliucord-mcp/server.py"]
    }
  }
}
```

- **Claude Desktop** — `claude_desktop_config.json`
- **Cursor** — `.cursor/mcp.json`
- **VS Code** — `.vscode/mcp.json`, using `"servers"` instead of `"mcpServers"` and `"type": "stdio"`
- **Anything else** — run `python3 tools/aliucord-mcp/server.py` and talk newline-delimited JSON-RPC on
  stdin/stdout.

Relative paths work if your client sets the working directory; absolute paths always work.

## Tools

| Tool | Answers |
| --- | --- |
| `repo_overview` | Module list + versions, top-level layout, where patches/API/core plugins live, docs to read first |
| `list_files` | Directory tree inside the checkout (build dirs and `.git` hidden) |
| `read_file` | Numbered lines from any text file, windowed with `start_line`/`end_line` |
| `search_code` | Substring or regex search, returns `path:line: text` |
| `list_patches` | Every `.patch` under `patches/src` with target class, hunks, added/removed counts |
| `read_patch` | One patch by dotted class name (`com.discord.api.message.Message`), path, or fragment |
| `find_hooks` | Runtime hook sites — `.patch(`, `.before<T>`, `.after<T>`, `.instead<T>`, `.preHook(`, `.hook(`, `addPatch(` — with the enclosing function |
| `api_reference` | Public declarations plus KDoc summaries from `com/aliucord` (folded multi-line signatures) |
| `list_core_plugins` | Built-in plugins: file, hidden/required flags, hook-site count, whether they expose settings |

Input examples:

```json
{"name": "find_hooks",      "arguments": {"symbol": "WidgetSettings", "max_results": 5}}
{"name": "read_patch",      "arguments": {"target": "com.discord.api.guild.GuildFeature", "max_lines": 60}}
{"name": "api_reference",   "arguments": {"symbol": "PatcherExtensions"}}
{"name": "search_code",     "arguments": {"query": "isRequired", "path": "Aliucord/src/main/java/com/aliucord/entities"}}
```

## Resources and prompts

Resources (read-only documents): `aliucord://docs/agents`, `aliucord://docs/readme`,
`aliucord://docs/patches`, `aliucord://docs/discord`, plus generated `aliucord://repo/overview` and
`aliucord://repo/patch-index`. The template `aliucord://file/{path}` exposes any file in the checkout.

Prompts bundle the right context for a job: `onboard`, `explain_core_plugin`, `trace_behavior`,
`prepare_smali_patch`.

## What is implemented

Hand-rolled protocol, verified against the official Python SDK (`mcp` 2.3.0) as well as the tests here:

- **Lifecycle** — `initialize` with version negotiation (`2025-06-18`, `2025-03-26`, `2024-11-05`;
  unknown versions fall back to the newest), `notifications/initialized`, `notifications/*`
  swallowed without a reply, `ping`.
- **Tools** — `tools/list`, `tools/call`, `isError` content for bad input instead of crashing the session.
- **Resources** — `resources/list`, `resources/read`, `resources/templates/list`.
- **Prompts** — `prompts/list`, `prompts/get`.
- **Transport** — one JSON object per line on stdout; batch arrays accepted; responses to unknown ids
  ignored; `-32700` / `-32600` / `-32601` / `-32602` / `-32603` errors; `-32002` for unknown resources.
- **Logging** — stderr only (`ALIUCORD_MCP_LOG=debug|info|warn|error`). A stray `print()` on stdout
  would corrupt the stream, so nothing writes there but `send()`.

## Safety model

The server only reads this repository:

- Paths are resolved (symlinks included) and must stay inside the checkout; `..` and absolute paths
  outside it are refused.
- `.git`, `build`, `.gradle`, `node_modules` and friends are unreadable and unsearchable.
- Files over 1 MB and anything with NUL bytes in the first 4 KB are skipped; output is capped at
  ~24 KB per call.
- Nothing executes Gradle, git, `patch`, or any subprocess.

## Add a tool

1. Write `def tool_thing(args: dict) -> str:` — raise `ToolError("…")` for user-facing problems.
2. Append a schema to `TOOLS` and register the function in `TOOL_IMPLS`.
3. Add a case to `test_every_tool_returns_text` (the test asserts every tool is covered).

The schema is what clients show the model; keep `description` about *when to use it*.

## A note on policy

`AGENTS.md` states that upstream does not accept AI-generated code. This server is a reader: it helps
a human or an agent locate the real hook, patch, or API. Read its output, then write the change
yourself — do not treat generated code as upstream-ready.
