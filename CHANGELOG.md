# Changelog

This file records changes to what the `py-debug-mcp` tools accept and return. Clients and evaluation harnesses written against an earlier tool contract can use it to see what they have to update.

Entries marked **Breaking** need a change in such a client. Entries marked **Additive** do not.

## Unreleased

- **Fixed.** `create_session` fails at once when the launched process exits after the server has connected and before the program runs. The error gives the exit code and the end of the process's output, as it already did for an exit before the connection. The server used to wait 30 seconds and return only `Timed out waiting for response to seq 1`.
- **Fixed.** When the debugger stops answering while a session starts and the process still runs, the `create_session` error says so, names the port and includes the end of the process's output.

## 0.1.5

### Breakpoints and exceptions

- **Additive.** `set_function_breakpoints(session_id, names)` replaces the session's function breakpoints. Pass `names=[]` to clear them without changing line breakpoints. `list_function_breakpoints` returns the latest results. Named configurations save `function_names`, and `create_session` returns fresh `function_results` on restore. Older servers can still read saves that use only the earlier features.
- **Additive.** `set_exception_breakpoints` accepts `filters=[]` with `exception_types`, a map from exception classes to break modes. Each successful call replaces the previous selection. Only built-in exceptions can be saved. Select application classes by a module-level name in a live session once the module and its parent packages have finished loading. If the server cannot verify a class in the target, it rejects the entire edit and keeps the previous selection.
- **Fixed.** Restored function breakpoints, `raised` and `always` exception types skip stops in debugpy 1.8's pre-launch package scan. Your program can still stop on its first line. When enabling these settings in a live session, wait for a program breakpoint first.

### Stepping and stack frames

- **Additive.** `get_step_in_targets(session_id, frame_id)` lists calls in `data.body.targets`. Pass an optional `target_id` to `step_in` to choose one. Use the latest list for the paused thread. Refresh it at every stop because IDs can be reused.
- **Additive.** `get_stack_trace` takes optional `start_frame` and `frame_count` arguments. The default remains the first 20 frames. Use any page's frame IDs at the same pause.

### Known limitations

- A lone Unicode surrogate in a custom `__repr__` can still cause a serialization error after an expression runs. Check for side effects before retrying. Use `get_status` to recover a pause if a watch causes this error.
- After changing a container, list its entries again before writing through an index. If a watch inspected an object that you later assigned to a variable, look up the variable in Locals or Globals first. A stale assignment path can change the wrong element.

## 0.1.4

### Breakpoints and exceptions

- **Additive.** `create_session`, `add_breakpoints` and `remove_breakpoints` include `breakpoint_id` in each result when available. Match it to `hit_breakpoint_ids` from `wait_for_stopped` or paused `get_status`. Zero is a valid breakpoint ID. Use `list_breakpoints(include_results=True)` to recover current IDs after reconnecting.
- **Additive.** On exception stops, `wait_for_stopped` and `get_status` include the debugger's `exception_text` (usually the type) and `exception_description` (usually the message) when supplied. Each field escapes lone surrogates and includes a truncation notice if it exceeds 2,000 characters.
- **Additive.** `get_exception_info(session_id, thread_id)` returns the adapter's `exceptionInfo` response in `data`. Read `data.body.exceptionId`, `breakMode` and the optional description and nested details, including `details.stackTrace`. Each text field allows 32,000 characters including any truncation notice. Long tracebacks keep both ends. The thread must still be paused on an exception.

### Inspecting values

- **Additive.** `evaluate_expression` keeps the `data.result` string and includes `data.type` and `data.variables_reference` when available. Pass a positive reference to `get_variables` to inspect children without evaluating the expression again. Zero means no children. References obtained only through evaluation are read-only, and their entries omit `evaluateName`. Watch results are unchanged.
- **Fixed.** `get_scopes` rejects expired frames and `get_variables` rejects unknown or expired references. Use a frame from the current pause or `get_stack_trace`.

### Known limitations

- Restoring the `raised` exception filter can cause repeated stops in Python startup code. Save the configuration without `raised`. At the first program breakpoint, call `deselect_breakpoint_config` before enabling `raised` so the filter stays out of the saved copy.
- A lone Unicode surrogate in a custom `__repr__` can prevent the server from returning a value. An expression may already have run when the client sees a serialization error. Check the program state before retrying. If a watch caused `wait_for_stopped` to fail this way, use `get_status` to recover the pause.
- After a container changes, `set_variable` can write to the wrong element through a stale index. List the container's entries again before writing. If a watch inspected an element that you later assigned to a variable, debugpy can reuse the watch's path for the assignment result. List the new variable through Locals or Globals first.

## 0.1.3

### Windows 11 x64

- **Initial support.** Debug local projects with a project `.venv` or an isolated uv environment. Start the server in a terminal or [at sign-in with Task Scheduler](skills/py-debug-mcp/references/windows-service.md). See [Windows 11 limitations](README.md#windows-11-limitations).
- **Shutdown.** Ctrl+C and Ctrl+Break in the server console cancel pending launches and end open sessions. If the server exits abruptly, Windows ends the processes in each session's Job Object.
- **Changed.** `terminate_session` now ends the entire local process tree on Windows, including children of a program that has exited. Start long-lived services separately. A failed cleanup leaves the session available for another attempt. Environment checks also clean up their descendants.
- **Changed.** On Windows the server connects the program's standard input to `NUL`, so reads return EOF. Console programs start without a console window and do not receive Ctrl+C directly from the server's terminal. POSIX launches still inherit standard input.
- **Fixed.** On Windows, `env` overrides `env_file` and both override inherited values even when variable names differ in case. With `runner=[]`, a `Path` override now takes precedence over an inherited `PATH` when locating Python. Empty variable names in `env` are rejected.

### Debugger tools

- **Fixed [#10](https://github.com/lcjanke2020/py-debug-mcp/issues/10).** `set_variable` rejects unknown frame variables and reports invalid value expressions. It evaluates the value once. Read `data.body.value` on success. Clients that inspect `data.command` will see `setExpression` for locals and globals and `setVariable` for nested containers. Refresh references at each stop.
- **Fixed [#12](https://github.com/lcjanke2020/py-debug-mcp/issues/12).** `goto` checks for unbound locals before moving the instruction pointer. If the program would treat Python's warning as an exception, the tool leaves it paused and explains how to proceed. If debugpy rejects a jump without a message, the error points to `get_status`.

### Server shutdown

- **Fixed [#9](https://github.com/lcjanke2020/py-debug-mcp/issues/9).** Stopping the server cancels pending launches, even with a long `connect_timeout`.
- **Breaking.** On Linux and macOS, a custom runner that only waits for Python can now leave it running if shutdown interrupts startup. Use `exec` to replace the runner with Python, or forward SIGTERM and wait for Python to exit. [Runner requirements and limits](docs/pending-launch-shutdown.md#four-approaches).
- **Dependency.** The server requires `mcp>=1.27,<2`. With 1.26, shutdown could stall while an environment check was running, even after the SSE stream closed.
- **Dependency.** The server excludes `sse-starlette` 3.0.x because connected streams could miss the shutdown signal and keep the server running.
- **Fixed [#8](https://github.com/lcjanke2020/py-debug-mcp/issues/8).** Stopping the server with an SSE client connected no longer sends a second empty HTTP response or logs the resulting ASGI traceback.

## 0.1.2

### Saved breakpoints

- **Fixed.** Breakpoint edits through symlinks now update the same live source, even in session-only runs. If `script` and `primary_file` point to the same file, breakpoint results keep the script path even after you clear and re-add lines.
- **Additive.** `deselect_breakpoint_config(session_id)` stops saving edits in the current session. Live breakpoints, filters and any saved copy stay in place. After deselecting, you can add breakpoints outside the project.
- **Additive.** `get_breakpoint_config(cwd, name)` returns the saved files, line options and exception filters without running them. If the project directory changed or cannot be identified, review these requests before passing `data.confirmation` as `breakpoint_confirmation` to `create_session`. A stale confirmation stops the launch.
- **Additive.** `save_breakpoint_config(session_id, name)` creates a named configuration for the session's explicit project `cwd` and saves subsequent breakpoint edits. `list_breakpoint_configs(cwd)` returns `data.names`. `delete_breakpoint_config(cwd, name)` removes the save while leaving live breakpoints in place.
- **Additive.** `create_session` accepts `breakpoint_config` with the same `cwd` and `breakpoint_lines=[]`. It restores requested lines, conditions, hit conditions, log messages and exception filters before execution. Check `data.results` for moved or unverified lines across files. The launch result and `list_sessions` include `breakpoint_config` when selected. Other launches stay session-only.

### Recovering a live session

- **Additive.** `list_sessions` returns live session IDs, target paths, module names, process IDs and execution states on this server. Pass `include_exited=True` to include ended sessions until you remove them with `terminate_session`.
- **Additive.** `get_status` now includes `data.status` and, while stopped, the reason, thread, location and frame IDs. A client can read the current pause before or after `wait_for_stopped` reports it. The wait tool still reports each stop only once.
- **Concurrent calls.** Other clients can inspect or interrupt a program while `wait_for_stopped` is pending. Cancelling the wait stops the server from polling for that caller. A wait that times out leaves later stops available to the next caller.

### Launching Python

- **Breaking for callers relying on automatic sync.** `create_session` reuses an existing project `.venv` as installed. Otherwise uv builds an isolated environment. Prepare the project's environment separately to update it, or pass the old `runner=["uv", "run", "--"]` explicitly.
- **Changed interpreter selection.** An explicit `python_executable` runs directly when no runner is supplied. With `runner=[]` and no interpreter, each PATH directory is checked for `python` and then `python3`. Local launches now exclude the server's virtual environment from the inherited PATH. If you relied on it, set `python_executable` explicitly.
- **Local launches use the server's debugpy.** Nonempty custom runners keep their previous `-m debugpy` invocation. A missing debugger now comes with a suggested fix.
- **Breaking for scripts that import from a separate working directory.** Local script launches now follow `python path/to/script.py` and put the script's directory on the import path. If your script also imports packages from `cwd`, use `module=` with `primary_file=` or include the working directory in `env={"PYTHONPATH": "/path/to/project"}`.
- **Additive.** `check_environment` reports the interpreter path, Python and debugger versions, and whether the server created a temporary environment. If a wrapper exits while a detached child keeps its output pipes open, the check reports a timeout after `connect_timeout`.

### Tool descriptions

- **Additive: `add_breakpoints` says what a hit condition means.** The description said "Stop after N hits". It now gives the forms that debugpy accepts: `"3"` stops on the third hit only, `">= 3"` on the third hit and on every later one, and `"% 3"` on every third hit. It also says that the count starts again whenever breakpoints of the same file are added or removed.
- **Additive: `set_exception_breakpoints` says that one exception can stop the program several times.** With the `raised` filter the program stops where the exception is raised, and again in each calling function that the exception reaches, at the line of the call.

### Demo

- The instructions at the top of `src/py_debug_mcp/demo/test_debugger_demo.py` are corrected in three places: `len(iteration_results)` is 9 at the conditional stop, not 10; the hit condition `"5"` stops on the fifth hit only, not on every fifth; and a caught exception stops the program a second time, in the caller.
- The examples of station 6 key the options of a line by its number, as the tool expects. They had the placeholder name in quotes, which the tool rejects.
- Station 3 steps into the helper before it sets the breakpoint there. A step that lands on a line with a breakpoint is reported as a breakpoint stop, so the old order did not show the step.
- The instructions now also list the `BP:STATION_3_CALL` marker, and say how to try `pause` and how to read the exception at an exception stop.

### Known limitations

- Stopping with an SSE client connected can log an ASGI traceback even though cleanup succeeds ([#8](https://github.com/lcjanke2020/py-debug-mcp/issues/8)).
- Shutdown waits at most 45 seconds for a session that is starting. A longer launch can leave its program running ([#9](https://github.com/lcjanke2020/py-debug-mcp/issues/9)).
- `set_variable` can report success when debugpy rejected the value expression. Read the returned value and verify the variable before continuing ([#10](https://github.com/lcjanke2020/py-debug-mcp/issues/10)).
- `goto` can end a program that treats warnings as errors when the paused function has local variables that are not assigned yet ([#12](https://github.com/lcjanke2020/py-debug-mcp/issues/12)).

These issues remain open for separate fixes; this release adds interpreter selection, session recovery and saved breakpoints.

## 0.1.1

### Server shutdown

- **Fix: SIGTERM ends the programs under debug.** When the server received SIGTERM while debug sessions were open, it exited and left their programs running. It now terminates every open session first, as it already did for `Ctrl+C` (SIGINT). The server still ends by the signal, so a service manager sees the same exit status as before. SIGTERM is what `kill <PID>`, `launchctl stop` and `systemctl stop` send.
- **Fix: a stop also ends a session that is still being created or terminated.** `create_session` launches the program before the session is registered, and `terminate_session` removes the session before it has ended the program. A SIGTERM in either time used to leave that program running. The server now waits for these calls before it terminates the sessions. The wait is limited to 45 seconds: a session that needs longer than that to start, for example with a large `connect_timeout` on a first `uv run`, is not terminated, and its program has to be ended by hand.
- **Fix: a further SIGTERM or `Ctrl+C` does not cut the cleanup short.** Once the server has begun to terminate its sessions, after SIGTERM or after `Ctrl+C`, it ignores further SIGTERM and SIGINT signals. A second `Ctrl+C` therefore no longer forces an immediate exit; `kill -9` still does, and leaves the programs running.
- **Additive: `create_session` fails once shutdown has begun.** The error says that the server is shutting down. Before, such a call could launch a program that nothing terminated.

The input and output schemas of the 27 tools are unchanged in this version.

### Documentation

- The Agent Skill under `skills/py-debug-mcp/`, with guides for running the server as a `launchd` or `systemd` service and for troubleshooting, is part of the source distribution from this version on.

## 0.1.0

### Names

- **Breaking: the project is named `py-debug-mcp`.** Three names follow from it:
  - the command that starts the server is `py-debug-mcp`;
  - the package to install is `py-debug-mcp`;
  - the Python import package is `py_debug_mcp`.

  Update the command in the configuration that starts the server, and any import of the package.
- **Breaking: the port is read from `PY_DEBUG_MCP_PORT`.** A variable with another name is ignored, so the server then listens on the default port 9718. `--port` works as before.
- **Breaking: the server reports its name as `py-debug-mcp`.** That is the server name in the result of MCP `initialize`, the client name sent to `debugpy`, and the prefix of the server's log lines. The description of `health_check` uses the same name.
- The names of the 27 tools did not change. A client chooses the key under which it registers the server; the example in `README.md` uses `py-debug-mcp`.

### `wait_for_stopped`

- **Breaking: `data` always has a `status`.** It is `"stopped"`, `"exited"` or `"timeout"`. Before, `data` was an object on a stop and `null` on a timeout. Check `data.status` where you tested `data` for `null`.
- **Breaking: `frame_id` is the frame where execution stopped.** Before, it was the frame in the session's primary file, even when execution had stopped in another file. That earlier value is now `primary_frame_id`. The two are equal whenever the stop is in the primary file, so a client that only stops there sees the same ids as before.
  - Use `frame_id` with `evaluate_expression`, `get_scopes` and `evaluate_watches` to look at the code that stopped.
  - Pass `primary_frame_id` to `get_page_state`.
- **Breaking: the end of the program is reported.** When the program has ended, the call returns `{"status": "exited", "return_code": N}` at once, and so does every later call. `return_code` is `null` if the process had not finished yet. Before, the call waited for its whole `timeout` and returned `null`.
- **Breaking: watches are evaluated in the stopped frame.** The `watches` in the result are evaluated in `frame_id`. Before, they were evaluated in the primary-file frame.
- **Additive: more fields on a stop.** `reason` (`breakpoint`, `step`, `exception`, `pause`, ...), `primary_frame_id`, `file`, `line` and `function`.
- **Fix: `timeout` is honored.** A wait on a quiet session used to return only at a multiple of 30 seconds. It now returns after `timeout` seconds.
- **Fix: a `timeout` of 0 is a poll.** It reports a stop or an exit that has already happened. Before, a wait with `timeout` 0 never looked at the connection, so it returned without a stop however long the program had been paused.
- **Breaking: a stop that was not collected is not reported later.** When the client sets the program running again (`continue_execution`, `step_over`, `step_in`, `step_out`) without first collecting a stop with `wait_for_stopped`, that stop is dropped. Before, the next wait returned the old stop as if it had just happened, and the wait after it returned the real one. A `goto` always left such a stop behind. Call `wait_for_stopped` once after each request that resumes the program; a client that sent several steps and then waited once for each will now get one stop. A request that `debugpy` rejects, for example a step for a thread that does not exist, drops nothing.

A stop now looks like this:

```json
{
  "ok": true,
  "data": {
    "status": "stopped",
    "reason": "breakpoint",
    "thread_id": 1,
    "frame_id": 22,
    "primary_frame_id": 3,
    "file": "/project/helper.py",
    "line": 2,
    "function": "score"
  }
}
```

### `continue_execution`, `step_over`, `step_in`, `step_out` and `goto`

- **Breaking: the program has to be paused.** While the program is running, or after it has ended, the call fails with an error that says so, and nothing is sent to `debugpy`. A stop that is still on its way counts: the call waits up to half a second for it, so steps sent one after the other still work. Before:
  - `debugpy` did not answer a `continue_execution` for a running program. The call failed after 30 seconds, and so did every later call on the session;
  - a step was accepted, and the program then ran past its breakpoints without reporting them;
  - a `goto` did not return until the program stopped or ended;
  - after the program had ended, `continue_execution` returned success.

  The usual cause is a `continue_execution` sent after `wait_for_stopped` returned `"timeout"`. Call `wait_for_stopped` again, or `pause`.

### `add_breakpoints` and `remove_breakpoints`

- **Additive: `data.results`.** One entry for each line of the file that was changed, with `debugpy`'s answer: `file`, `line` (as requested), `verified`, `bound_line` (where `debugpy` placed the breakpoint) and sometimes `message`. `debugpy` moves a breakpoint on a blank or comment line to code nearby, and does not verify a breakpoint in a file that does not exist. Before, neither was visible.
- `data.breakpoints` is unchanged: the requested lines of every file, keyed by absolute path.
- **Breaking, only for sessions created with `cwd`: a relative `file` is taken from the session's `cwd`.** Before, it was taken from the server's own working directory. The same holds for `goto_targets`. Absolute paths are not affected.
- **Fix: logpoint messages can be read.** They are in `debugger_output` of `get_status`. Before, no tool returned them.
- **Fix: a request that fails changes nothing.** When `debugpy` does not answer or rejects the request, the lines and the conditions the server remembers stay as they were. Before, the conditions and log messages of a failed request were kept and sent again with the next request.

### `create_session`

- **Additive: `data`.** The result now carries `data.breakpoints` and `data.results` for the breakpoints set at startup, in the same form as `add_breakpoints`. `ok` and `session_id` are unchanged.
- **Additive: `connect_timeout`.** Seconds to wait for `debugpy` to start listening. The default is 30. Before, the wait was fixed at about 9 seconds.
- **Breaking: a different error when `debugpy` does not start listening in time.** The error now names the time limit and `connect_timeout` and includes the end of the debuggee's stderr. Before, it was a bare `Connection refused`.
- **Breaking, only with `cwd`: a relative `env_file` is taken from the session's `cwd`.** Before, it was taken from the server's own working directory.
- **Breaking: blank strings are rejected.** An empty or whitespace-only `test_file`, `primary_file`, `module`, `script`, `python_executable`, `cwd` or `env_file` is an error that names the argument. Omit an argument you do not want to set. Before:
  - an empty `primary_file` or `test_file` resolved to the working directory itself;
  - an empty `module` given together with a `script` was launched as `-m ""`;
  - an empty `cwd` or `env_file` failed later with a file-not-found error that did not name the argument.
- **Fix: the program can start Python child processes.** A program that runs Python through `subprocess` or `multiprocessing` now runs to its end. Before, `debugpy` held each such child until a second debug client attached to it. None did, so the child never ran, the program waited for it, and the child outlived the session. Child processes run without the debugger.
- **Breaking: error messages were reworded.** The `test_file`/`pytest_args` form is called the pytest shorthand in messages and tool descriptions. Do not match on the text of error messages.

### `get_status`

- **Additive: `debugger_output`.** The last 2000 characters of what the debugger itself reported, when there is any. `debugpy` delivers logpoint messages this way and does not write them to the program's stdout. The field is returned while the program runs and after it has ended.
- **Fix: short output is reported.** After the program exits, `stdout` and `stderr` are present even when the program printed only a few bytes. Before, output arrived in blocks of 4096 bytes and the last partial block was never reported, so short output was missing entirely.
- The server keeps the last 64 KiB of each stream. `get_status` still returns the last 2000 characters of each.

### `get_page_state`

- No change to the result. Pass `primary_frame_id` from `wait_for_stopped`; see above.
- **Fix: Playwright timeouts are switched off for every page.** The server does this at each stop. Before, it did it once for a session, so only the page of the first test was covered.

### Server

- **Fix: `--port 0` is honored.** The server asks the operating system for a free port. Before, 0 fell back to the default port.
- **Fix: a session that fails to start leaves nothing behind.** The debuggee process is terminated and the DAP connection is closed when `create_session` fails.
- **Fix: debugger events do not accumulate.** The server keeps a bounded number of the events that no tool reads, and the last 64 KiB of debugger output. Before, every event was kept for the life of the session.
- The tool descriptions of `create_session`, `get_status`, `wait_for_stopped`, `get_page_state`, `continue_execution`, `step_over`, `step_in`, `step_out`, `add_breakpoints`, `remove_breakpoints`, `goto_targets` and `goto` were rewritten to describe the results above. An evaluation that depends on how an agent reads those descriptions should be rerun.
