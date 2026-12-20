# py-debug-mcp: DAP Debug Server over MCP

`py-debug-mcp` is an MCP (Model Context Protocol) server that manages `debugpy`/DAP sessions for **any Python program**: plain scripts, `python -m module` invocations, or `pytest` test suites. An AI agent or MCP client calls structured tools to create debug sessions, set breakpoints, step through code, inspect variables, and evaluate expressions without handling subprocess management or raw DAP framing.

## Architecture

```mermaid
flowchart LR
    Client["MCP Client / Agent"] -->|"MCP over SSE (default 127.0.0.1:9718)"| Server["py-debug-mcp (FastMCP)"]
    Server -->|"DAP over TCP (127.0.0.1:ephemeral)"| Debugpy["debugpy subprocess"]
```

`py-debug-mcp` owns the full lifecycle of each `debugpy` subprocess.

### Why an MCP Server?

The server handles three responsibilities that every client would otherwise have to duplicate:

1. **Subprocess and DAP lifecycle management.** The server launches `debugpy`, allocates a free localhost TCP port, retries the DAP socket connection, drains stdout/stderr pipes (preventing OS pipe-buffer deadlocks), and terminates the child process on cleanup.
2. **Session persistence across client reconnects.** Debug sessions live in the server independently of any single client connection. A client can disconnect and reconnect and resume via `session_id`. `py-debug-mcp` uses SSE transport (not stdio) so sessions survive client restarts.
3. **Protocol translation (DAP to MCP tools).** DAP is a stateful, sequential, framed TCP protocol. `py-debug-mcp` exposes it as 38 typed MCP tools (`create_session`, `wait_for_stopped`, `get_scopes`, `get_variables`, `evaluate_expression`, `continue_execution`, and more) that any MCP-compatible client can call natively.

## Installation and Running

The server requires Python 3.14+. [uv](https://docs.astral.sh/uv/) can install it alongside your project's own Python. The server supplies `debugpy` for local launches. Your project only needs its usual dependencies.

### From PyPI

On Windows 11 x64, run these commands in PowerShell. Windows process tree cleanup requires 0.1.3 or later.

Use 0.1.5 or later to break on a function by name, step into a chosen call, select exception types and inspect stack frames beyond the first 20. Stop any running server before upgrading. The install command replaces an older version pin.

```bash
uv tool install --python 3.14 "py-debug-mcp>=0.1.5"
py-debug-mcp
```

To run without a permanent installation, use `uvx --from "py-debug-mcp>=0.1.5" py-debug-mcp`. To install in a Python 3.14+ environment, use `pip install "py-debug-mcp>=0.1.5"`.

### From a local checkout

```bash
uv sync --dev
uv run py-debug-mcp
```

To install the checkout as a CLI tool, run `uv tool install .` in it.

### CLI options and environment variables

```bash
py-debug-mcp [--port PORT] [--host HOST] [--help]
```

| Variable / Flag | Default | Description |
|---|---|---|
| `PY_DEBUG_MCP_PORT` / `--port` | `9718` | Port for the SSE server (`--port` overrides the env var) |
| `PY_DEBUG_MCP_KEEP_SERVER_PATH` | unset | Set to `1` to keep the server virtual environment on the inherited PATH for local launches. |
| `--host` | `127.0.0.1` | Bind address for the SSE server |

### MCP client configuration

Point your MCP client at the server's SSE endpoint. For example, in Copilot CLI (`~/.copilot/mcp-config.json`):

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

Restart your MCP client after updating its configuration so it loads the `py-debug-mcp` tools.

### First session

With the server running and your MCP client connected, save these two lines as `hello.py` in a directory of your choice.

```python
answer = 6 * 7
print(answer)
```

Ask the client to make these tool calls. Replace `/path/to/example` with the absolute directory containing the file, for example `C:/work/example` on Windows. Each call uses the previous result where indicated.

```python
check_environment(cwd="/path/to/example")
created = create_session(cwd="/path/to/example", script="hello.py", breakpoint_lines=[2])
session = created["session_id"]
stop = wait_for_stopped(session_id=session)["data"]
evaluate_expression(session_id=session, frame_id=stop["frame_id"], expression="answer")
terminate_session(session_id=session)
```

You should stop before `print` and see `42`. This works in a uv project or a plain directory, including on systems with only `python3` on PATH. For a persistent service, put `uv` on the **service's** PATH and always pass the target's `cwd`.

`check_environment` is optional. It runs the selected Python and debugger with the same launch options as `create_session`, including any custom runner. It can download Python or build dependencies. It reports `python_executable`, `python_version`, `debugpy_version` and `temporary` in `data`. When `temporary` is true, repeat the same options for the launch. The reported interpreter path expires with the check.

On POSIX, a timeout or shutdown gives the check's process group up to one second to exit after SIGTERM. If a child ignores SIGTERM and the group has to be killed, uv can leave a temporary environment in its cache.

### Agent Skill, persistent services, and troubleshooting

The repository has an [Agent Skill](https://agentskills.io/) in [`skills/py-debug-mcp/`](https://github.com/lcjanke2020/py-debug-mcp/blob/master/skills/py-debug-mcp/SKILL.md). It gives an agent the operational knowledge that the MCP tool schemas do not carry:

- **Skill**: [`SKILL.md`](https://github.com/lcjanke2020/py-debug-mcp/blob/master/skills/py-debug-mcp/SKILL.md) (quick start, launch modes, debugging workflow, and client configuration)
- **macOS persistent service (`launchd`)**: [`references/launchd-service.md`](https://github.com/lcjanke2020/py-debug-mcp/blob/master/skills/py-debug-mcp/references/launchd-service.md)
- **Linux persistent service (`systemd --user`)**: [`references/systemd-service.md`](https://github.com/lcjanke2020/py-debug-mcp/blob/master/skills/py-debug-mcp/references/systemd-service.md)
- **Windows 11 sign-in (Task Scheduler)**: [`references/windows-service.md`](https://github.com/lcjanke2020/py-debug-mcp/blob/master/skills/py-debug-mcp/references/windows-service.md) (0.1.3 or later)
- **Troubleshooting**: [`references/troubleshooting.md`](https://github.com/lcjanke2020/py-debug-mcp/blob/master/skills/py-debug-mcp/references/troubleshooting.md) (port conflicts, MCP config errors, breakpoints, handshakes after a restart, and Playwright display setup)
- **Demos**: [`references/demos.md`](https://github.com/lcjanke2020/py-debug-mcp/blob/master/skills/py-debug-mcp/references/demos.md) (the demo targets in this repository)

The guides are plain Markdown, so a person can follow them too. The skill is not part of the installed package. To give it to an agent, copy the `skills/py-debug-mcp` directory from a checkout into the directory where the agent looks for skills. For Claude Code that is `~/.claude/skills/`:

```bash
git clone https://github.com/lcjanke2020/py-debug-mcp.git
mkdir -p ~/.claude/skills
cp -R py-debug-mcp/skills/py-debug-mcp ~/.claude/skills/
```

## Launch Configuration

`create_session` supports three calling styles:

### 1. Plain script

```python
create_session(
    script="path/to/myscript.py",
    breakpoint_lines=[10, 20],
    args=["--flag", "value"],  # optional script args
    cwd="/some/dir",  # optional working dir
)
```

### 2. Module mode (`python -m module`)

```python
create_session(
    module="myapp",
    primary_file="src/myapp/handler.py",  # source file your breakpoints live in
    breakpoint_lines=[42],
    args=["--port", "8080"],
    env={"DEBUG": "1"},
)
```

### 3. Pytest shorthand

```python
create_session(
    test_file="tests/test_x.py",
    breakpoint_lines=[10],
    pytest_args=["-s", "--headed"],  # deprecated: prefer module="pytest" with args=
)
```

When neither `module` nor `script` is set, `create_session` defaults to `module="pytest"` using `test_file`.

### Notes on `runner`, `python_executable`, `env_file`, and `cwd`

| Launch options | Python used by the target |
|---|---|
| Omit both `runner` and `python_executable` | Look for an existing `.venv` from `cwd` up to and including the nearest directory with `pyproject.toml`. Use it as installed. Otherwise run `uv run --isolated -- python` in `cwd`. |
| `python_executable="/path/to/venv/bin/python"` | Use this interpreter directly. This also works with other environment managers and without uv. |
| `runner=[]` | Skip uv. Use the specified interpreter, or search PATH in directory order for `python` then `python3` in each directory. |
| Nonempty `runner` | Keep the exact prefix, including any separator, and run `<prefix> <python_executable> -m debugpy ...`. Python defaults to `python` inside the wrapper. |

For local launches the target Python runs the server's `debugpy` package directory. This leaves the target's dependency declarations alone, even when it pins another debugger version. The target Python must be supported by the installed debugpy version. Compiled debugger extensions may be unavailable across Python versions.

Relative paths to a local interpreter or wrapper, such as `.venv/bin/python` or `./wrapper`, start at `cwd`. A bare wrapper name is looked up on the server's PATH. The wrapper resolves its own Python argument.

Local launches remove directories under the running server's own virtual environment from the inherited PATH before looking up Python or activating the target environment. A different project environment activated in the shell stays on PATH. An explicit PATH in `env` or `env_file` takes precedence. To use the server's interpreter deliberately, pass its path as `python_executable`.

An existing `.venv` is never synced automatically. Prepare it with your normal project setup if dependencies are missing. For a fresh project, uv prepares an isolated environment from the declared dependencies. In a plain directory it provides a clean Python. Use an explicit interpreter for undeclared dependencies, a custom venv location, or offline use with a prepared environment.

In a uv workspace, discovery stops at the member's `pyproject.toml`. If `cwd` is inside a member and you want to reuse the shared environment, pass `python_executable="/path/to/workspace/.venv/bin/python"` to both `check_environment` and `create_session`.

A custom runner may run on another filesystem, so its Python still needs `debugpy`. If it reports `No module named debugpy`, omit the wrapper for local launches or install the package in the environment named by the error with `uv pip install --python /path/to/python debugpy`.

On Linux and macOS, a custom runner must replace itself with Python (for example, `exec "$@"` in a shell wrapper) or forward SIGTERM and wait for Python to exit. Otherwise, stopping the server during startup can leave Python running. On Windows the session's Job Object covers both the runner and its local children.

Before debugpy attaches on POSIX, Python started through `uv` or a forwarding wrapper must also respond to SIGTERM. If startup code such as `sitecustomize.py` ignores it, use `python_executable` to launch Python directly so the server can kill it after the grace period.

When `create_session` uses `uv` on POSIX, a build hook that `uv` already started can keep writing to the project after shutdown. To avoid overlapping builds on restart, prepare a virtual environment first and pass its Python as `python_executable`.

- **`connect_timeout`** (default `30`) is how many seconds `create_session` waits for `debugpy` to start listening. A runner can need a while before it starts Python at all: a first `uv run` builds the environment. If the time runs out, the error names the limit and includes the end of the debuggee's stderr; pass a larger value and try again.
- **`env_file`** is an optional path to a dotenv-format (`KEY=VALUE` per line) file whose entries are merged into the debuggee's subprocess environment (for example `.env` or `config/dev.env`). When both `env_file` and `env` are supplied, `env` overrides matching keys from the file. Missing files raise `FileNotFoundError` rather than being silently ignored, and blank entries (`KEY` or `KEY=`) are skipped so they do not shadow inherited variables with empty strings.
- **`cwd`** sets the subprocess working directory. Relative `script`, `primary_file`, `test_file` and `env_file` paths, and relative `file` paths passed to `add_breakpoints`, `remove_breakpoints` and `goto_targets`, are resolved against `cwd` (not the server's own working directory) so `debugpy` and the breakpoint table agree on absolute paths.

### What is debugged

On Windows each session and environment check runs in its own Job Object. Removing a session with `terminate_session` ends the whole local process tree, including children left by an exited program. Start any service that must outlive a session separately. If cleanup fails, retry with the same session ID. If Windows could not list the job's processes before stopping them, the server cannot verify their exit on retry. In that case, finish other sessions and restart the server. If Windows refuses job assignment, the launch fails. Temporary uv environments can remain in the uv cache after a run.

Windows launches use `NUL` for standard input. A program that calls `input()` gets `EOFError`. Console programs start without a console window, so Ctrl+C in the server terminal does not reach them directly.

Only the launched program is debugged. A Python process that the program starts itself (through `subprocess` or `multiprocessing`, for example) runs without the debugger, and breakpoints in its code are not hit.

### Optional Playwright inspection

When debugging a Playwright test with a `page` object in scope, `get_page_state` returns the live page URL, title, and visible body text (`{"available": True, ...}`). Pass it the `primary_frame_id` from `get_status` or `wait_for_stopped`. This is the test's own frame, where `page` is in scope even when execution has stopped in a helper below it. For non-Playwright sessions, `get_page_state` returns `{"available": False, "message": "..."}` and all other debugger tools work normally.

Only collecting a stop with `wait_for_stopped` disables Playwright timeouts on that page. If you reconnect to an uncollected pause, call `wait_for_stopped(timeout=0)` with the session ID to apply that behavior. Reading `get_status` alone leaves the page settings unchanged.

## MCP Tools

The server exposes 38 tools over MCP covering session lifecycle, breakpoints (including function breakpoints, conditional breakpoints, hit counts, logpoints, and multi-file breakpoints), exception breakpoints and tracebacks, stepping, stack traces, thread listing, variable inspection and mutation, watch expressions, expression evaluation, pause/goto control, and optional Playwright page state inspection.

See [`src/py_debug_mcp/server/mcp_app.py`](https://github.com/lcjanke2020/py-debug-mcp/blob/master/src/py_debug_mcp/server/mcp_app.py) for the complete tool surface and parameter schemas. [`CHANGELOG.md`](https://github.com/lcjanke2020/py-debug-mcp/blob/master/CHANGELOG.md) lists changes to what the tools accept and return, for clients written against an earlier contract.

### Reconnect to a live session

To try recovery with the [first session](#first-session), disconnect at the breakpoint before calling `terminate_session`. Leave the server running and connect a new client to the same endpoint.

1. Call `list_sessions()`. In `data.sessions`, find the target by its working directory (`cwd`), `script` or `module`, and `primary_file`. The `pid` is the Python process ID, or null until debugpy reports it. The list omits arguments, environment variables and output.
2. Pass that entry's `session_id` to `get_status`. You can repeat this call even if an earlier client already collected the stop or lost the reply. A status read leaves a pending stop available to `wait_for_stopped` and does not evaluate watches.
3. For a `"stopped"` program, use the same frame and thread fields as in `wait_for_stopped`. This example expects exactly one matching `hello.py` session.

```python
sessions = list_sessions()["data"]["sessions"]
[target] = [s for s in sessions if s["script"] == "/path/to/example/hello.py"]
session = target["session_id"]
state = get_status(session_id=session)["data"]
if state["status"] == "stopped":
    evaluate_expression(session_id=session, frame_id=state["frame_id"], expression="answer")
    list_breakpoints(session_id=session)
```

Use `continue_execution` with `state["thread_id"]` when ready. Discard old frame references after a continue, step or jump. The `alive` field tracks the launched process, which can stay alive briefly after debugpy reports an exit.

| Other `data.status` values from `get_status` | Next action |
|---|---|
| `"running"` | Call `wait_for_stopped` or interrupt with `pause`. |
| `"busy"` | Retry `get_status` after the current debugger operation finishes. |
| `"partial"` | The stopped thread resumed. Check `get_threads` for other threads. |
| `"disconnected"` | The server lost its connection to debugpy. Use `terminate_session` to clean up the process. |
| `"exited"` | Read the output by ID and call `terminate_session` to remove the session. |

If the program finished while you were away, call `list_sessions(include_exited=True)` to recover its ID. By default, the list shows live programs and sessions that still need cleanup after a failed Windows stop. Those sessions appear as `"disconnected"` even if the launcher has exited. Retry `terminate_session` with the same ID. Successful removal discards the entry and its output.

All clients connected to the server can discover and control the same programs. Keep the endpoint private. Reconnecting never starts a second program or resumes one. Stopping the service ends its sessions. After a restart you need a new launch.

### Reuse breakpoints after a restart

By default, breakpoints last for one session. To save the [first session](#first-session) example, call `save_breakpoint_config` while paused, before terminating it. Choose a new name. The server saves the current breakpoints and updates that name whenever the debugger accepts a change.

```python
save_breakpoint_config(session_id=session, name="hello")
add_breakpoints(session_id=session, lines=[1])
remove_breakpoints(session_id=session, lines=[2])
terminate_session(session_id=session)
```

On the next run, even after restarting the service, use the same project working directory. Select the name explicitly and pass an empty list for the initial lines. The server restores all files, function names and exception settings before allowing the program to run.

```python
project = "/path/to/example"
list_breakpoint_configs(cwd=project)["data"]["names"]  # includes "hello"
created = create_session(cwd=project, script="hello.py", breakpoint_config="hello", breakpoint_lines=[])
session = created["session_id"]
wait_for_stopped(session_id=session)["data"]["line"]  # 1
terminate_session(session_id=session)
delete_breakpoint_config(cwd=project, name="hello")
```

- **What survives.** The configuration stores the requested lines in each file, conditions, hit conditions, log messages, function names and exception settings. Hit counts start over. Supply the launch options again. The server does not save arguments, environment, watches, evaluated results, output or process state.
- **Startup exceptions.** Restore `raised` or a built-in type with `always` to catch exceptions from the first line, even without a line breakpoint. The server pauses tracing during debugpy 1.8's pre-launch scan of installed packages. Other startup code, including imports and test discovery, can still trigger stops. A custom debugger that lacks this logging hook can also stop in the scan.
- **Changed files.** Check `created["data"]["results"]` for each requested line. A missing source file may be unverified and a line may move to nearby code. The saved request stays at the original line until you edit it.
- **Project scope.** Use an explicit `cwd` containing the script, primary file and breakpoint files. The server checks real paths before launch and again during debugger setup. Only use wrappers that see the same project at the same paths. The server checks the directory's filesystem identifier on Linux or its creation time and file ID where available on macOS and Windows. These checks cannot distinguish changes made within the same directory, such as switching branches.
- **Stop saving edits.** `list_sessions` shows the selected `breakpoint_config`. Call `deselect_breakpoint_config(session_id=session)` to return to session-only edits with all live breakpoints and filters intact. This leaves the saved copy unchanged. Deselect before adding breakpoints in libraries outside the project.
- **Editing and clearing.** Use `remove_breakpoints` to clear lines and `set_exception_breakpoints(filters=[])` with the session ID to clear filters. Deleting a configuration leaves live breakpoints and selections alone. If another session changed or deleted the name, or a write fails, the tool reports that the edit took effect in the debugger but was not saved. Deselect to continue locally or use `save_breakpoint_config` with a new name to keep your version.

**Only restore configurations you trust.** Conditions and log expressions can execute Python. All clients of the service share its saved configurations. Avoid secrets in expressions and messages. The server keeps them in plain text in `py-debug-mcp/breakpoints.sqlite3` under `$XDG_STATE_HOME` (default `~/.local/state`) on Linux, `~/Library/Application Support` on macOS, or `%LOCALAPPDATA%` on Windows. The state directory must be outside the project.

#### Confirm a restore after a directory change

If you replace the project directory or the server cannot identify it reliably, the server stops before launching Python. Some filesystems report a different ID after a remount, which also requires confirmation. Inspect the saved requests without running them.

```python
saved = get_breakpoint_config(cwd=project, name="hello")["data"]
print(saved["files"], saved["function_names"], saved["exception_filters"], saved["exception_types"], saved["confirmation_required"])
```

Review the relative paths, lines and expressions against the current project. Only if you approve them for this run, retry the launch with `breakpoint_confirmation=saved["confirmation"]` in addition to `breakpoint_config="hello"` and `breakpoint_lines=[]`. A changed save invalidates the confirmation. Never retry automatically. Confirmation leaves all source path checks in place. The first saved edit records the current directory identity. If the filesystem supplies no stable identity, each restore needs confirmation.

### What `wait_for_stopped` returns

`data.status` is always one of:

| `status` | Meaning | Other fields |
|---|---|---|
| `"stopped"` | Execution is paused | `reason` (`breakpoint`, `step`, `exception`, `pause`, ...), `thread_id`, `frame_id` (the frame where execution stopped), `primary_frame_id` (the frame in the session's primary file), `file`, `line`, `function`, and `watches` when watch expressions are set |
| `"exited"` | The program has ended | `return_code` (null if the process had not finished yet); `get_status` has the output |
| `"timeout"` | The wait did not collect a stop or observe an exit before its deadline | none |

Both `wait_for_stopped` and a paused `get_status` include these optional fields from the debugger's stop event.

- `hit_breakpoint_ids` lists the breakpoints that fired. For example, `[0]` matches a [breakpoint result](#what-the-breakpoint-tools-return) with `breakpoint_id=0` **at the time of the stop**. If IDs are missing or a later edit replaced them, compare the stop's `file` and `line` with each result's `file` and `bound_line`. This can narrow the possibilities without identifying a unique request. For example, when a blank line and the statement above it bind to the same line, `debugpy` can omit the hit IDs and both requests match the location.
- For `reason="exception"`, `exception_text` usually gives the type, such as `"ValueError"`, and `exception_description` usually gives the message, such as `"caught me"`. Either field can be absent. The server preserves debugger placeholders such as `exception: type unknown` and `exception: no description`. You may see the latter for `raise ValueError()`. Reading the summary requires no expression evaluation or traceback request.

Each exception summary field is limited to 2,000 characters, including a notice with the original length if truncated. The server escapes lone Unicode surrogates (for example, `\udcff` from a filename) so the rest of the stop remains readable. For a longer message or the traceback, [inspect the exception](#inspecting-an-exception) before continuing.

A `timeout` of `0` checks for a pending stop or an exit without waiting. If another call is using the debugger connection, the check returns `"timeout"` and leaves any pending stop available. Retry after that call finishes. Each stop is reported once. Use `get_status` to read a pause that another client already collected.

Call `wait_for_stopped` after every request that sets the program running again. When a thread resumes, the debugger discards that thread’s uncollected stop. If another thread stays paused, you can still collect its stop. After a `goto` the thread stays paused, and `wait_for_stopped` reports the new position with `reason` `goto`.

`continue_execution`, `step_over`, `step_in`, `step_out` and `goto` need a paused program. While the program is running, or after it has ended, they fail with an error that says so and send nothing to the debugger.

On Python 3.12 and later, a jump can set unassigned local variables to `None` and trigger a `RuntimeWarning`. Before jumping, `goto` checks the paused frame and the program's warning filters. If the warning would raise an exception, the tool refuses the jump. At module or class scope, Python can hide temporary variables used by comprehensions. The tool also refuses a jump if one of those variables could trigger the exception. Use `get_status` to inspect the same pause, then step through the code.

### Read a deep stack

`get_stack_trace` starts at the top frame (index 0) and requests 20 frames by default. Pass a nonnegative integer for `start_frame` and a positive integer for `frame_count`. Invalid values fail before the request. Adapters without stack pagination support still accept the default call.

```python
start = 0
while True:
    page = get_stack_trace(session_id=session, thread_id=thread, start_frame=start, frame_count=20)["data"]["body"]
    frames = page["stackFrames"]
    if not frames:
        break
    for frame in frames:
        print(frame["id"], frame["name"])
    start += len(frames)
    if "totalFrames" in page and start >= page["totalFrames"]:
        break
```

Advance by the number of frames returned, even on a short page. If the adapter omits `totalFrames`, continue until an empty page. Use any returned `id` as the `frame_id` for `get_scopes` or `evaluate_expression` while the thread stays paused. Paging leaves the stop's `frame_id` and `primary_frame_id` unchanged. Start again at frame zero after the thread moves.

### Step into a particular call

When paused on `result = first(n) + second(n)`, ask for the choices in the stopped frame. For example, if the list includes `second(n)`, use its ID to enter that call.

```python
targets = get_step_in_targets(session_id=session, frame_id=stop["frame_id"])["data"]["body"]["targets"]
second = next(t for t in targets if t["label"] == "second(n)")
step_in(session_id=session, thread_id=stop["thread_id"], target_id=second["id"])
stop = wait_for_stopped(session_id=session)["data"]
```

The list can be empty or include calls on later lines. debugpy 1.8.22 on Python 3.14 can omit calls with keyword arguments. Each entry keeps the adapter's `id`, `label` and any source range. Use the top frame. When you list an older frame, debugpy can accept the target and stop on the return to that frame.

Use only the latest list for the thread at this pause. A new lookup can reuse the same numbers, starting at zero. Refresh after each new stop, even if another pause reports the same line. If the adapter lacks support or rejects a target, the server reports an error. Check `get_status` before retrying. Omit `target_id` for ordinary stepping.

### Break on a Python exception type

At a program breakpoint, select the exceptions you want to inspect. For example, to skip a caught `ValueError` and stop on a caught `KeyError`, use the first call below.

```python
set_exception_breakpoints(session_id=session, filters=[], exception_types={"KeyError": "always"})
# Later, replace that selection with just uncaught OS errors.
set_exception_breakpoints(session_id=session, filters=[], exception_types={"OSError": "unhandled"})
set_exception_breakpoints(session_id=session, filters=[])  # clear all exception stops
```

Map each exception class to `always` (even if caught), `unhandled` (uncaught), or `userUnhandled` (unhandled in user code). A base class can also match subclasses. Pass `filters=[]` with a type selection. Each request replaces the whole selection. A general filter such as `filters=["uncaught"]` works as before and removes all type selections. Mixing nonempty filters and types or requesting types without adapter support fails before the change.

Use built-in names such as `KeyError` or `builtins.KeyError` for saved configurations. When enabling `raised` or `always` in a live session, wait for `wait_for_stopped` to report a program breakpoint first. Calling `set_exception_breakpoints` immediately after `create_session` can catch the debugger's own startup exceptions.

In a live session, you can also use a qualified name such as `myapp.errors.BadInput` or `__main__.BadInput`. First deselect any saved configuration and pause after the class has been defined. If the module is imported, wait for it and its parent packages to finish importing. A pause inside an import can hold a lock that debugpy needs. Clear application types before saving.

Application exception names must refer to a class bound directly in the module. For a nested class such as `Model.DoesNotExist`, use a module-level alias. For example, if `models.py` defines `Missing = Model.DoesNotExist`, select `models.Missing`. The server rejects `models.Model.DoesNotExist`.

The server uses one DAP `evaluate` request to check the entire selection against the target's loaded modules before sending it to debugpy. A misspelled name, an unloaded module, or an unavailable built-in leaves the previous selection in place. Restoring a saved type also requires the target's Python version to provide it. Only use trusted classes because debugpy can perform imports when setting breakpoints.

### Inspecting an exception

When `wait_for_stopped` or `get_status` reports `reason="exception"`, call `get_exception_info(session_id, thread_id)` with that stop's thread ID. The thread stays paused and any queued stop remains available. You can also request details after reconnecting to the same server.

Read `data.body.exceptionId` and `data.body.breakMode`. The adapter may also supply `description`, `details.stackTrace` and nested exceptions in `details.innerException`. Each text field has room for 32,000 characters, including a notice if truncated. Long tracebacks keep both ends.

In debugpy 1.8.22, look for chained causes at the start of the traceback. The reported exception comes last, with its frames listed from the failing frame out toward the caller. For an `ExceptionGroup`, debugpy may show only the group's own frames.

If you only need the message as first reported, use `exception_description` on the stop. The server sends no DAP `evaluate` request for details, but debugpy can call the exception's `__str__` again to format the description and traceback. A custom `__str__` can change program state or return different text on each call. If formatting fails, `details.stackTrace` may be empty. Use `get_stack_trace` for the frames.

Very large messages can exceed debugpy's packet limit before the server can shorten the reply. The server skips the request if the stop description exceeds 5 MiB in ASCII-escaped JSON. For a large chain of exceptions, prefer `get_stack_trace` even if the final message is short. To inspect part of a long message, you can pass `str(__exception__[1])[32000:32500]` to `evaluate_expression` in the failing frame. This runs code in the target, including any custom `__str__`.

A thread ID identifies a thread across stops. Once the thread resumes, its previous traceback is no longer available. If the adapter lacks `exceptionInfo` support, use the stop summary and `get_stack_trace`.

Read the traceback before stepping any thread. A step normally resumes all threads. If you step a thread blocked in `join()`, debugpy can acknowledge the request while a worker remains paused. Check `get_status` and continue the worker so the join can finish.

To inspect an exception your program catches, run this script with debugpy 1.8.22 or later in the target environment.

```python
import debugpy

def fail():
    value = 42
    raise ValueError("caught me")

try:
    fail()
except ValueError:
    debugpy.trigger_exception_handler()
```

1. Start with a breakpoint on line 1. After the first stop, call `set_exception_breakpoints` with `filters=["uncaught"]`, then `continue_execution`.
2. Call `wait_for_stopped`. The handler presents the original failure in `fail` on line 5. Pass the returned `thread_id` to `get_exception_info`. Expect `ValueError`, `caught me` and break mode `unhandled` because the handler presents the caught exception as uncaught.
3. Use the stop's `frame_id` with `get_scopes`, then pass the Locals scope's `variablesReference` to `get_variables` to see `value = 42`. These frames have already unwound. Use `continue_execution` to return to the handler. The next wait reports exit code 0.

### Expanding an evaluated value

Suppose the program has just assigned `items = [[1, 2], [3, 4]]`. Calling `items.pop()` again would remove the other list. Use the reference from the first call to inspect the list it returned.

```python
value = evaluate_expression(session_id=session, frame_id=frame, expression="items.pop()")["data"]
# value["result"] is "[3, 4]" and value["type"] is "list".
ref = value.get("variables_reference", 0)
if ref > 0:
    children = get_variables(session_id=session, variables_reference=ref)["data"]["body"]["variables"]
    # Entries named "0" and "1" have values "3" and "4". One list remains in items.
```

`data.result` is the display string, including `<error: ...>` on evaluation failure. The debugger can omit `data.type` or `data.variables_reference`. Zero means there are no children. To go deeper, pass a child's positive `variablesReference` to `get_variables`.

If the client reports `Error serializing to JSON`, the expression may already have run. Check for side effects before retrying. If a watch caused this error during `wait_for_stopped`, use `get_status` to recover the pause. A second wait can time out because the first call already collected the stop.

Entries under an evaluation result omit `evaluateName`, unless the object is already known by a variable name from Locals or Globals. debugpy otherwise builds that name from the expression, such as `items.pop()[0]`, so evaluating it would remove the other list. debugpy can include groups and `len()` alongside the numbered entries. Use references while the same thread is paused. Get fresh ones after a resume, step or jump. Expressions can change the program even if they fail.

### Changing a variable

Evaluation results and their children are for inspection. Writing through `items.pop()` could remove another list. Before writing, refresh the path debugpy will use for the assignment.

- **Changed container.** After `items.pop(0)`, the path `items[0]` names the next element. Call `get_variables` on `items` again and select the entry you want. Listing Locals alone leaves old indices in place.
- **New or rebound variable.** After `(x := y)`, look up `x` again through Locals or Globals and use its current reference. A watch on `items[-1]` returns only text, but debugpy can remember that path. If you then assign `items.pop()` to `last`, writing through the assignment result can change the remaining list. Look up `last` in Locals first.

Use `get_scopes` and `get_variables` at the current stop. Pass `set_variable` the scope or container's `variables_reference`, the exact name of an existing variable and a Python expression for the new value. For example, `name="rate", value="rate + 2"` adds two to the current rate. A misspelled local or a value such as `"rate +"` fails the call. A valid assignment can leave the value unchanged.

Check `data.body.value` for the value the debugger reports. Refresh references after resuming, stepping or jumping. Expressions can have side effects even if they raise an exception.

### What the breakpoint tools return

`create_session`, `add_breakpoints` and `remove_breakpoints` return `data.breakpoints` (the requested lines of every file) and `data.results` (the debugger's answers). Each result pairs the requested `file` and `line` with `verified`, `bound_line` and optional `message` and `breakpoint_id`. `debugpy` moves a breakpoint on a blank or comment line to code nearby, so compare `bound_line` with the line you asked for. `verified: false` means the breakpoint will not stop anything, for example because the file does not exist.

An edit returns fresh results for every remaining line in the changed file. Replace the whole file's ID mapping for future stops, even for lines you kept. If you edit during a pause, keep the previous results to interpret that stop. Even a queued stop collected after the edit reports the IDs that fired before it. Saved configurations store only the requests. Use the new IDs returned on restore.

After reconnecting, `list_breakpoints(session_id=session, include_results=True)` returns the latest results for all files without resetting hit counts. Omit `include_results` to get just the requested lines.

### Break on a function by name

Pause before the call you want to catch. For example, on a line containing `first(n) + second(n)`, set a breakpoint on `second` and continue.

```python
set_function_breakpoints(session_id=session, names=["second"])
continue_execution(session_id=session, thread_id=thread)
stop = wait_for_stopped(session_id=session)["data"]
print(stop["reason"], stop["function"])  # function breakpoint second
set_function_breakpoints(session_id=session, names=[])
```

Each call replaces the entire list of function names. An empty list clears it. File and line breakpoints stay in place. debugpy matches the exact, case-sensitive Python code name across modules and classes, so `save` can catch several different methods. Use distinct bare names. A verified name may never run.

Both `set_function_breakpoints` and `list_function_breakpoints` return `data.results` with each `name`, `verified` flag and optional `breakpoint_id` and `message`. Match IDs with `hit_breakpoint_ids` on either stop view when available. Saved configurations restore the names before execution. The server pauses tracing during debugpy 1.8's pre-launch package scan, but library calls during imports and test discovery can still match. Check `create_session` for fresh IDs in `data.function_results`. An adapter without function breakpoint support rejects the request or restore.

### Where logpoint messages go

A logpoint (`log_messages` in `add_breakpoints`) writes its message each time execution passes the line, and does not stop. `debugpy` sends these messages to the debug client and does not write them to the program's stdout. `get_status` returns the last 2000 characters as `debugger_output`, while the program runs and after it has ended.

## Repository Layout

```text
.
├── docs/
│   └── mystery_number_demo.md  Self-contained agent debugging demo
├── evals/                      Agent evals: a separate project, see evals/README.md
├── skills/
│   └── py-debug-mcp/           Agent Skill and operational guides
│       ├── SKILL.md            Setup, launch modes, and debugging workflow
│       └── references/
│           ├── demos.md            Checked-in demo catalog
│           ├── launchd-service.md  macOS Launch Agent setup
│           ├── systemd-service.md  Linux systemd user service setup
│           ├── windows-service.md  Windows Task Scheduler setup at sign-in
│           └── troubleshooting.md  Common issues and cleanup
├── scripts/
│   └── check_dist.py           Release-artifact content check
├── CHANGELOG.md                Changes to the tool contract
├── src/py_debug_mcp/
│   ├── server/                 Server package
│   │   ├── breakpoint_store.py Project-scoped saved breakpoints
│   │   ├── mcp_app.py          MCP server and tool definitions (FastMCP)
│   │   ├── project_identity.py Directory checks for saved breakpoints
│   │   ├── service.py          Transport-independent async service layer
│   │   └── session_manager.py  DebugSession and SessionManager
│   ├── demo/                   Demo programs for the debugger
│   │   ├── test_debugger_demo.py  Pytest demo covering all 38 tools
│   │   ├── demo_helpers.py        Cross-file breakpoint helpers
│   │   ├── demo_plain_script.py   Non-Playwright plain script demo
│   │   └── add_two_numbers.py     Mystery-number demo target
│   ├── entry.py                CLI entry point (`py-debug-mcp`)
│   ├── dap_client.py           Minimal DAP protocol client over TCP
│   ├── launch_config.py        LaunchConfig Pydantic model
│   ├── launch_environment.py   Python and debugger selection
│   └── page_inspector.py       Optional Playwright page state extraction
└── tests/                      Tests
    ├── bp_markers.py           Finds the `# BP:` marker lines of the demos
    ├── conftest.py             Shared fixtures
    ├── server_process.py       Starts the real server as a subprocess
    ├── test_bp_markers.py      Marker lookup tests
    ├── test_breakpoint_store.py  Saved requests, project isolation and storage failures
    ├── test_check_dist.py      Release-artifact check tests
    ├── test_dap_client.py      DAP framing and read-deadline tests
    ├── test_debug_session.py   Session paths, breakpoint answers and stop results
    ├── test_debugpy_smoke.py   End-to-end sessions against real debugpy
    ├── test_demo_walkthrough.py  The ten-station demo in one session, through a real server
    ├── test_launch_config.py   LaunchConfig and dispatch tests
    ├── test_launch_environment.py  Interpreter selection and first sessions
    ├── test_mcp_server.py      MCP tool tests (in-memory transport)
    ├── test_output_tail.py     Bounded debuggee-output buffer tests
    ├── test_page_inspector.py  Playwright graceful-degradation tests
    ├── test_reconnect.py       Recover live pauses and restore breakpoints after a restart
    ├── test_server_shutdown.py Signal handling of a real server process
    ├── test_service.py         Service layer tests
    └── test_session_startup.py Connect-timeout and startup-cleanup tests
```

## Development and Testing

```bash
# Run all tests (no display or Playwright required; some tests start
# real debugpy sessions and a real server on localhost)
uv run pytest -v

# Lint and type-check
uv run ruff check .
uv run pyright
```

### Agent evals

[`evals/`](https://github.com/lcjanke2020/py-debug-mcp/blob/master/evals/README.md) measures whether an agent can drive the tools: a model gets a debugging task, and a scorer reads its tool calls. It is a project of its own, with its own dependencies and lock file, and it is not part of the package. Its tests need no model: `cd evals && uv sync && uv run pytest`.

### Building release artifacts

Build from a clean checkout of the commit you intend to release, into an empty directory, and check the archives before uploading them:

```bash
rm -rf dist
uv build
uv run python scripts/check_dist.py dist
```

The build backend packages every file under the included directories that git does not ignore, whether or not the file is tracked, and it packages files as they are in the working tree. A tree that holds local notes, tool configuration or uncommitted edits can leak them into the artifacts. `check_dist.py` compares the archives with the `HEAD` commit and fails if:

- the directory does not hold exactly one sdist and one wheel for the committed name and version (an archive left over from an earlier build fails the check);
- an archive contains anything other than committed files and the metadata that the build generates for the committed name and version;
- an archive contains a committed file that the build does not put there, such as a file outside the sdist's `only-include` paths;
- a packaged file differs from the committed file;
- a committed file that belongs in an archive is missing from it (an archive built before the latest commit fails the check);
- an archive lacks its metadata, or the wheel's metadata differs from the sdist's;
- tracked files have uncommitted changes.

CI runs the same check on every build.

### Releasing

Releases go to [PyPI](https://pypi.org/project/py-debug-mcp/) from GitHub Actions with [trusted publishing](https://docs.pypi.org/trusted-publishers/). The repository stores no PyPI token, and PyPI receives an attestation for each file.

1. Set `version` in `pyproject.toml`, run `uv lock`, and give the version's section in `CHANGELOG.md` its final heading. Merge that through a pull request.
2. Rehearse: run the "Publish to TestPyPI (rehearsal)" workflow on `master`, from the Actions tab or from the command line. A manual run takes a branch or a tag, not a commit, so read the commit it built from the run afterwards:

   ```bash
   gh workflow run publish-testpypi.yml --ref master
   gh run list --workflow publish-testpypi.yml --limit 1   # shows the run's id
   gh run view <run-id> --json headSha --jq .headSha       # the commit that was rehearsed
   ```

   It is a real upload to TestPyPI. TestPyPI keeps the first files it receives for a version, so a later run with a different build of the same version fails at the upload.
3. Publish a GitHub Release whose tag is `v` followed by the version, on the commit that was rehearsed. Pass the full SHA from step 2, not `master`, so that a later merge cannot slip into the release:

   ```bash
   gh release create v0.1.0 --target <full-sha> --generate-notes
   ```

4. Approve the deployment to the `pypi` environment when the run asks for it.

Publishing the release starts [`publish.yml`](https://github.com/lcjanke2020/py-debug-mcp/blob/master/.github/workflows/publish.yml). It fails before the upload if the tag does not match the version in `pyproject.toml`, or if lint, the type check, the tests or `check_dist.py` fail. A release marked as a pre-release on GitHub is not uploaded. Changing it to a full release later does not start the workflow either. To upload it, remove the release with `gh release delete v0.1.0` (the tag stays) and publish it again with `gh release create v0.1.0 --verify-tag --generate-notes`.

If the run fails before the upload, the version is still unused on PyPI:

- For a failure that has nothing to do with the code, run the failed jobs again: `gh run rerun <run-id> --failed`.
- For a wrong commit or a wrong version, remove the release and its tag with `gh release delete v0.1.0 --cleanup-tag`, correct the problem, and publish the release again.

If the upload stops part-way, for example after the wheel and before the sdist, run the failed job again in the same way. It uploads the files that the run already built, and PyPI accepts a file it already has when the content is identical.

Once a file is on PyPI, PyPI does not accept different content under that file name. A correction to a published version then needs a new version number.

#### One-time setup

By the maintainer, once per index:

- **Trusted publisher** on PyPI and on TestPyPI, with the values in the comment at the top of each workflow file. Each index matches the workflow by its file name, so renaming `publish.yml` or `publish-testpypi.yml` breaks publishing until the publisher entry is changed too.
- **GitHub environments** `pypi` and `testpypi` (Settings, Environments). Give `pypi` a required reviewer, and limit its deployments to tags that match `v*`; a rule for protected branches only would block every release, because a release runs on a tag. The index does not check which branch or tag a workflow runs on. Without these rules, anyone who can push a branch to the repository can publish from it. `testpypi` needs no reviewer.

## Demo

For a self-contained demo of an agent using `py-debug-mcp` to inspect runtime state that it cannot read from disk, see [`docs/mystery_number_demo.md`](https://github.com/lcjanke2020/py-debug-mcp/blob/master/docs/mystery_number_demo.md).

A plain non-Playwright smoke target also lives at [`src/py_debug_mcp/demo/demo_plain_script.py`](https://github.com/lcjanke2020/py-debug-mcp/blob/master/src/py_debug_mcp/demo/demo_plain_script.py).

## Security Considerations

### Trust Boundary

- By default, the MCP server binds to `127.0.0.1` (configurable via `--host`), and `debugpy`/DAP listeners always bind to `127.0.0.1` on an ephemeral port.
- **Localhost is not an authentication boundary.** `py-debug-mcp` does not implement authentication. Any local process or client that can reach the SSE endpoint can execute arbitrary Python code under the OS user account running `py-debug-mcp`.
- **Do not bind `--host` to a non-loopback interface** (such as `0.0.0.0`) or expose the port to a network without strong authentication and network isolation.
- The server cannot attach to an existing process. Each `create_session` call starts a new one. On POSIX, `Ctrl+C` (SIGINT) or SIGTERM stops active environment checks and ends the debug sessions the server manages. A server killed with SIGKILL cannot clean up.
- Windows ends the remaining processes in each session's Job Object when the server exits, even if it exits abruptly. Save your work and call `terminate_session` for each session before pressing `Ctrl+C` in the server terminal or stopping the scheduled task.

### High-Privilege Tools

| Tool | Risk | Why |
|---|---|---|
| `check_environment` | **Command execution** | Runs the selected interpreter and wrapper and may build project dependencies |
| `create_session` | **Arbitrary command/file execution** | Launches a Python script, module, or custom runner under `debugpy` |
| `evaluate_expression` | **Arbitrary code evaluation** | Evaluates any Python expression inside the active `debugpy` stack frame |
| `set_variable` | **Runtime state mutation** | Evaluates and assigns expressions in the debuggee's frame |

## Tested Platforms

- **Ubuntu Linux** (aarch64): confirmed working (on x86_64, GitHub Actions CI runs the test suite, including a smoke test against a real `debugpy` session)
- **Windows 11 x64** has initial support for local debugging with a project's `.venv` or an isolated uv environment. We tested breakpoints, inspection, reconnecting to a paused program, process tree cleanup and Task Scheduler startup after reboot and sign-in. Windows CI runs the full suite with platform-specific skips.
- **macOS** CI runs the saved breakpoint, project identity, launch probe, shutdown and output tests.

### Windows 11 limitations

- Prefer the default launch or set `python_executable` to the full path of a working `python.exe`. With `runner=[]`, PATH lookup can select a Store alias or a batch file. Avoid batch wrappers.
- Use the same local path and capitalization for the project and source files throughout a session. Different spellings or junctions can interfere with frame and breakpoint matching. Windows on ARM, network shares and extended-length paths are untested.
- Keep `%LOCALAPPDATA%\py-debug-mcp` private. The server does not check Windows access permissions before restoring saved breakpoints. If others can write there, use session-only breakpoints.

## License

MIT. See [`LICENSE`](https://github.com/lcjanke2020/py-debug-mcp/blob/master/LICENSE).
