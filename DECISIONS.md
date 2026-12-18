# Design decisions

## 2026-12-18 · Which threads resumed

When a `continued` event omits `allThreadsContinued`, retire stops,
exception details and variable references for every thread. Only an
explicit `false` keeps the other threads' state. This follows the
[DAP event definition](https://github.com/microsoft/debug-adapter-protocol/blob/221bcb97ed3202abae2056dbc241e08ed02cb5c4/debugAdapterProtocol.json#L260-L263).
An adapter that omits the flag on a partial resume can lose access to
another pause. Assuming a partial resume instead could expose stale data.

## 2026-12-18 · Request exception details only for a live exception stop

debugpy can return a placeholder traceback at an ordinary breakpoint.
We track each thread's exception pause until it resumes, exits or stops
again. This lets a reconnected client request details even after another
thread stops. A client can inspect only exceptions the server observed.

The server fetches a traceback only on request. A long exception message
can appear in the description, message and traceback. Each text field
allows 32,000 characters including a truncation notice. This gives traces
more space than stop summaries, at the cost of losing the end of unusually
long fields.

## 2026-12-18 · Recover breakpoint IDs after a client reconnects

`list_breakpoints(include_results=True)` reads the last answers for each
file from the live session. Asking debugpy to set the breakpoints again
can change their IDs and reset hit counts. Keeping the answers costs
memory proportional to the number of breakpoints. An edit replaces that
file's answers, so a client that needs to interpret an earlier stop
must keep the results that were current when it happened.

## 2026-12-16 · Cancel pending launches when the server stops

A launch worker owns its program until registration. If shutdown wins that
race, the worker stops the launch and the session never becomes visible.
This lets a slow environment setup have a long connection timeout without
making the server wait that long to exit.

We kept the existing process groups on Linux and macOS so programs retain
terminal access and a status check cannot kill a background process.
Custom runners there must use `exec` or forward SIGTERM and wait for Python.
Windows keeps its existing Job Object for each launch.

[Compare the four approaches](docs/pending-launch-shutdown.md) · [Issue #9](https://github.com/lcjanke2020/py-debug-mcp/issues/9)
