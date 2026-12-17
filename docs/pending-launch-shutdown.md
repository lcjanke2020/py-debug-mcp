# Stopping the server during a launch

[Issue #9](https://github.com/lcjanke2020/py-debug-mcp/issues/9) exposed a gap
between starting a program and registering its debug session. A first
`uv run` can take a while to prepare an environment. A client could allow
120 seconds for that work, but shutdown waited only 45 seconds for the
session to appear. A runner that took 50 seconds could start Python after
the server had exited, leaving it waiting for a debugger.

## Four approaches

### A. Cancel the pending launch (chosen)

The worker that launched the program can already clean up a failed start.
Shutdown wakes workers waiting to connect. During debugger setup they check
for cancellation between short reads and writes, keeping each request's
original deadline. The manager uses the same lock for shutdown and registration.

- If registration wins, normal shutdown owns the session.
- If shutdown wins, the worker cleans up outside the lock and reports that
  the server is shutting down. Even a worker that finishes after the
  45-second fallback cannot publish a session.

Closing one client connection leaves the server and its launches alone.
Once the worker sends `configurationDone`, the target program can start
running during cancellation. On Linux and macOS, subprocesses it launches
can keep running and writing files after the server exits.

On these systems the server signals the process it started. A custom
runner must replace itself with Python (for example, `exec "$@"` in a shell
wrapper) or forward SIGTERM and wait for Python to exit. A wrapper that
only waits can leave Python running when the wrapper dies.

Before debugpy attaches, even a successful debugger disconnect cannot be
relied on to stop Python. If Python startup code ignores SIGTERM, a
forwarding wrapper or `uv` may still be waiting after the ten-second grace
period. The server can then kill only the process it started. Pass the
interpreter as `python_executable` without a wrapper in that case.

This also limits cleanup during environment preparation. Stopping `uv`
prevents it from launching the target, but a build hook it already started
can finish writing files after shutdown. A new launch could overlap that
work. Use a prepared virtual environment to avoid a build at launch.

On POSIX, debugpy starts a detached adapter. Both the launch worker and
Python connect to it. If shutdown stops Python before either has connected,
the worker makes one bounded connection and immediately closes it. This
lets the adapter exit without starting the target script.

Once the worker has connected, cleanup closes that connection. If the
worker already sent `attach` and the adapter is still waiting for Python
to connect, the adapter can keep listening until its own timeout expires.
Server shutdown does not wait for that timeout.

The server releases the port it selects before debugpy binds it. In the
rare case that two launches pick the same port, a worker can connect to
the other launch's adapter. Even the brief connection during POSIX
cleanup can interrupt that launch.

### B. Isolate selected custom runners

A private POSIX process group lets the server signal a wrapper and its
children together, even if the wrapper never forwards termination. This
could help a noninteractive workflow with a wrapper the user cannot change.
It would require a way to select those launches and a policy for a wrapper
that exits before its children.

The server has to choose the group when it starts the runner. That choice
affects successful launches too. In a Linux terminal test, a separate
background group stopped on `SIGTTIN` when it read from the terminal.
Starting a new session prevented opening `/dev/tty` at all.

### C. Isolate every launch and manage the group for its lifetime

This extends group cleanup to established sessions. It also changes
terminal signal delivery for every launch and requires coordinating status
checks, group termination and reaping the group leader. In an earlier
implementation, the first status check after a normal exit could kill a
background service and delay a zero-timeout poll by a second.

Whether an established session should own every background process on
POSIX is a separate policy choice. A child that leaves the group would
still be outside the guarantee.

### D. Wait for the longest connection timeout

This is simple and can work when the service manager allows enough time.
It allows a program to start during shutdown, and a shorter external stop
deadline can still kill the server before cleanup. A connection timeout
also says little about how long debugger setup will take once connected.

## Windows

The cancellation and registration rules in A apply on Windows too.
[Each launch starts in a Windows Job Object](../src/py_debug_mcp/windows_process.py).
The worker records child process handles before disconnecting the debugger,
stops the job, then checks that its members have exited. A local wrapper
can simply wait for Python when both belong to the job. If the server
exits abruptly, Windows closes its job handles and ends remaining members.

[Back to the decision record](../DECISIONS.md)
