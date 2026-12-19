# py-debug-mcp Troubleshooting

General troubleshooting for the `py-debug-mcp` MCP debug server. For
platform-specific service issues, see
[launchd-service.md](launchd-service.md#troubleshooting) (macOS),
[systemd-service.md](systemd-service.md#troubleshooting) (Linux) or
[windows-service.md](windows-service.md#troubleshooting) (Windows).

## Port already in use

On Windows, run `Get-NetTCPConnection -State Listen -LocalPort 9718` in
PowerShell, substituting the configured port. Compare `OwningProcess` with
the PID in the [task log](windows-service.md#5-verify-the-listener-and-the-mcp-connection).
If another program owns the port, leave it running. For a registered
task, [rebuild the action with a free port](windows-service.md#change-the-port)
and update your MCP client with the new URL.

On **macOS and Linux**, look for a bind error in the server log. macOS
reports `[Errno 48]` and Linux reports `[Errno 98]`.

```text
ERROR:    [Errno 98] error while attempting to bind on address ('127.0.0.1', 9718): [errno 98] address already in use
```

```bash
# Find the process that listens on the port. Without -sTCP:LISTEN the
# list also holds every client that is connected to the server.
# On Linux without lsof: ss -Hltnp 'sport = :9718'
lsof -i tcp:9718 -sTCP:LISTEN
# Look at what that process is before you do anything to it
ps -o pid=,args= -p <PID>
# Stop it only if it is an old py-debug-mcp server. -INT is the signal
# of Ctrl+C; it also ends the programs of sessions that server has open.
kill -INT <PID>
# If another program owns the port, leave it and use a different port
py-debug-mcp --port 9800
```

> **On macOS with the Launch Agent:** If `launchctl list | grep py-debug-mcp`
> prints a PID, launchd runs the server (in the source-checkout variant
> the listener is a child of that PID). A kill does not free the port,
> because `KeepAlive` starts the server again within a second. Use that
> server, or stop it with `launchctl unload ...`.

> **After a systemd upgrade/restart:** Verify that the listener belongs
> to the service (`ps -o uunit= -p <PID>` prints `py-debug-mcp.service`).
> An old non-systemd process can keep the port
> and send the service into a restart loop. See
> [Upgrade the service](systemd-service.md#8-upgrade-the-service).

## Session creation fails

Common causes:

1. **`uv` not found**: A target without a local `.venv` uses `uv run --isolated`. Put `uv` on the service PATH or set `python_executable` to a prepared interpreter.
2. **Target file not found**: Set `cwd` and pass a `script`, `test_file`, or `primary_file` that resolves from that directory. Relative `env_file` paths also resolve against `cwd`. Absolute paths are safest when troubleshooting.
3. **Missing debugger**. Run `check_environment` with the same launch options. Local sessions use the server's debugger. To repair a missing server dependency, stop the server, reinstall it from the same source and restart it. For PyPI, use `uv tool install --reinstall py-debug-mcp`. For a Windows task, follow the [upgrade instructions](windows-service.md#6-stop-update-or-remove). For a custom runner, omit it or install debugpy with `uv pip install --python /path/to/python debugpy` in the wrapper's environment.
4. **Slow runner startup (`connect_timeout`)**: The default `connect_timeout` is 30 seconds. A first `uv run` that builds a virtualenv can take longer; check the debuggee stderr tail in the error message and retry with a larger `connect_timeout`.
5. **Blank string argument**: Empty or whitespace-only values for `test_file`, `primary_file`, `module`, `script`, `python_executable`, `cwd`, or `env_file` are rejected. Omit any optional argument you do not want to set.
6. **Target exits immediately**: Check `get_status` for `stdout` and `stderr` output.

### “Could not identify Python” on Windows

With `runner=[]`, the first match on PATH might be the App Installer
shortcut in `WindowsApps` or a batch file. The shortcut
[returns an error when given arguments](https://learn.microsoft.com/en-us/windows/dev-environment/python#frequently-asked-questions).
A batch wrapper can fail `check_environment` even with exit code 0.

Omit `runner` and use the project's `.venv` or isolated
uv environment. To select Python explicitly, pass the same absolute
`python_executable` (for example, `C:/work/example/.venv/Scripts/python.exe`)
to both `check_environment` and `create_session`.

## MCP config rejected by Copilot CLI

If Copilot CLI reports an `invalid_union` error while reading
`~/.copilot/mcp-config.json`, the `py-debug-mcp` entry is usually
missing the transport type.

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

Common clues in the error:

1. It says `command` and `args` are required.
2. It says `type` must be `"http"` or `"sse"`.
3. The config used a bare `"url"` entry without `"type": "sse"`.

## Breakpoints not firing

1. Check `data.results` from `create_session` or `add_breakpoints`:
   - `verified: false` means `debugpy` could not bind the breakpoint (for example, the file does not exist or could not be mapped).
   - Compare `bound_line` against the requested `line`: `debugpy` moves breakpoints on blank or comment lines to nearby executable code.
2. Verify `cwd` plus `script` / `test_file` / `primary_file` (and `file` for `add_breakpoints`) resolves to the exact file path `debugpy` reports in stack traces.
3. Confirm the target actually executes through that code path and is not inside a child process spawned via `subprocess` or `multiprocessing` (child processes run without the debugger).
4. If you set a **logpoint** (`log_messages` in `add_breakpoints`), remember logpoints do not pause execution. Read their output from `get_status` under `debugger_output`, not program `stdout`.

## Error serializing to JSON

A custom `__repr__` that returns a lone Unicode surrogate can cause a
`UnicodeEncodeError` while the server prepares the reply.

- For `evaluate_expression`, check for side effects before retrying. The
  expression may already have run.
- For `get_variables`, one such object can prevent the entire scope from
  displaying. Inspect individual values with simple expressions instead.
- For `wait_for_stopped`, a watch can trigger the error after the stop
  has been collected. Call `get_status` to inspect the pause without
  evaluating watches. Remove the offending watch before continuing.

## Resume, step, or goto rejected ("The program is not paused")

The error starts with `The program is not paused, so it cannot be
resumed, stepped or moved to another line.`

`continue_execution`, `step_over`, `step_in`, `step_out`, and `goto`
require a paused program. If `wait_for_stopped` returned `"timeout"`,
check `get_status` for a stop a client already collected. If the program
is running, wait again or call `pause`. Call `wait_for_stopped`
after each resume, step, or `goto` before issuing the next motion
command.

## Stale sessions

If only the MCP client disconnected, use `list_sessions` to find the
program and `get_status` to inspect it. A `"disconnected"` status means
the server lost its connection to debugpy. Reconnecting the MCP client
cannot restore that connection.

If a `debugpy` subprocess crashes or becomes unresponsive, call
`terminate_session` to clean up, then create a fresh session. On Windows,
if cleanup fails, retry `terminate_session` with the same session ID. You
can find it in `list_sessions` as `"disconnected"` even if the launcher
has exited.

If the server could not obtain the original list of Windows processes,
it still requests termination. A later empty list cannot confirm that
those processes have finished exiting. If the retry reports that it
cannot verify child exits, finish other sessions before restarting the
server. A restart ends all sessions.

## MCP tools fail after server restart

After the `py-debug-mcp` service restarts, MCP tool calls may fail.
The client receives a JSON-RPC error:

```text
{"jsonrpc":"2.0","id":7,"error":{"code":-32602,"message":"Invalid request parameters","data":""}}
```

The server log names the cause:

```text
Failed to validate request: Received request before initialization was complete
```

**Cause:** Some MCP clients (including Copilot CLI) reconnect the SSE
transport automatically but do **not** re-send the MCP `initialize`
handshake to the new server process.

**Fix:** Restart your MCP client (exit and relaunch). This forces a
fresh MCP handshake with the running server.

> **After an upgrade:** If this happens right after upgrading on Linux,
> first confirm the restarted service actually owns port 9718: take the
> listener PID from `ss -Hltnp 'sport = :9718'` and check that
> `ps -o uunit= -p <PID>` prints `py-debug-mcp.service`. If a rogue old
> process was still serving, you will need to restart your MCP client
> **again** after killing it. See
> [Upgrade the service](systemd-service.md#8-upgrade-the-service).

## Headed Playwright fails with "Missing X server" or "Authorization required"

When running a headed Playwright test through `py-debug-mcp` on Linux
and Chromium errors with:

```text
Missing X server or $DISPLAY
Authorization required, but no authorization protocol specified
```

the debuggee subprocess cannot reach (or authenticate against) the local
X server. This commonly happens when `py-debug-mcp` itself was launched
from a non-graphical context (SSH session, systemd user unit, `uv tool`
install, or an agent runtime), so `DISPLAY` and `XAUTHORITY` were never
inherited from a desktop session.

**Fix:** Pass both variables to the debuggee via `env_file=` (preferred
for shared or secret-bearing setups) or `env=` on `create_session`:

```python
create_session(
    module="pytest",
    primary_file="tests/test_login.py",
    args=["tests/test_login.py", "--headed"],
    breakpoint_lines=[49],
    env={
        "DISPLAY": ":0",
        "XAUTHORITY": "/run/user/1000/.mutter-Xwaylandauth.XXXXXX",
    },
)
```

To find the right `XAUTHORITY` cookie file on Linux:

```bash
find /run/user/$(id -u)/ -name '*auth*' 2>/dev/null
# Verify it works:
DISPLAY=:0 XAUTHORITY=/path/to/cookie xdpyinfo | head -3
```

**Common gotchas:**

- `DISPLAY=:0` alone is **not** enough: Mutter/Xwayland requires the auth cookie too. "Missing X server" appears when `DISPLAY` is unset; "Authorization required" appears when `DISPLAY` is set but `XAUTHORITY` is missing.
- **Headless is the default for most Playwright suites.** Only set up X-forwarding when you specifically need to see the browser. If you just want page state, run headless and call `get_page_state(frame_id=primary_frame_id)`.
- **Some shells (such as Nushell) may strip `DISPLAY`** when launching a background service, leaving the server environment empty even during a desktop login. Use `bash` or `zsh` to launch the server, or pass `DISPLAY` / `XAUTHORITY` explicitly per session.

## Headless Playwright on a server with no display

If you do not need to watch the browser, run your test suite headless
(most Playwright pytest setups default to headless unless `--headed` is
passed; check your project's `conftest.py` for the right flag). Running
headless sidesteps X server and `XAUTHORITY` plumbing completely.

When invoking pytest, prefer `module="pytest"` with `args=[...]` over
the deprecated `pytest_args=` shorthand.

## Full cleanup

On Windows, use `list_sessions(include_exited=True)` and call
`terminate_session` for each session you want to remove. Ending a session
also ends its local child processes and releases the project's working
directory. If cleanup fails, [retry with the same session ID](#stale-sessions).
Before stopping the server, check with anyone else using it. Press `Ctrl+C`
in its terminal or [stop the scheduled task](windows-service.md#6-stop-update-or-remove)
and check that the listener is gone. Avoid stopping all Python processes
by name.

### macOS and Linux

Work through these steps in order. Each one is needed only when the one
before it was not possible or left something behind.

1. **End the sessions.** Call `terminate_session` for every active
   session. This ends each program under debug.
2. **Stop the server.** If a service manager runs it, use
   `launchctl unload ...` or `systemctl --user stop py-debug-mcp.service`;
   a killed service process starts again. For a server started by hand,
   press `Ctrl+C` in its terminal. That is the safe way, because it
   cannot reach another program. Without the terminal, find the
   listener on the port that the server was started with, check that it
   is the server, and only then signal it:

   ```bash
   # Set PORT to the port of the server. 9718 is the default; a server
   # started with --port or PY_DEBUG_MCP_PORT listens elsewhere, and
   # another program may then own 9718.
   # -sTCP:LISTEN selects the listener alone. Without it the list also
   # holds every client connected to the port, which includes the agent
   # that runs this command. On Linux without lsof, take the PID from:
   # ss -Hltnp "sport = :$PORT"
   PORT=9718
   PID="$(lsof -ti tcp:$PORT -sTCP:LISTEN)"
   if [ -n "$PID" ]; then ps -o pid=,args= -p $PID; fi
   ```

   If the printed command is `py-debug-mcp` (or `python` running it),
   stop it. If it is anything else, do not signal it.

   ```bash
   kill -INT <PID>
   ```

   `kill -INT` is the same signal as `Ctrl+C`. A plain `kill` (SIGTERM)
   works as well from 0.1.1 on. In 0.1.0 it stops the server and leaves
   the programs of open sessions running.
3. **Look for orphaned debug processes.** Do this also after a forced
   stop (`kill -9`, or a service manager that killed the server when
   its stop timeout ran out): the server logs nothing then, and the
   programs under debug are left running. List them first:

   ```bash
   ps ax -o pid=,command= | grep "[d]ebugpy"
   ```

   The brackets keep the command from listing itself. Each session
   shows two processes: the launched program, and the adapter that
   `debugpy` starts for it (`.../debugpy/adapter ...`). With the automatic
   `uv run --isolated` runner there are three, and the `uv` wrapper comes
   first. Killing the wrapper or the launched program ends the rest.

   A program that `py-debug-mcp` launched has
   `.../debugpy --listen 127.0.0.1:<port> --wait-for-client --configure-subProcess False`
   (or `-m debugpy` in place of the package path with a custom runner)
   in its command line, followed by the script or module of the
   session. That alone does not prove where it came from: an IDE or a
   person can start `debugpy` in the same way. Kill a process only when
   its target is one that you debugged through `py-debug-mcp`, or when
   you noted its PID before the server stopped. If you are not sure,
   leave it running.

   ```bash
   kill <PID>
   ```

> **Caution:** Do not pipe a search for `debugpy` straight into `kill`.
> The search also matches debug sessions that an IDE started, and a
> pattern without the brackets matches the shell that runs the command.
