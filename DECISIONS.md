# Design decisions

## 2026-12-29 · End a launch when its process exits before the program runs

The server chooses the debugger's port, releases it and gives the number
to debugpy. Another listener can take the port in between. The server
then connects to that listener, debugpy cannot listen, and the process
exits. The server used to wait 30 s for an answer and report a timeout.

debugpy holds the program until `configurationDone`, so an earlier exit
means that the launch has failed. The server checks the process during
every wait of the startup and reports the exit code with the end of the
output, as it did before the connection. The check stops when
`configurationDone` is sent, because a short program can end before the
reply is read. A runner that exits and leaves its program running fails
the launch, as it did before the connection.

This does not close the race for the port. If debugpy's own listener for
its adapter gets the port, the process keeps running and the launch
still times out. The error then says that the process runs.

## 2026-12-29 · Test Windows stops in a console of the server's own

The shutdown tests send Ctrl+C and Ctrl+Break to a real server on Windows.
Each test server gets a console without a window. A helper process joins
that console and generates the event there. No event enters the console
of the developer or of the CI runner. A new process group would be
simpler, but it ignores Ctrl+C.

Windows ends a session's programs whenever the server dies, so a program
that is gone does not show that the cleanup ran. The tests take exit
status 0 and the server's `Shutting down` log line as its own account,
and the debuggee records any event that reaches it. This ties the tests
to the wording of the server's log: that line must be there, and three
warnings must not be. Other tests provoke each warning, so a change of
its words fails a test. An environment check is the exception to the
line: the connection that closes can end the check before the cleanup
counts it, so its cases require only the exit status and a log without
the warnings. We did not add a completion message to the server for the
tests alone.

## 2026-12-19 · Keep saved function and exception breakpoints active from the first line

After configuration, debugpy 1.8 scans installed packages for its log.
It can call `parse` and catch exceptions hundreds of times. Before restoring
function names, a `raised` filter or an `always` type, use one frame-less DAP
evaluation to wrap that log call with `debugpy.trace_this_thread`. Installing
breakpoints first could stall the evaluation. Give the wrapper a code name
that no saved function name can match. Enable tracing just before disabling
it for the scan so pydevd has thread state even with no line breakpoints.

Waiting for a program breakpoint would miss earlier calls and exceptions.
A filename filter would hide real stops in the same libraries. We depend
on a private debugpy logging hook and skip tracing any code the scan calls.
If the hook is unavailable, keep the saved selection and allow startup
stops. Live edits take effect immediately and can still catch the scan.

## 2026-12-19 · Page stack traces without changing the current stop

Keep the first 20 frames for pause summaries. On the first default
lookup, continue registering deeper frames for clients that hold a
still-live caller's ID from a previous stop. This costs an extra
request for a deep stack. Each custom page registers its own frames
without discarding earlier pages. Require a positive count because
debugpy can ignore the starting offset when the count is zero.

## 2026-12-19 · Save built-in exception types and select application types live

debugpy 1.8.22 accepted a project exception before launch but missed
the raise. Restoring a type from `__main__` could even disconnect the
adapter. Apply saved built-ins before execution and reject an application
type while a save is selected. Callers must select application classes
again after their definitions run. This keeps a saved configuration from
claiming to restore a breakpoint that can silently disappear.

Even a live typo can disconnect debugpy and let a paused program run.
Check the whole selection with a frame-less DAP evaluation before sending
any names. This costs one request and requires an already loaded module.
The same check verifies saved built-ins against the target's Python version.
Wait for imports to finish because a paused import can hold the lock
debugpy needs. Look up classes in module dictionaries to avoid invoking
module-level `__getattr__`. Names exposed only through that hook are
unavailable for selection.

A type selection replaces the general filters. Reject two nonempty
selections because debugpy silently ignores general filters as soon as
it receives exception options.

## 2026-12-19 · Keep only the latest step targets for each paused thread

debugpy numbers targets from zero and replaces its choices on every
lookup for a thread, even if a client selects a different frame. Keep
the adapter's IDs so clients can use them directly. Reject an ID that
is missing from the latest list or whose thread has moved. A later
lookup can reuse a number for a different call, so clients sharing a
session must coordinate their selections.

## 2026-12-18 · Expand evaluation results through the existing variable references

Return the debugger's reference as `data.variables_reference`, matching the
`get_variables` argument. A second evaluation could repeat a side effect.
Track the value and its children for each paused thread that holds them.
This works across client reconnects and partial resumes. The debugger
can reuse a number at a later stop, so callers must refresh references
whenever the thread moves. Text-only watches
and internal evaluations never register a number that a client could
mistake for an earlier result.

Existing clients sometimes read Locals through its previous number when
the same frame stops again. For a known scope on a current frame, ask the
debugger to confirm the number before allowing that read. This can cost
one extra `scopes` request. Each thread loses its references when it moves.

A client can also inspect right after a step, before it collects the new
stop. The tools then read the stopped thread's stack once to learn which
frames are current. Refusing until `wait_for_stopped` would break clients
that step and read. Trusting an unknown frame would let debugpy invent
scopes for one that has returned.

`get_stack_trace` returns 20 frames. For a deeper stack the server reads
the rest with one more request, so a frame ID kept from an earlier stop
stays usable while its frame is live.

## 2026-12-18 · Keep evaluation-only references read-only

debugpy can turn an assignment into `items.pop()[0] = 99`, removing
another list and changing the wrong object. Reject writes if any paused
owner has only an evaluation path. debugpy keeps the path an object
already has when an evaluation returns it. Keep the object writable only
if that path is a variable name from Locals or Globals. An index such as
`items[0]` names the next element after `items.pop(0)`, so that result
becomes read-only in every paused thread until a listing gives it a new
path. Rejecting every
earlier path would be simpler, but a client would then list Locals again
after each evaluation. Listing children can also replace debugpy's
assignment path. Callers may need to list Locals again to restore a
writable name.

References listed before an evaluation keep their paths. We don't track
which containers an expression changed or which names it rebound. Callers
list them again before writing through their entries.

## 2026-12-18 · Which threads resumed

When a `continued` event omits `allThreadsContinued`, retire stops,
exception details and variable references for every thread. Only an
explicit `false` keeps the other threads' state. This follows the
[DAP event definition](https://github.com/microsoft/debug-adapter-protocol/blob/221bcb97ed3202abae2056dbc241e08ed02cb5c4/debugAdapterProtocol.json#L260-L263).
An adapter that omits the flag on a partial resume can lose access to
another pause. Assuming a partial resume instead could expose stale data.

For steps, use the existing two-second confirmation window to honor a
`continued` event before or after the reply. Without one, apply the
[DAP step default](https://github.com/microsoft/debug-adapter-protocol/blob/221bcb97ed3202abae2056dbc241e08ed02cb5c4/debugAdapterProtocol.json#L1745-L1749)
and retire all pre-step pauses unless single-thread stepping was requested.
Keep any new stop that arrived during the request.

debugpy can acknowledge a step on a thread blocked in `join()` while its
worker is still paused. Losing that pause can leave the join waiting
forever. For debugpy, use the state before the step to identify a paused
worker, including after a partial resume that cleared the current frame.
A delayed `pause` can name whichever thread suspended first. Keep the
worker resumable if no confirmation arrives and the only new stops are
`pause` notifications. We rely on a `continued` event or a stop with a
different reason to signal movement.

## 2026-12-18 · Request exception details only for a live exception stop

debugpy can return a placeholder traceback at an ordinary breakpoint.
We track each thread's exception pause until it resumes, exits or stops
for a new reason. A redundant `pause` can repeat the same stop without
moving the thread, so it preserves the exception. This lets a reconnected
client request details even after another thread stops. A client can
inspect only exceptions the server observed.

Keep the usual limit of 16 socket reads per poll around `exceptionInfo`.
The session lock prevents another client from resuming the thread during
the lookup. If the adapter queues a `continued` event behind a large
burst of output, we can still accept a stale reply. Draining without a
limit could stall the session, and rejecting every full poll could
discard valid replies.

The server fetches a traceback only on request. A long exception message
can appear in the description, message and traceback. Each text field
allows 32,000 characters including a truncation notice. For `stackTrace`
we keep both ends because debugpy prints causes first and the reported
exception last. A long trace can lose intermediate frames. Other long
fields keep the beginning.

## 2026-12-18 · Check message size before requesting exception details

debugpy 1.8.22 can stop answering requests when a reply exceeds its
16 MiB packet limit. It can include the same message three times, before
we get to truncate any fields. For debugpy, skip the request when the
stop description exceeds 5 MiB in ASCII-escaped JSON. Keep only a flag
per pause. This leaves space for frames and metadata, but it cannot
predict the size of chained causes or changes to the message.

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
