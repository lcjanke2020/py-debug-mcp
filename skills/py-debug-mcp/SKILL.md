---
name: py-debug-mcp
description: >
  Use the py-debug-mcp MCP debug server as a general-purpose Python
  debugger driven by an agent: launch any Python target (plain script,
  `-m module`, or pytest test) under debugpy, set breakpoints, step
  through code, inspect variables, and evaluate expressions over MCP.
  The server handles all subprocess and debugpy lifecycle management,
  so you never start debugpy manually. Use this skill for setup,
  persistent service installation (macOS launchd, Linux systemd and
  Windows Task Scheduler),
  launch mode selection, workflow guidance, SSE transport configuration,
  and troubleshooting. Playwright page-state inspection is available when
  the debuggee happens to be a Playwright test, but is not required.
---

# py-debug-mcp Skill

`py-debug-mcp` is a **general-purpose Python debugger** exposed over MCP.
It launches any Python target (plain scripts, `-m module` invocations, or
pytest tests) under `debugpy` and lets an agent control execution:
breakpoints, stepping, variable inspection and mutation, expression
evaluation, watch expressions, conditional breakpoints, logpoints,
exception breakpoints, goto, and optional Playwright page-state
inspection.

> **Install note:** Follow the [quick start](#quick-start) for normal use.
> A local repository checkout is only needed for running the checked-in
> demos or developing `py-debug-mcp` from source. For arbitrary Python
> targets, pass an explicit `cwd`. Call `check_environment` to verify the
> interpreter and debugger (see [Launch Modes](#launch-modes)).

Use this skill for the parts of `py-debug-mcp` that are **not** obvious
from raw MCP tool schemas:

- one-time setup, installation, and persistent service configuration
- choosing a launch mode (script / module / pytest shorthand)
- the normal debugging workflow and 0.1 tool contract
- SSE transport configuration across MCP clients
- troubleshooting and cleanup
- architecture context

> **Important:** This skill is **not** the authoritative API reference for
> `py-debug-mcp` tools. The authoritative tool surface lives in the live
> MCP runtime and in `src/py_debug_mcp/server/mcp_app.py` (38 registered
> tools for 0.1.5, 35 in 0.1.4). See `CHANGELOG.md` for recent tool contract details, and check
> live MCP tool metadata for exact parameter schemas.
>
> **Repository paths:** Paths in this skill that start with `src/` or
> `docs/`, and `CHANGELOG.md`, are relative to the root of the
> [py-debug-mcp repository](https://github.com/lcjanke2020/py-debug-mcp).
> They are not part of the skill directory.

---

## What This Skill Covers

Use this skill when you need to:

- install or verify `py-debug-mcp` locally
- wire the MCP server into Copilot CLI, Gemini CLI, Claude Code, or another MCP client
- understand the usual debug session flow
- run the SSE server manually or as a persistent service (launchd on macOS, systemd on Linux, Task Scheduler on Windows)
- troubleshoot session startup, breakpoint, or Playwright display issues
- run the checked-in demos

---

## Quick Start

### 1. Install `py-debug-mcp`

```bash
uv tool install --python 3.14 "py-debug-mcp>=0.1.5"
```

> The server supplies debugpy for local launches. Set `cwd` to the target
> directory. The target needs its own dependencies, including pytest for tests.

### 2. Start the MCP server

```bash
py-debug-mcp --port 9718
```

### 3. Add MCP server config

**Copilot CLI**: add to `~/.copilot/mcp-config.json`:

```json
{
  "mcpServers": {
    "py-debug-mcp": {
      "type": "sse",
      "url": "http://127.0.0.1:9718/sse"
    }
  }
}
```

**Gemini CLI**: add to `.gemini/settings.json`:

```json
{
  "mcpServers": {
    "py-debug-mcp": {
      "url": "http://127.0.0.1:9718/sse"
    }
  }
}
```

**Claude Code**: register the server from the command line:

```bash
claude mcp add --transport sse py-debug-mcp http://127.0.0.1:9718/sse
```

### 4. Sanity-check the server

```text
Tool: health_check
Parameters: {}
Response: {"ok": true, "status": "running"}
```

If that succeeds, the MCP wiring is working.

> **Important:** Current Copilot CLI builds reject a bare `"url"` config
> for remote MCP servers. If startup fails with an `invalid_union` error
> mentioning `command`, `args`, or `type`, add `"type": "sse"` to the
> `py-debug-mcp` entry.
>
> **Important:** After changing MCP config, restart your MCP client so it
> reloads the server list.

---

## Architecture Overview

```mermaid
flowchart LR
    Client["Agent / MCP Client"] -->|"MCP over SSE (127.0.0.1:9718)"| Server["py-debug-mcp (FastMCP)"]
    Server -->|"DAP over TCP (127.0.0.1:ephemeral)"| Debugpy["debugpy subprocess"]
```

- **MCP Server** (`py_debug_mcp.server.mcp_app`) exposes the 38 debugging tools.
- **SessionManager** (`py_debug_mcp.server.session_manager`) owns active debug sessions and their subprocesses.
- **DebugSession** wraps a single `debugpy` subprocess plus its DAP TCP connection.
- **Service layer** (`py_debug_mcp.server.service`) bridges MCP tool calls to the session manager.

### Why an MCP server instead of direct `debugpy` access?

1. **Lifecycle management.** The server launches `debugpy`, allocates an ephemeral localhost port, connects DAP, drains subprocess pipes (avoiding OS pipe-buffer deadlocks), and ends the subprocess when the session is terminated.
2. **Session persistence.** Sessions survive independently of any single client connection and can be resumed by `session_id` over SSE.
3. **Protocol translation.** The agent calls structured MCP tools instead of speaking raw framed DAP over TCP.

---

## Setup & Installation

### Prerequisites

- Python 3.14+
- [uv](https://docs.astral.sh/uv/) (recommended, or another standard Python environment manager)

### Install via `uv tool install` (recommended)

```bash
uv tool install --python 3.14 "py-debug-mcp>=0.1.5"
```

This installs `py-debug-mcp` as a globally available command in an
isolated environment managed by `uv`.

Verify the installation:

```bash
py-debug-mcp --help
```

> **Version management.** Stop the server before upgrading.
> `uv tool upgrade py-debug-mcp` respects the original version constraints.
> To replace an older pin, rerun the install command above. To pin a
> specific version, use `uv tool install "py-debug-mcp==<version>"`.
> To remove the tool, use `uv tool uninstall py-debug-mcp`.

### Alternative: Install from a local source checkout

If you have the repository checked out (for development or running the
checked-in demos):

```bash
cd /path/to/py-debug-mcp
uv sync --dev
```

When running from a source checkout, use `uv run py-debug-mcp` instead
of bare `py-debug-mcp` (or run `uv tool install .` to install the local
checkout as a global tool).

---

## Launch Modes

On Windows 11 x64, prefer a local project with a `.venv` or the default
isolated uv launch. Keep source paths consistent and
[check the Windows limitations](https://github.com/lcjanke2020/py-debug-mcp/blob/master/README.md#windows-11-limitations)
before restoring saved breakpoints.

The MCP `create_session` tool accepts JSON-serializable launch fields
that map to `LaunchConfig` in `src/py_debug_mcp/launch_config.py`. MCP
clients pass flat keyword arguments; Python callers of `SessionManager`
may construct `LaunchConfig` directly.

Three launch modes are supported:

| Mode | Use when | Required fields |
|------|----------|-----------------|
| **script** | Debugging an arbitrary Python script (`python path/to/foo.py ...`) | `script=`, `breakpoint_lines=` |
| **module** | Debugging a runnable module (`python -m pkg.tool ...`) | `module=`, `primary_file=`, `breakpoint_lines=` |
| **pytest** (shorthand / default) | Debugging a `test_*.py` collected by pytest | `test_file=`, `breakpoint_lines=` |

Common optional launch fields:

- `cwd`: working directory for the debuggee (defaults to the MCP server's cwd). Relative `script`, `primary_file`, `test_file`, and `env_file` paths, as well as relative `file` paths passed later to `add_breakpoints`, `remove_breakpoints`, and `goto_targets`, resolve against `cwd`.
- Omit `runner` and `python_executable` to use the existing project `.venv` as installed or let `uv run --isolated` prepare a temporary environment.
- `python_executable`: choose an interpreter directly, e.g. `"/path/to/.venv/bin/python"`. With a nonempty runner, this is the Python command inside the wrapper.
- `runner=[]`: bypass uv. Without an explicit interpreter, search each PATH directory for `python` then `python3`. A nonempty runner includes its own options and separators.
- On Linux and macOS a custom runner must use `exec` to replace itself with Python or forward SIGTERM and wait for Python to exit.
- `args`: extra arguments appended after the target (preferred over `pytest_args` when using `module="pytest"`).
- `env`: extra environment variables for the subprocess (merged on top of the server's environment).
- `env_file`: path to a dotenv-format (`KEY=VALUE` per line) file whose entries are loaded into the subprocess environment. **Precedence:** the file is loaded first, then `env=` overrides matching keys so callers can layer per-call overrides on top of a shared base. A missing path raises `FileNotFoundError`; blank entries (`KEY=` or bare `KEY`) are skipped so they do not shadow inherited variables with empty strings. Prefer `env_file` over `env=` for secret-bearing values so secrets do not land in MCP tool-call logs.
- `connect_timeout`: seconds to wait for `debugpy` to start listening (default `30`). Raise this when a runner needs time before Python starts (for example, a first `uv run` building a virtualenv).
- `pytest_args`: deprecated pytest-mode shorthand (e.g. `["-s", "--headed"]`); prefer `module="pytest"` with `args=`.

> Use `check_environment` with the same environment options to see which
> Python and debugpy will run. It runs the wrapper and may build dependencies.
> If `data.temporary` is true, the reported Python path expires after the check.
> Only a nonempty custom runner uses `-m debugpy` and requires debugpy in
> the target environment.

Validation and scoping rules worth knowing:

- `test_file` and `script` are mutually exclusive.
- `args` cannot be used in the default pytest shorthand without an explicit `module=` or `script=`.
- `pytest_args` is only valid in the pytest shorthand (not with explicit `module=` or `script=`).
- `primary_file` requires explicit `module=` or `script=`; it is rejected in the default pytest shorthand.
- Blank or whitespace-only string arguments (`test_file`, `primary_file`, `module`, `script`, `python_executable`, `cwd`, `env_file`) are rejected with an error naming the argument.
- **Only the launched program is debugged.** Child Python processes started via `subprocess` or `multiprocessing` run without the debugger (`--configure-subProcess False`), so breakpoints in child processes are not hit.

---

## Demos

For checked-in demo programs, breakpoint-label lookup, and example
`create_session` calls, see **[references/demos.md](references/demos.md)**.
Read that reference only when the user wants to run or present a
`py-debug-mcp` demo.

---

## Recommended Workflow

After a client disconnect, reconnect to the same running service. Use
`list_sessions()` to find the original session by path and PID. Call
`get_status` with its `session_id` before launching anything. If
`data.status` is `"stopped"`, use the returned thread and frame IDs
directly, even if a previous client read the stop. Retry on `"busy"`.
To recover the ID of a program that ended while you were away, call
`list_sessions(include_exited=True)` before checking its output.
A service restart ends the sessions and requires a fresh launch.

To reuse breakpoints, launch with an explicit project `cwd` containing
the sources. Call `save_breakpoint_config(session_id, name)` with a new
name. Further edits to lines, conditions, hit conditions, log messages,
function names, exception filters and built-in exception types update
that save. If an edit succeeds only in the debugger, the tool reports it. Save under a new name to keep your edits.

Use `list_breakpoint_configs(cwd)` to find saved names. Only restore a
trusted configuration because its expressions can run Python. Pass the
same `cwd`, `breakpoint_config=name` and `breakpoint_lines=[]` to
`create_session` with the desired launch options. Check `data.results`
across files for moved or unverified lines. Watches and process state
end with the session. Use `delete_breakpoint_config(cwd, name)` to
remove a save. Omit `breakpoint_config` to keep a new run session-only.
To stop saving edits in a live session, call
`deselect_breakpoint_config(session_id)`. This keeps the live breakpoints,
filters and saved copy intact. Deselect before setting breakpoints outside
the project or to continue locally after deleting the selected name.

Restore `raised` or a built-in type with `always` to catch exceptions
from the first line. The server skips tracing debugpy 1.8's pre-launch
package scan during restore. Imports and test discovery can still stop.
For a live edit, wait for a program breakpoint before enabling either
setting. Enabling it immediately after launch can catch startup exceptions.

To catch just one type, use `set_exception_breakpoints(session_id,
filters=[], exception_types={"KeyError": "always"})`. Other modes are
`unhandled` and `userUnhandled`. Each request replaces the selection.
Use `filters=[]` alone to clear it. Only built-ins can be saved. Deselect
before using a name such as `myapp.BadInput` and pause after the class
is defined and its module and parent packages have finished importing.
Use a module-level alias for a nested class. The server checks the whole
selection in the target before replacing it.
Use built-ins available in that Python version. debugpy can import modules
in the program.

If the project directory changed or its identity is uncertain, call
`get_breakpoint_config(cwd, name)`. Inspect `data.files`, `data.function_names`,
`data.exception_filters` and `data.exception_types` without running them. When
`data.confirmation_required` is true, show the user the project and
saved requests and ask for approval. Only after approval, retry the
launch with `breakpoint_confirmation=data.confirmation`. Never supply
a confirmation automatically or reuse one on another launch.

To stop when a function runs, pause before the call and use
`set_function_breakpoints(session_id, names=["parse"])`. This replaces
all function names. Use bare names across classes and modules, and
`names=[]` to clear them. Line breakpoints stay in place. Check
`list_function_breakpoints(session_id)` for current results or
`data.function_results` on restore. Restored names skip debugpy 1.8's
package scan but can still match calls during imports and test discovery.

A normal debugging session looks like this:

1. **Check connectivity** with `health_check`.
2. **Create a session** with `create_session` (pick the right launch mode from [Launch Modes](#launch-modes)). Check `data.results` to confirm each requested breakpoint has `verified: true` and note its `bound_line` (debugpy moves breakpoints on blank or comment lines to nearby executable code).
3. **Wait for a stop** with `wait_for_stopped`. `data.status` is always one of `"stopped"`, `"exited"`, or `"timeout"`:
   - On `"stopped"`, `frame_id` is the frame where execution paused and `primary_frame_id` is the frame in the session's primary file.
   - Match `hit_breakpoint_ids` to `breakpoint_id` in the results in effect when execution stopped. Zero is valid. A queued stop keeps its original IDs. Refresh IDs for future stops after each edit. After reconnecting, `list_breakpoints(session_id, include_results=True)` returns only the current results.
   - If IDs are missing or no longer match, compare the stop's `file` and `line` with the results' `file` and `bound_line`. When multiple requests bind to one line, debugpy can omit hit IDs. The location alone cannot tell you which request fired.
   - On an exception, check `exception_text` and `exception_description` for the type and message. Both are optional, limited to 2,000 characters each and also available from `get_status` while paused. The debugger can report `exception: no description` for an empty message.
   - For the traceback, call `get_exception_info(session_id, thread_id)` on that exception stop before continuing. Read `data.body.exceptionId`, `breakMode` and, when supplied, `description`, `details.stackTrace` and `details.innerException`. Text fields are limited to 32,000 characters each. The stop stays queued if you found it with `get_status`. Prefer the stop summary if it suffices. Formatting details can call the exception's `__str__` again and change program state.
   - For very large messages or chains, prefer `get_stack_trace`. A large reply can exceed debugpy's packet limit. If the stop description alone exceeds 5 MiB in ASCII-escaped JSON, the server refuses the details request. Use `get_stack_trace` also when formatting leaves the traceback empty.
   - To inspect a caught error, enable the `uncaught` filter before the failing call and invoke `debugpy.trigger_exception_handler()` inside the target's `except` block (debugpy 1.8.22+). Inspect the original frame with `get_scopes` and `get_variables`, then continue. The stack has already unwound.
   - Pass `frame_id` to `get_scopes`, `evaluate_expression`, and `evaluate_watches` to inspect the stopped frame.
   - If the debuggee is a Playwright test with a `page` object in scope, pass `primary_frame_id` to `get_page_state` (for non-Playwright targets it returns `available: false`).
   - On `"exited"`, check `get_status` for `stdout`, `stderr`, and `debugger_output`.
   - On `"timeout"`, check `get_status`. Each stop is reported once. If a zero-timeout check overlapped another debugger call, retry after that call finishes. If the program is running, wait again or interrupt it with `pause`.
4. **Inspect state** with `get_stack_trace`, `get_threads`, `get_scopes`, `get_variables`, `evaluate_expression`, and watch tools. Logpoint messages appear in `get_status` under `debugger_output` (last 2000 characters), not in program `stdout`.
   - For a deeper stack, page `get_stack_trace` with `start_frame` (default 0) and `frame_count` (default 20). Advance by the number of frames in `data.body.stackFrames` until reaching `data.body.totalFrames` or an empty page. Inspect older frames by `id` during the same pause.
   - Read `evaluate_expression`'s display string or error in `data.result` and the optional `data.type`. To inspect a result without repeating the expression, pass a positive `data.variables_reference` to `get_variables`. Follow each child's positive `variablesReference` the same way. Skip missing or zero references and refresh them at each stop.
   - To change a variable, use `set_variable` with its exact name and a fresh reference. Evaluation-only references and their children are read-only because assignment could repeat the expression. After a container changes, list its entries again with `get_variables` on the container itself. For a new or rebound variable, list it through Locals or Globals first. This also refreshes a path debugpy remembered from a watch. Check `data.body.value` on success. A failed expression may have side effects, so inspect the state before retrying.
   - For a line with several calls, list `get_step_in_targets(session_id, frame_id)` for the top frame. Pick a label from `data.body.targets` and pass its `id` as `target_id` to `step_in` on the same thread. Zero is valid. The list may include later lines. Refresh it at every pause.
5. **Drive execution** with `continue_execution`, `step_over`, `step_in`, `step_out`, `add_breakpoints`, `remove_breakpoints`, `pause`, or `goto`:
   - Resume, step, and `goto` require a paused program (they return an error if the program is running or has exited).
   - If `goto` refuses a jump because of unbound locals and `RuntimeWarning`, use `get_status` to inspect the current pause. Step through the code instead.
   - Call `wait_for_stopped` after every request that resumes execution or moves the instruction pointer. When a thread resumes, it loses its uncollected stop. You can still collect a pending stop on a thread that stays paused.
6. **Terminate the session** with `terminate_session`.

> **You never start `debugpy` manually.** The server owns subprocess
> launch, DAP connection, and teardown.

---

## Server Management

Start the server manually before connecting your agent:

```bash
# Default (127.0.0.1:9718)
py-debug-mcp

# Custom port (or set PY_DEBUG_MCP_PORT)
py-debug-mcp --port 9800
```

> **Security note:** `py-debug-mcp` has no authentication and executes
> arbitrary Python code under the OS user running the server. Keep it
> bound to loopback (`127.0.0.1`, the default). Do not bind `--host` to
> a non-loopback address such as `0.0.0.0` without strong authentication
> and network isolation.
>
> **Source checkouts:** If running from a local checkout via `uv sync`,
> prefix commands with `uv run` (for example `uv run py-debug-mcp --port 9718`).

Point your MCP client at `http://127.0.0.1:<port>/sse`:

```json
{
  "mcpServers": {
    "py-debug-mcp": {
      "type": "sse",
      "url": "http://127.0.0.1:9718/sse"
    }
  }
}
```

To stop a server that you started by hand, call `terminate_session`
for every active session first, then press `Ctrl+C`.

> **Stopping with open sessions on POSIX:** `Ctrl+C` (SIGINT) and `kill <PID>`
> (SIGTERM) also end the `debugpy` subprocesses of sessions that are
> still open. In 0.1.0, SIGTERM stopped the server and left those
> programs running. `kill -9` (SIGKILL) gives no version a chance to
> clean up; see
> [Full cleanup](references/troubleshooting.md#full-cleanup).

### macOS: Install as a Persistent Service (launchd)

Register `py-debug-mcp` as a macOS Launch Agent so it starts
automatically on login and survives reboots. See
**[references/launchd-service.md](references/launchd-service.md)** for
full setup instructions covering:

- Plist generation for the recommended `uv tool install` path plus a source-checkout variant
- Loading, verifying, stopping, and unloading the service
- Upgrading to a new version
- Quick reference command table
- launchd-specific troubleshooting

### Linux: Install as a Persistent Service (systemd)

Register `py-debug-mcp` as a systemd user service so it starts
automatically on login (or at boot with lingering) and survives reboots.
See **[references/systemd-service.md](references/systemd-service.md)**
for full setup instructions covering:

- Lingering setup (ensures the service survives reboots)
- Unit file generation for the recommended `uv tool install` path plus a source-checkout variant
- Enabling, starting, stopping, and removing the service
- Upgrading to a new version
- Quick reference command table
- systemd-specific troubleshooting

### Windows 11: Start at sign-in (Task Scheduler)

Use 0.1.3 or later on Windows 11 x64.

Follow [references/windows-service.md](references/windows-service.md) to
check for Windows Job Object cleanup, prepare a windowless launcher and
preview a task for the signed-in user. Register it only if the user wants
automatic startup. Keep it at normal privileges on `127.0.0.1`. Any local
client that can reach the server can run code as that user.

Verify the listener's process ID against the log before connecting. Pass
the project's absolute `cwd` to `check_environment` and `create_session`.
End sessions with `terminate_session` before stopping the task. A scheduled
stop can be abrupt and ends the remaining processes in each session's job.

---

## Troubleshooting

See **[references/troubleshooting.md](references/troubleshooting.md)**
for detailed troubleshooting including:

- Port conflicts
- Session creation failures (missing `uv`, missing `debugpy`, `connect_timeout`)
- MCP config errors (`invalid_union`)
- Breakpoints not firing or binding to a different line
- Stale sessions
- MCP handshake failures after server restart (`-32602`)
- Headed and headless Playwright display / `XAUTHORITY` issues
- Full cleanup commands

---

## Where to Find Tool Details

Use these sources, in this order:

1. **Live MCP tool docs** in the agent runtime: best source for exact parameters and return shapes.
2. **`src/py_debug_mcp/server/mcp_app.py`**: authoritative source code for all 38 registered tools and their docstrings.
3. **`CHANGELOG.md`**: breaking and additive changes to tool behavior.
