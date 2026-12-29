"""Debug session lifecycle management for the py-debug-mcp server.

Each DebugSession wraps a debugpy subprocess and its DAP connection,
providing a high-level API for breakpoint control, page inspection,
and expression evaluation.  The SessionManager coordinates sessions
and handles dynamic port allocation so multiple sessions can coexist.
"""

import logging
import os
import socket
import subprocess
import sys
import threading
import time
from contextlib import suppress
from typing import Any, TYPE_CHECKING

from dotenv import dotenv_values

from py_debug_mcp.dap_client import DAPClient, DEFAULT_FRAME_COUNT, EVALUATOR, RESUME_CONFIRM_WAIT
from py_debug_mcp.launch_config import LaunchConfig, resolve_launch_path
from py_debug_mcp.launch_environment import LaunchEnvironment, LaunchProcess, cleanup_after_error, merge_environment
from py_debug_mcp.page_inspector import PageInspector
from py_debug_mcp.process_output import OutputTail, start_pipe_drain
from py_debug_mcp.server.breakpoint_store import BreakpointConfig, check_saved_exception_types, validate_function_names
from py_debug_mcp.server.project_identity import directory_id


if TYPE_CHECKING:
    from collections.abc import Callable
    from typing import Literal

    from py_debug_mcp.dap_client import ExceptionTypes
    from py_debug_mcp.server.project_identity import DirectoryIdentity

logger = logging.getLogger(__name__)

# How long `create_session` waits for debugpy to start listening unless
# the caller says otherwise, and how often it retries in that time.  A
# runner can need a while before it starts Python at all: a first `uv run`
# builds the environment.
DEFAULT_CONNECT_TIMEOUT = 30.0
# Backstop for a stuck worker. Launches don't have to finish connecting
# before shutdown can stop their programs.
SHUTDOWN_WAIT = 45.0
_CONNECT_RETRY_INTERVAL = 0.25
# After debugpy reports the end of the program, how long to wait for the
# process itself to finish so that its exit code can be reported.
EXIT_CODE_WAIT = 5.0
# DAP events that end a wait for the debuggee to stop.  debugpy sends
# `terminated` when the program ends.
_STOP_EVENT = "stopped"
_END_EVENTS = ("terminated", "exited")
# Maximum characters per exception field, including any truncation notice.
_EXCEPTION_SUMMARY_LIMIT = 2000
# The caller explicitly requested a traceback. Allow more room per field
# while bounding repeated copies of the exception message in debugpy's reply.
_EXCEPTION_INFO_LIMIT = 32_000
# debugpy sends this event after it has set the program running again.
_RESUMED_EVENT = "continued"
# Sleep outside the DAP lock between checks so a second client can inspect
# the session or interrupt the program during a long wait.
_STOP_POLL_INTERVAL = 0.05
# How long a request that needs a paused program waits for a stop that is
# still on its way before it concludes that the program is not paused.  The
# stop of a step over an ordinary line arrives within milliseconds.
PAUSE_SETTLE_WAIT = 0.5
NOT_PAUSED = (
    "The program is not paused, so it cannot be resumed, stepped or moved to another line. "
    "It is running or has ended: call wait_for_stopped to find out, or pause to interrupt a running thread."
)


# Inspect the selected frame in a separate namespace. A global of the
# same name must not mask an unassigned local in debugpy's merged locals.
_GOTO_CHECK = """
import inspect, sys, warnings

def warning_line():
    # The relevant line varies with the debugpy version. Use the running
    # code, even if the debugger's source is unavailable.
    import dis, pydevd
    for op in dis.get_instructions(pydevd.PyDB.set_next_statement):
        if op.opname == "STORE_ATTR" and op.argval == "f_lineno":
            return op.positions.lineno

def unsafe():
    if sys.version_info < (3, 12):
        return False
    code = frame.f_code
    # A captured parameter has a cell even after its value is deleted.
    slots = set(code.co_varnames).difference(code.co_cellvars)
    if code.co_flags & inspect.CO_OPTIMIZED:
        missing = len(slots.difference(frame.f_locals))
        return missing > 0 and warning_is_error(missing)
    # At module and class scope an inlined comprehension uses fast slots
    # separate from the namespace. A name in that namespace tells us
    # nothing about its slot. Check each possible positive warning count.
    return any(warning_is_error(n) is not False for n in range(1, len(slots) + 1))

def warning_is_error(missing):
    # Python warns at the assignment to f_lineno in pydevd. Respect
    # filter order without emitting a warning or changing the filters.
    text = f"assigning None to {missing} unbound local" + ("s" if missing != 1 else "")
    # With context-aware warnings (3.14+), e.g. in pytest's
    # catch_warnings block, warnings.filters is only the global list.
    filters = warnings._get_filters() if hasattr(warnings, "_get_filters") else warnings.filters
    line = None
    for action, message, category, module, number in filters:
        if not issubclass(RuntimeWarning, category):
            continue
        if message and not message.match(text):
            continue
        if module and not module.match("pydevd"):
            continue
        if number:
            line = line or warning_line()
            if line is None:
                return None
            if number != line:
                continue
        return action == "error"
    return warnings.defaultaction == "error"

blocked = unsafe()
"""


def _check_goto(dap: DAPClient, thread_id: int) -> None:
    """Avoid a debugpy jump that would raise in the paused program."""
    frames = dap.stack_trace(thread_id)["body"]["stackFrames"]
    if not frames:
        raise RuntimeError("goto: the thread has no paused frame")
    top = frames[0]
    probe = (
        f"(lambda ns: (ns['__builtins__']['exec']({_GOTO_CHECK!r}, ns), ns['blocked'])[1])"
        f"((lambda p: {{'frame': p.f_locals['frame'], '__builtins__': p.f_builtins}})({EVALUATOR}))"
    )
    blocked = dap.evaluate(probe, top["id"], track_reference=False)["body"]["result"]
    if blocked == "True":
        raise RuntimeError(
            "goto: the program treats RuntimeWarning as an error. Jumping with unbound locals could end it. "
            "The thread is still paused. Step through this code instead.",
        )
    if blocked != "False":
        raise RuntimeError("goto: could not check the paused frame for unbound locals. The jump was not sent.")


def _find_free_port() -> int:
    """Ask the OS for a free TCP port on localhost."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _exception_fragment(value: str, limit: int, *, tail: bool = False) -> str:
    """Escape the longest prefix or suffix that fits, without copying a huge message."""
    part = value[-limit:] if tail else value[:limit]
    text = part.encode("utf-8", "backslashreplace").decode("utf-8")
    if len(text) <= limit:
        return text
    # Count from the source so generated \uXXXX escapes stay whole and
    # literal backslashes in the message are left alone.
    used = 0
    for char in reversed(part) if tail else part:
        width = 6 if "\ud800" <= char <= "\udfff" else 1
        if used + width > limit:
            break
        used += width
    return text[len(text) - used :] if tail else text[:used]


def _exception_text(value: str, limit: int = _EXCEPTION_SUMMARY_LIMIT, *, traceback: bool = False) -> str:
    """Keep the start of long messages and both ends of long tracebacks."""
    if len(value) <= limit:
        text = value.encode("utf-8", "backslashreplace").decode("utf-8")
        if len(text) <= limit:
            return text
    if traceback:
        # debugpy prints chained causes first and the reported exception last.
        notice = f"\n… [middle omitted from {len(value)} characters] …\n"
        room = limit - len(notice)
        return _exception_fragment(value, room // 2) + notice + _exception_fragment(value, room - room // 2, tail=True)
    notice = f"… [truncated from {len(value)} characters]"
    return _exception_fragment(value, limit - len(notice)) + notice


def _format_exception_info(value: Any, *, field: str = "") -> Any:
    """Preserve the DAP response shape, including nested innerException lists."""
    if isinstance(value, str):
        return _exception_text(value, _EXCEPTION_INFO_LIMIT, traceback=field == "stackTrace")
    if isinstance(value, dict):
        return {key: _format_exception_info(item, field=key) for key, item in value.items()}
    if isinstance(value, list):
        return [_format_exception_info(item) for item in value]
    return value


def _binding(answer: dict[str, Any]) -> dict[str, Any]:
    result: dict[str, Any] = {"verified": bool(answer.get("verified", False))}
    if answer.get("id") is not None:
        result["breakpoint_id"] = answer["id"]
    if answer.get("message"):
        result["message"] = answer["message"]
    return result


def _breakpoint_results(file_path: str, lines: list[int], response: dict[str, Any]) -> list[dict[str, Any]]:
    """Pair each requested breakpoint line with debugpy's answer for it.

    debugpy answers a setBreakpoints request with one entry per requested
    line, in request order.  It may bind a breakpoint to another line
    (a blank line moves to code nearby) or refuse to verify it (the file
    does not exist); the caller cannot know either without the answer.

    Each result has ``file``, ``line`` (as requested), ``verified``,
    ``bound_line`` (where debugpy placed it) and, when supplied,
    ``breakpoint_id`` and ``message``.
    """
    answers = response.get("body", {}).get("breakpoints", [])
    results: list[dict[str, Any]] = []
    for index, line in enumerate(lines):
        answer = answers[index] if index < len(answers) else {}
        result: dict[str, Any] = {
            "file": file_path,
            "line": line,
            **_binding(answer),
            "bound_line": answer.get("line"),
        }
        results.append(result)
    return results


class DebugSession:
    """An active debug session with a debugpy process."""

    def __init__(
        self,
        config: LaunchConfig,
        breakpoint_lines: list[int],
        connect_timeout: float = DEFAULT_CONNECT_TIMEOUT,
        breakpoint_config: str | None = None,
        breakpoint_confirmation: str | None = None,
        shutdown: threading.Event | None = None,
    ) -> None:
        if connect_timeout <= 0:
            raise ValueError("create_session: `connect_timeout` must be greater than 0")
        self.session_id: str = os.urandom(4).hex()
        self._config = config
        self._cwd = os.path.abspath(config.cwd or os.curdir)
        # Remember the original directory even if a link is repointed before
        # the first save. Let the launcher diagnose an invalid cwd as usual.
        self._launch_directory: DirectoryIdentity | None = None
        if config.cwd:
            with suppress(OSError):
                self._launch_directory = directory_id(config.cwd)
        self._connect_timeout = connect_timeout
        self._shutdown = shutdown or threading.Event()
        # *test_file* holds the session's *primary file*; the attribute
        # is named after the pytest shorthand.  In script mode this is
        # the script itself; in module mode it is the source file the
        # user designated when creating the session (e.g. the test file
        # for `python -m pytest`).
        assert config.primary_file is not None  # Guaranteed by LaunchConfig validation/normalization.
        self.test_file = config.primary_file
        self._breakpoints_by_file: dict[str, list[int]] = {}
        # Keep adapter IDs in the live answers, separate from saved requests.
        self._results_by_file: dict[str, list[dict[str, Any]]] = {}
        self._startup_breakpoint_results: list[dict[str, Any]] = []
        self._startup_function_results: list[dict[str, Any]] = []
        self._function_names: list[str] = []
        self._function_results: list[dict[str, Any]] = []

        self.proc: LaunchProcess | None = None
        self.dap: DAPClient | None = None
        self._inspector: PageInspector | None = None
        self.stdout_buf = OutputTail()
        self.stderr_buf = OutputTail()
        self._dap_port: int | None = None
        # Serializes all DAP socket I/O to prevent concurrent calls from
        # interleaving TCP reads/writes on the same connection.
        self._dap_lock = threading.Lock()
        # Per-file, per-line breakpoint options (condition, hitCondition, logMessage)
        self._options_by_file: dict[str, dict[int, dict[str, str]]] = {}
        self._exception_filters: list[str] | None = None
        self._exception_types: ExceptionTypes = {}
        self._selection: BreakpointConfig | None = None
        if breakpoint_confirmation is not None and breakpoint_config is None:
            raise ValueError("breakpoint_confirmation requires a breakpoint_config")
        if breakpoint_config is not None:
            _reject_blank_arguments({"breakpoint_config": breakpoint_config})
            if breakpoint_lines:
                raise ValueError("Use breakpoint_lines=[] when restoring a breakpoint_config")
            self._selection = self._config_for_project(breakpoint_config)
            saved = self._selection.load(
                primary_file=self.test_file,
                script=config.script,
                confirmation=breakpoint_confirmation,
            )
            self._breakpoints_by_file = saved.lines
            self._options_by_file = saved.options
            self._exception_filters = saved.exception_filters
            self._exception_types = saved.exception_types
            self._function_names = saved.function_names
        else:
            self._breakpoints_by_file[self._breakpoint_file(None)] = list(breakpoint_lines)
        # The startup answer must stay stable if a second client edits the session.
        self._startup_lines = self._breakpoints_by_file.copy()
        self._startup_config = breakpoint_config
        # Readers can inspect lines and their matching answers together
        # without waiting behind a DAP request.
        self._breakpoint_table_lock = threading.Lock()
        # Watch expressions list
        self._watch_expressions: list[str] = []
        # Set once debugpy has reported the end of the program, so later
        # waits answer at once instead of listening for a stop that
        # cannot come.
        self._ended = False
        self._cleanup: Literal["stopping", "failed"] | None = None

        try:
            self._launch()
            self._connect_dap()
            self._setup_dap()
        except BaseException as error:
            self.abort_startup(error)
            raise

    def abort_startup(self, error: BaseException) -> None:
        """The launch worker owns cleanup until the manager accepts the session."""
        unconnected = self.dap is not None and self.dap.sock is None
        if self.dap is not None and self._shutdown.is_set():
            # Setup can finish before registration notices shutdown.
            # Give disconnect the same bounded wait in that case.
            self.dap.startup_cancel = self._shutdown
        cleanup_after_error(error, self.terminate)
        if sys.platform == "win32" and self.proc is not None:
            cleanup_after_error(error, self.proc.close_job)
        elif unconnected and self._shutdown.is_set() and self._dap_port is not None:
            # On POSIX debugpy detaches its adapter. If we stopped Python
            # before it connected back, the adapter can still be waiting
            # for its first connection. An immediate EOF lets it exit.
            with suppress(OSError):
                socket.create_connection(("127.0.0.1", self._dap_port), timeout=_CONNECT_RETRY_INTERVAL).close()

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _require_dap(self) -> DAPClient:
        """Return the DAP client, raising if not connected."""
        if self.dap is None:
            raise RuntimeError("DAP client not connected")
        return self.dap

    def _resolve_file(self, file: str | None) -> str:
        """Return the absolute path of a breakpoint or goto *file*.

        No file means the session's primary file.  A relative path is
        taken from the session's working directory, as `script` and
        `primary_file` are, so it names the file the debuggee loads.
        """
        if not file:
            return self.test_file
        return resolve_launch_path(file, self._config.cwd)

    def _require_inspector(self) -> PageInspector:
        """Return the page inspector, raising if not initialized."""
        if self._inspector is None:
            raise RuntimeError("Page inspector not initialized")
        return self._inspector

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def _launch(self) -> None:
        """Launch the program under debugpy, waiting for DAP client connection."""
        self._dap_port = _find_free_port()
        command = self._config.build_argv(dap_host="127.0.0.1", dap_port=self._dap_port)
        self._check_shutdown()
        self.proc = self._config.start(command)
        if self.proc.stdout:
            self.stdout_buf = start_pipe_drain(self.proc.stdout)
        if self.proc.stderr:
            self.stderr_buf = start_pipe_drain(self.proc.stderr)

    def _check_shutdown(self) -> None:
        if self._shutdown.is_set():
            raise RuntimeError("create_session: the server is shutting down")

    def _connect_dap(self) -> None:
        """Connect to debugpy, retrying until it listens or the connect timeout passes."""
        if self._dap_port is None:
            raise RuntimeError("DAP port not allocated; call _launch() first")
        self.dap = DAPClient(port=self._dap_port)
        deadline = time.monotonic() + self._connect_timeout
        while True:
            self._check_shutdown()
            self._check_launched("debugpy accepted a connection")
            try:
                self.dap.connect(timeout=_CONNECT_RETRY_INTERVAL)
            except (ConnectionRefusedError, TimeoutError) as refused:
                if time.monotonic() >= deadline:
                    stderr = self.stderr_buf.text()
                    raise TimeoutError(
                        f"debugpy did not accept a connection on 127.0.0.1:{self._dap_port} within {self._connect_timeout:g} s; "
                        "the launched process is still running.  If the runner needs longer to start "
                        "(a first `uv run` builds the environment), pass a larger `connect_timeout`.\n"
                        f"{stderr[-2000:]}",
                    ) from refused
                self._shutdown.wait(_CONNECT_RETRY_INTERVAL)
            else:
                return

    def _check_launched(self, stage: str = "the debug session was ready") -> None:
        """Fail the launch when its process has exited, with the end of what it printed.

        debugpy holds the program until configurationDone.  Before that the
        process can only exit because the launch has failed.
        """
        if self.proc is None or self.proc.poll() is None:
            return
        # A fast import failure can exit before the drain thread runs.
        # A grandchild can hold the pipe open, so bound the wait.
        if self.proc.stderr:
            self.stderr_buf.drained.wait(timeout=_CONNECT_RETRY_INTERVAL)
        diagnostics = self.stderr_buf.text().strip()
        if not diagnostics and self.proc.stdout:
            self.stdout_buf.drained.wait(timeout=_CONNECT_RETRY_INTERVAL)
            diagnostics = self.stdout_buf.text().strip()
        detail = self._config.startup_error(diagnostics)
        raise RuntimeError(f"The launched process exited with code {self.proc.returncode} before {stage}.\n{detail}")

    def _setup_dap(self) -> None:
        """Initialize DAP, set breakpoints, and signal configuration done."""
        dap = self._require_dap()
        # Let the worker notice shutdown without closing the socket from
        # another thread. Windows must capture job members before disconnect.
        dap.startup_cancel = self._shutdown
        # Whatever accepted the connection may not answer.  A program that
        # could not start its debugger is gone long before a request times out.
        dap.startup_check = self._check_launched
        try:
            self._configure_dap(dap)
        except (TimeoutError, ConnectionError) as error:
            if self.proc is not None and isinstance(error, ConnectionError):
                # A closed connection can be the first sign of an exit.
                with suppress(subprocess.TimeoutExpired):
                    self.proc.wait(timeout=_CONNECT_RETRY_INTERVAL)
            self._check_launched()
            output = self.stderr_buf.text().strip() or self.stdout_buf.text().strip()
            raise type(error)(
                f"The debug session did not start: {error}. The server had connected to 127.0.0.1:{self._dap_port}, "
                f"and the launched process is still running.\n{output[-2000:]}".rstrip(),
            ) from error
        finally:
            dap.startup_check = None
        dap.startup_cancel = None
        self._inspector = PageInspector(dap)

    def _configure_dap(self, dap: DAPClient) -> None:
        dap.initialize()
        dap.begin_attach()
        # Both the runner and DAP requests can take time. Check the launch
        # sources even when only helpers or exception filters were saved.
        self._check_restore_paths()
        for file_path, lines in self._breakpoints_by_file.items():
            response = dap.set_breakpoints(file_path, lines, breakpoint_options=self._options_by_file.get(file_path) or None)
            results = _breakpoint_results(file_path, lines, response)
            self._results_by_file[file_path] = results
            self._startup_breakpoint_results.extend(results)
        # Install the hook once before either selection can stop the
        # evaluation itself and stall setup before configurationDone.
        if self._function_names or "raised" in (self._exception_filters or []) or "always" in self._exception_types.values():
            dap.quiet_debugpy_startup()
        if self._function_names:
            self._replace_functions(self._function_names)
        self._startup_function_results = self._function_results
        if self._exception_filters is not None:
            dap.set_exception_breakpoints(self._exception_filters, self._exception_types)
        self._check_restore_paths()
        self._check_shutdown()
        # From here the program runs.  A short one can end before the reply
        # to this request is read, and its launch has still succeeded.
        dap.startup_check = None
        dap.configuration_done()

    def _disconnect_dap(self) -> None:
        if self.dap is None:
            return
        with suppress(Exception):
            if sys.platform != "win32":
                self.dap.disconnect()
                return
            # Don't spend the job's exit deadline on a blocked write.
            # A concurrent reader can reset the socket timeout, so skip
            # the request entirely if the connection is already in use.
            if not self._dap_lock.acquire(blocking=False):
                self.dap.disconnect(notify=False)
                return
            try:
                self.dap.disconnect(timeout=0)
            finally:
                self._dap_lock.release()

    def terminate(self) -> None:
        """Terminate the debug session and clean up resources."""
        if sys.platform == "win32" and self.proc is not None:
            self._cleanup = "stopping"
            try:
                # Disconnect requests debuggee termination. Capture the
                # job first, while the children are still observable.
                try:
                    self.proc.prepare_stop()
                finally:
                    self._disconnect_dap()
                self.proc.terminate()
            except OSError:
                self._cleanup = "failed"
                raise
            self._ended = True
            self._cleanup = None
            return
        self._ended = True
        self._disconnect_dap()
        if self.proc:
            with suppress(Exception):
                self.proc.terminate()
                try:
                    self.proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    self.proc.kill()
                    self.proc.wait(timeout=5)

    # ------------------------------------------------------------------
    # DAP operations (exposed via MCP tools)
    # ------------------------------------------------------------------

    def wait_for_stopped(self, timeout: float = 60, *, cancel: threading.Event | None = None) -> dict[str, Any]:
        """Wait until the debuggee stops, its program ends, or *timeout* passes.

        The result always has a ``status``:

        - ``{"status": "stopped", "reason": ..., "thread_id": ...,
          "frame_id": ..., "primary_frame_id": ..., "file": ...,
          "line": ..., "function": ...}``.  ``frame_id`` is the frame
          where execution stopped and ``file``, ``line`` and ``function``
          describe it.  ``primary_frame_id`` is the frame to use for page
          inspection (see `_primary_frame_id`); the two are equal when
          the stop is in the primary file.  ``reason`` is debugpy's own:
          ``breakpoint``, ``step``, ``exception``, ``pause``...
          The event may also supply ``hit_breakpoint_ids`` or, for an
          exception, ``exception_text`` and ``exception_description``.
        - ``{"status": "exited", "return_code": ...}`` when the program
          has ended.  ``return_code`` is None if the process has not
          finished by the time this returns.
        - ``{"status": "timeout"}`` when the wait could not collect a stop
          or observe an exit in time, including when the connection was busy.

        On a stop this also disables Playwright timeouts, so that a
        paused session does not trip them.
        """
        deadline = time.monotonic() + timeout
        cancel = cancel or threading.Event()
        while not cancel.is_set():
            # A stack request can hold the connection until the next stop.
            # Count that time against this wait and check cancellation often.
            remaining = max(0.0, deadline - time.monotonic())
            if not self._dap_lock.acquire(timeout=min(remaining, _STOP_POLL_INTERVAL)):
                if time.monotonic() >= deadline:
                    break
                continue
            try:
                # A zero timeout gets one immediate poll. An expired wait
                # must leave later events for the next caller.
                if cancel.is_set() or (timeout > 0 and time.monotonic() >= deadline):
                    break
                stop = self._poll_stop()
            finally:
                self._dap_lock.release()
            if stop is not None:
                return stop
            if self._ended and self._cleanup is None:
                return {"status": "exited", "return_code": self._return_code_after_end()}
            remaining = deadline - time.monotonic()
            # Shorten the last few sleeps so even a short wait can poll
            # again before its deadline. Always sleep outside the lock.
            if remaining <= 0 or cancel.wait(min(remaining / 2, _STOP_POLL_INTERVAL)):
                break
        return {"status": "timeout"}

    def _poll_stop(self) -> dict[str, Any] | None:
        """Collect one pending stop under the DAP lock, without waiting for a new one."""
        if self._cleanup == "stopping":
            return None
        if self._cleanup == "failed":
            raise RuntimeError("Session cleanup failed. Retry terminate_session with the same ID.")
        if self._ended or (self.proc is not None and self.proc.poll() is not None):
            self._ended = True
            return None
        try:
            return self._poll_dap_stop()
        except OSError, RuntimeError:
            # A concurrent disconnect can close the socket (OSError) or
            # clear it before the read starts (RuntimeError).
            if self._cleanup is not None:
                return None
            if self.proc is None or self.proc.poll() is None:
                raise
            self._ended = True
            return None

    def _poll_dap_stop(self) -> dict[str, Any] | None:
        dap = self._require_dap()
        event = dap.wait_for_any_event((_STOP_EVENT, *_END_EVENTS), timeout=0)
        if dap.execution_state == "disconnected":
            raise ConnectionError("DAP connection closed")
        if dap.execution_state == "exited" or (event is not None and event["event"] in _END_EVENTS):
            self._ended = True
            return None
        if event is None:
            return None
        stop = self._describe_stop(event)
        inspector = self._require_inspector()
        if inspector.is_available(stop["primary_frame_id"]):
            inspector.disable_timeouts(stop["primary_frame_id"])
        return stop

    def _describe_stop(self, event: dict[str, Any]) -> dict[str, Any]:
        """Describe a pause without evaluating anything in the program."""
        dap = self._require_dap()
        body = event["body"]
        thread_id: int = body["threadId"]
        frames = dap.stack_trace(thread_id)["body"]["stackFrames"]
        top = frames[0]
        primary_frame_id = self._primary_frame_id(frames)

        stop: dict[str, Any] = {
            "status": "stopped",
            "reason": body.get("reason"),
            "thread_id": thread_id,
            "frame_id": int(top["id"]),
            "primary_frame_id": primary_frame_id,
            "file": top.get("source", {}).get("path"),
            "line": top.get("line"),
            "function": top.get("name"),
        }
        if isinstance(body.get("hitBreakpointIds"), list):
            stop["hit_breakpoint_ids"] = list(body["hitBreakpointIds"])
        if stop["reason"] == "exception":
            if isinstance(body.get("text"), str):
                stop["exception_text"] = _exception_text(body["text"])
            if isinstance(body.get("description"), str):
                stop["exception_description"] = _exception_text(body["description"])
        return stop

    def _return_code_after_end(self) -> int | None:
        """Return the exit code of the launched process once the program has ended.

        debugpy reports the end of the program a moment before the
        process is gone, so wait a short time for it.  None if it is
        still running after that.
        """
        if self.proc is None:
            return None
        try:
            return self.proc.wait(timeout=EXIT_CODE_WAIT)
        except subprocess.TimeoutExpired:
            return None

    def _primary_frame_id(self, frames: list[dict[str, Any]]) -> int:
        """Pick the primary user frame out of a stack trace.

        Prefers a frame from the *primary file* (test file or script);
        falls back to any tracked breakpoint file, then to the top of
        the stack.  In a Playwright test this is the frame that has the
        `page` object in scope even when execution has stopped in a
        helper or a library below it.
        """
        # First pass: prefer the primary file (absolute path match)
        for frame in frames:
            source = frame.get("source", {})
            source_path = source.get("path", "")
            if source_path and os.path.abspath(source_path) == self.test_file:
                return int(frame["id"])
        # Second pass: any file with tracked breakpoints
        tracked_files = set(self._breakpoints_by_file.keys())
        for frame in frames:
            source = frame.get("source", {})
            source_path = source.get("path", "")
            if source_path and os.path.abspath(source_path) in tracked_files:
                return int(frame["id"])
        return int(frames[0]["id"])

    def get_page_state(self, frame_id: int) -> dict[str, Any]:
        """Get current page state (URL, title, visible text).

        Returns ``{"available": False, "message": "..."}`` when the
        debuggee has no Playwright ``page`` object in scope (for example
        when debugging a non-test Python script).  When Playwright is
        present, returns the URL, title, and a snippet of visible text.
        """
        inspector = self._require_inspector()
        with self._dap_lock:
            return inspector.inspect(frame_id)

    def _resume(self, request: Callable[[DAPClient], dict[str, Any]], *, step: bool = False) -> dict[str, Any]:
        """Send a request that sets a paused program running again.

        The request is refused while the program is not paused; see
        `_require_paused`.

        A stop that the client never collected with `wait_for_stopped`
        describes a position the program is about to leave, so the next
        wait must not report it. The DAP client drops it on success,
        but keeps it when debugpy rejects the request. Wait for the
        confirmation so a subsequent request can see the next stop.
        """
        dap = self._require_dap()
        with self._dap_lock:
            self._require_paused(dap)
            # An earlier `continued` must not pass for the one this request causes.
            dap.discard_events(_RESUMED_EVENT)
            response = request(dap)
            # Steps already wait for the event to determine which threads resumed.
            if not step:
                with suppress(ConnectionError):
                    dap.wait_for_event(_RESUMED_EVENT, timeout=RESUME_CONFIRM_WAIT)
            return response

    @staticmethod
    def _require_paused(dap: DAPClient) -> None:
        """Raise unless debugpy has reported a stop that is still current.

        debugpy handles a request to resume, step or jump badly while the
        program runs.  It does not answer a `continue`, and it answers no
        later request on the connection either.  It accepts a step, and
        the program then runs past its breakpoints unreported.  It holds
        a `goto` until the program stops or ends.

        The stop of a step that has just been sent can still be on its
        way, so this waits a moment for it.
        """
        try:
            paused = dap.wait_until_paused(PAUSE_SETTLE_WAIT)
        except ConnectionError:
            # debugpy closes the connection when the program has ended.
            paused = False
        if not paused:
            raise RuntimeError(NOT_PAUSED)

    def continue_execution(self, thread_id: int) -> dict[str, Any]:
        """Continue test execution past the current breakpoint."""
        return self._resume(lambda dap: dap.continue_execution(thread_id))

    def step_over(self, thread_id: int) -> dict[str, Any]:
        """Step over the current line (DAP 'next')."""
        return self._resume(lambda dap: dap.step_over(thread_id), step=True)

    def get_step_in_targets(self, frame_id: int) -> dict[str, Any]:
        dap = self._require_dap()
        with self._dap_lock:
            self._require_paused(dap)
            dap.read_pending_stacks()
            return dap.step_in_targets(frame_id)

    def step_in(self, thread_id: int, target_id: int | None = None) -> dict[str, Any]:
        """Step into the next call or a specific call selected at this pause."""
        return self._resume(lambda dap: dap.step_in(thread_id, target_id), step=True)

    def step_out(self, thread_id: int) -> dict[str, Any]:
        """Step out of the current function."""
        return self._resume(lambda dap: dap.step_out(thread_id), step=True)

    def evaluate(self, expression: str, frame_id: int) -> str:
        """Keep the string interface used by watches and Python callers."""
        return self.evaluate_expression(expression, frame_id, include_metadata=False)["result"]

    def evaluate_expression(self, expression: str, frame_id: int, *, include_metadata: bool = True) -> dict[str, Any]:
        """Return the display text and optional metadata from a single evaluation."""
        dap = self._require_dap()
        with self._dap_lock:
            try:
                if include_metadata:
                    dap.read_pending_stacks()
                body = dap.evaluate(expression, frame_id, track_reference=include_metadata)["body"]
                data: dict[str, Any] = {"result": str(body["result"])}
            except (RuntimeError, ConnectionError, TimeoutError, KeyError) as e:
                return {"result": f"<error: {e}>"}
            if not include_metadata:
                return data
            if isinstance(body.get("type"), str):
                data["type"] = body["type"]
            reference = body.get("variablesReference")
            if type(reference) is int and reference >= 0:
                data["variables_reference"] = reference
            return data

    def get_threads(self) -> dict[str, Any]:
        """Get the list of active threads."""
        dap = self._require_dap()
        with self._dap_lock:
            return dap.threads()

    def get_stack_trace(self, thread_id: int, start_frame: int = 0, frame_count: int = DEFAULT_FRAME_COUNT) -> dict[str, Any]:
        """Get one page of the current stack without changing the pause summary."""
        dap = self._require_dap()
        with self._dap_lock:
            return dap.stack_trace(thread_id, start_frame, frame_count)

    # ------------------------------------------------------------------
    # Breakpoint management
    # ------------------------------------------------------------------

    def _config_for_project(self, name: str) -> BreakpointConfig:
        selection = BreakpointConfig(self._config.cwd, name)
        if selection.directory_id != self._launch_directory:
            raise ValueError("The project cwd has changed since launch")
        self._check_launch_sources(selection)
        return selection

    def _check_launch_sources(self, selection: BreakpointConfig) -> None:
        selection.source(self.test_file)
        if self._config.script and self._config.script != self.test_file:
            selection.source(self._config.script)

    def _check_restore_paths(self) -> None:
        if self._selection is not None:
            self._check_launch_sources(self._selection)
            self._selection.check_paths(self._breakpoints_by_file)

    def save_breakpoint_config(self, name: str) -> None:
        """Save a snapshot under a new name and keep it up to date."""
        with self._dap_lock:
            selection = self._config_for_project(name)
            self._save_requests(selection)
            self._selection = selection

    def _save_requests(self, selection: BreakpointConfig) -> None:
        selection.save(
            self._breakpoints_by_file,
            self._options_by_file,
            self._exception_filters,
            function_names=self._function_names,
            exception_types=self._exception_types,
        )

    def deselect_breakpoint_config(self) -> None:
        """Keep the live debugger state and make further edits session-only."""
        with self._dap_lock:
            self._selection = None

    def _save_changes(self) -> None:
        if self._selection is None:
            return
        try:
            self._save_requests(self._selection)
        except (OSError, RuntimeError, ValueError) as exc:
            raise RuntimeError(f"The debugger applied the change, but it was not saved. {exc}") from exc

    def _breakpoint_file(self, file: str | None) -> str:
        # Replace an existing DAP request using its original path spelling.
        # At launch or after the last line is cleared, prefer the script
        # spelling debugpy reports at a stop, just as on restore.
        path = self._resolve_file(file)
        source = self._selection.source if self._selection else os.path.realpath
        target = source(path)
        for candidate in (*self._breakpoints_by_file, self._config.script, self.test_file):
            if candidate and source(candidate) == target:
                return candidate
        return path

    def add_breakpoints(
        self,
        lines: list[int],
        options: dict[int, dict[str, str]] | None = None,
        file: str | None = None,
    ) -> dict[str, Any]:
        """Add breakpoint lines and re-send to debugpy.

        Returns ``{"breakpoints": ..., "results": ...}``: the requested
        lines of every file, and debugpy's answer for each line of the
        file that was changed (see `_breakpoint_results`).

        *options* maps line numbers to DAP breakpoint properties:
        ``condition``, ``hitCondition``, ``logMessage``.

        *file* defaults to the session's primary file.
        """
        with self._dap_lock:
            target_file = self._breakpoint_file(file)
            existing = self._breakpoints_by_file.get(target_file, [])
            merged = sorted(set(existing) | set(lines))
            if options:
                merged_lines = set(merged)
                unknown_option_lines = sorted(set(options) - merged_lines)
                if unknown_option_lines:
                    raise ValueError(
                        f"Breakpoint options provided for lines without breakpoints in {target_file}: {unknown_option_lines}",
                    )
            file_options = {**self._options_by_file.get(target_file, {}), **(options or {})}
            return self._replace_breakpoints(target_file, merged, file_options)

    def remove_breakpoints(self, lines: list[int], file: str | None = None) -> dict[str, Any]:
        """Remove breakpoint lines and re-send to debugpy.

        Returns ``{"breakpoints": ..., "results": ...}`` as `add_breakpoints`
        does; ``results`` covers the lines that remain in the changed file.

        *file* defaults to the session's primary file.
        """
        with self._dap_lock:
            target_file = self._breakpoint_file(file)
            existing = self._breakpoints_by_file.get(target_file, [])
            remaining = sorted(set(existing) - set(lines))
            file_options = {ln: opts for ln, opts in self._options_by_file.get(target_file, {}).items() if ln in remaining}
            return self._replace_breakpoints(target_file, remaining, file_options)

    def _replace_breakpoints(self, file_path: str, lines: list[int], options: dict[int, dict[str, str]]) -> dict[str, Any]:
        """Under the DAP lock, replace one file's requests and answers together."""
        response = self._require_dap().set_breakpoints(file_path, lines, breakpoint_options=options or None)
        # Even unchanged lines can get new IDs. Publish the whole answer
        # only after the debugger accepts the edit.
        results = _breakpoint_results(file_path, lines, response)
        with self._breakpoint_table_lock:
            if lines:
                self._breakpoints_by_file[file_path] = lines
                self._results_by_file[file_path] = results
            else:
                self._breakpoints_by_file.pop(file_path, None)
                self._results_by_file.pop(file_path, None)
            if lines and options:
                self._options_by_file[file_path] = options
            else:
                self._options_by_file.pop(file_path, None)
        self._save_changes()
        return {"breakpoints": self.list_breakpoints(), "results": [dict(result) for result in results]}

    def list_breakpoints(self) -> dict[str, list[int]]:
        """Return all current breakpoints, as requested lines keyed by absolute file path."""
        return self.breakpoint_snapshot()["breakpoints"]

    def _replace_functions(self, names: list[str]) -> None:
        response = self._require_dap().set_function_breakpoints(names)
        answers = (response.get("body") or {}).get("breakpoints", [])
        results = [{"name": name, **_binding(answers[i] if i < len(answers) else {})} for i, name in enumerate(names)]
        with self._breakpoint_table_lock:
            self._function_names = list(names)
            self._function_results = results

    def set_function_breakpoints(self, names: list[str]) -> dict[str, Any]:
        """Replace all function breakpoints, including on a selected configuration."""
        validate_function_names(names)
        with self._dap_lock:
            self._replace_functions(names)
            self._save_changes()
            return self.list_function_breakpoints()

    def list_function_breakpoints(self) -> dict[str, Any]:
        with self._breakpoint_table_lock:
            return {"results": [dict(result) for result in self._function_results]}

    def breakpoint_snapshot(self, *, include_results: bool = False) -> dict[str, Any]:
        """Read the current requests and optionally their latest bindings without resetting hit counts."""
        with self._breakpoint_table_lock:
            data: dict[str, Any] = {"breakpoints": {path: list(lines) for path, lines in self._breakpoints_by_file.items()}}
            if include_results:
                data["results"] = [dict(result) for results in self._results_by_file.values() for result in results]
            return data

    def startup_breakpoints(self) -> dict[str, Any]:
        """Return the breakpoints set while the session started, with debugpy's answers.

        Same shape as the result of `add_breakpoints`.
        """
        data: dict[str, Any] = {
            "breakpoints": {path: list(lines) for path, lines in self._startup_lines.items()},
            "results": [dict(result) for result in self._startup_breakpoint_results],
        }
        if self._startup_config is not None:
            data["breakpoint_config"] = self._startup_config
        if self._startup_function_results:
            data["function_results"] = [dict(result) for result in self._startup_function_results]
        return data

    # ------------------------------------------------------------------
    # Exception breakpoints
    # ------------------------------------------------------------------

    def get_exception_info(self, thread_id: int) -> dict[str, Any]:
        """Fetch details for a thread paused on an exception."""
        dap = self._require_dap()
        try:
            with self._dap_lock:
                response = dap.exception_info(thread_id)
        except RuntimeError as exc:
            # An adapter error can include the same filename as the traceback.
            raise RuntimeError(_exception_text(str(exc))) from exc
        return _format_exception_info(response)

    def set_exception_breakpoints(self, filters: list[str], exception_types: ExceptionTypes | None = None) -> dict[str, Any]:
        """Save only the last selection accepted by the debugger."""
        dap = self._require_dap()
        with self._dap_lock:
            if self._selection is not None and exception_types:
                check_saved_exception_types(filters, exception_types)
            response = dap.set_exception_breakpoints(filters, exception_types)
            self._exception_filters = list(filters)
            self._exception_types = dict(exception_types or {})
            self._save_changes()
            return response

    # ------------------------------------------------------------------
    # Variable inspection
    # ------------------------------------------------------------------

    def get_scopes(self, frame_id: int) -> dict[str, Any]:
        """Get the scopes (locals, globals, etc.) for a stack frame."""
        dap = self._require_dap()
        with self._dap_lock:
            # The client may not have collected this stop yet.
            dap.read_pending_stacks()
            return dap.scopes(frame_id, require_current=True)

    def get_variables(self, variables_reference: int) -> dict[str, Any]:
        """Get variables for a scope or compound variable by its reference ID."""
        dap = self._require_dap()
        with self._dap_lock:
            dap.read_pending_stacks()
            return dap.variables(variables_reference)

    def set_variable(
        self,
        variables_reference: int,
        name: str,
        value: str,
    ) -> dict[str, Any]:
        """Set a variable's value in the given scope/container."""
        dap = self._require_dap()
        with self._dap_lock:
            return dap.set_variable(variables_reference, name, value)

    # ------------------------------------------------------------------
    # Watch expressions
    # ------------------------------------------------------------------

    def add_watch(self, expression: str) -> list[str]:
        """Add a watch expression. Returns the updated list."""
        if expression not in self._watch_expressions:
            self._watch_expressions.append(expression)
        return list(self._watch_expressions)

    def remove_watch(self, expression: str) -> list[str]:
        """Remove a watch expression. Returns the updated list."""
        with suppress(ValueError):
            self._watch_expressions.remove(expression)
        return list(self._watch_expressions)

    def list_watches(self) -> list[str]:
        """Return the current watch expressions."""
        return list(self._watch_expressions)

    def evaluate_watches(self, frame_id: int) -> list[dict[str, str]]:
        """Evaluate all watch expressions in the given frame.

        Returns a list of ``{"expression": str, "result": str}`` dicts.
        Errors are captured as result strings rather than propagated.
        """
        results: list[dict[str, str]] = []
        for expr in self._watch_expressions:
            result_value = self.evaluate(expr, frame_id)
            results.append({"expression": expr, "result": result_value})
        return results

    # ------------------------------------------------------------------
    # Execution control
    # ------------------------------------------------------------------

    def pause(self, thread_id: int) -> dict[str, Any]:
        """Pause (break into) a running thread."""
        dap = self._require_dap()
        with self._dap_lock:
            return dap.pause(thread_id)

    def goto_targets(self, line: int, file: str | None = None) -> dict[str, Any]:
        """Get available goto targets for a line in a file.

        *file* defaults to the session's primary file.
        """
        dap = self._require_dap()
        target_file = self._resolve_file(file)
        with self._dap_lock:
            return dap.goto_targets(target_file, line)

    def goto(self, thread_id: int, target_id: int) -> dict[str, Any]:
        """Jump execution to a goto target.

        debugpy answers, reports `continued`, and then reports a stop at
        the target with reason `goto`.  The call returns when that stop
        has arrived and leaves it for `wait_for_stopped`.  A resume
        request that follows at once then finds the program paused, and
        the stop it ends is dropped like any other uncollected stop.

        The request is refused while the program is not paused; see
        `_require_paused`.
        """
        dap = self._require_dap()
        with self._dap_lock:
            self._require_paused(dap)
            _check_goto(dap, thread_id)
            dap.discard_events(_RESUMED_EVENT)
            response = dap.goto(thread_id, target_id)
            with suppress(ConnectionError):
                if dap.wait_for_event(_RESUMED_EVENT, timeout=RESUME_CONFIRM_WAIT) is not None:
                    dap.wait_until_paused(RESUME_CONFIRM_WAIT)
            return response

    def _execution_status(self, *, frames: bool) -> dict[str, Any]:
        """Poll without taking events or waiting behind a long DAP request."""
        dap = self.dap
        if dap is None:
            return {"status": "disconnected"}
        if not self._dap_lock.acquire(blocking=False):
            return {"status": "busy"}
        try:
            dap.poll()
            if self._ended or self.proc is None or self.proc.poll() is not None:
                return {"status": "exited"}
            event = dap.current_stop
            if not frames or event is None:
                return {"status": dap.execution_state}
            try:
                stop = self._describe_stop(event)
            except OSError, RuntimeError:
                dap.poll()
                if dap.current_stop is event:
                    raise
            else:
                # The stack request can itself read a resume or an exit.
                dap.poll()
                if dap.current_stop is event:
                    return stop
            return {"status": dap.execution_state if dap.current_stop is None else "busy"}
        finally:
            self._dap_lock.release()

    def _status_snapshot(self, *, frames: bool) -> tuple[dict[str, Any], bool]:
        # Poll before checking the launcher so we can still learn its PID.
        status: dict[str, Any] = {"status": "exited"}
        if self._cleanup is None:
            try:
                status = self._execution_status(frames=frames)
            except OSError, RuntimeError:
                if self._cleanup is None and not self._ended:
                    raise
        alive = self.proc is not None and self.proc.poll() is None
        # Cleanup may have started or failed during either poll. Launcher
        # exit alone cannot establish that the whole job has stopped.
        cleanup = self._cleanup
        if cleanup is not None:
            return {"status": "busy" if cleanup == "stopping" else "disconnected"}, alive
        if not alive or self._ended:
            return {"status": "exited"}, alive
        return status, alive

    def summary(self, *, include_exited: bool = False) -> dict[str, Any] | None:
        """Identify a program without exposing launch options or output."""
        if self._ended and self._cleanup is None and not include_exited:
            return None
        status, _ = self._status_snapshot(frames=False)
        state = status["status"]
        if state == "exited" and not include_exited:
            return None
        selection = self._selection
        return {
            "session_id": self.session_id,
            "status": state,
            "pid": self.dap.process_id if self.dap is not None else None,
            "cwd": self._cwd,
            "primary_file": self.test_file,
            "script": self._config.script,
            "module": self._config.module,
            **({"breakpoint_config": selection.name} if selection else {}),
        }

    def get_status(self) -> dict[str, Any]:
        """Get the current execution state, subprocess health and output."""
        status, alive = self._status_snapshot(frames=True)
        status.update(alive=alive, session_id=self.session_id)
        if not alive and self.proc:
            status["return_code"] = self.proc.returncode
            stderr = self.stderr_buf.text()
            stdout = self.stdout_buf.text()
            if stderr.strip():
                status["stderr"] = stderr[-2000:]
            if stdout.strip():
                status["stdout"] = stdout[-2000:]
        debugger_output = self.dap.output() if self.dap is not None else ""
        if debugger_output.strip():
            status["debugger_output"] = debugger_output[-2000:]
        return status


def _load_env_file(path: str) -> dict[str, str]:
    """Load a dotenv-format file into a ``{KEY: VALUE}`` dict.

    Raises ``FileNotFoundError`` if *path* does not exist (callers
    pass an explicit path; silently skipping a typo'd file would
    mask hard-to-diagnose missing-credential failures).  Entries
    with no value (``KEY`` or ``KEY=`` lines) are dropped so they
    don't shadow inherited environment variables with empty strings.
    """
    if not os.path.isfile(path):
        raise FileNotFoundError(f"env_file does not exist: {path!r}")
    raw = dotenv_values(path)
    # Drop both ``KEY`` (no equals → ``None``) and ``KEY=`` (empty
    # value) entries.  A blank value almost certainly signals a
    # missing credential / template placeholder; letting it shadow an
    # inherited variable with ``""`` would mask the bug.
    return {k: v for k, v in raw.items() if v}


def _resolve_env(env: dict[str, str] | None, env_file: str | None, cwd: str | None = None) -> dict[str, str] | None:
    """Resolve `env` and `env_file` into a single env dict for the debuggee.

    When *env_file* is provided, its contents are loaded first and then
    *env* is overlaid on top (so per-call entries override matching file
    entries).  A relative *env_file* is taken from *cwd*, the debuggee's
    working directory, like the other paths of a launch.  When neither
    is provided, returns ``None`` so downstream code keeps its existing
    default-handling behaviour.
    """
    if env_file is None:
        return env
    file_env = _load_env_file(resolve_launch_path(env_file, cwd))
    return merge_environment(file_env, env or {})


def check_environment(
    *,
    cwd: str | None = None,
    runner: list[str] | None = None,
    python_executable: str | None = None,
    env: dict[str, str] | None = None,
    env_file: str | None = None,
    connect_timeout: float | None = None,
    cancel: threading.Event | None = None,
) -> dict[str, str | bool]:
    """Use the same working directory, overrides and timeout as a launch."""
    timeout = DEFAULT_CONNECT_TIMEOUT if connect_timeout is None else connect_timeout
    if timeout <= 0:
        raise ValueError("check_environment: `connect_timeout` must be greater than 0")
    _reject_blank_arguments({"cwd": cwd, "python_executable": python_executable, "env_file": env_file}, tool="check_environment")
    launch = LaunchEnvironment(
        cwd=cwd,
        runner=runner,
        python_executable=python_executable,
        env=_resolve_env(env, env_file, cwd) or {},
    )
    return launch.check(timeout, cancel)


def _reject_blank_arguments(arguments: dict[str, str | None], *, tool: str = "create_session") -> None:
    """Raise for the first argument that was given but is empty or only whitespace.

    A client that fills an optional parameter with ``""`` means "not
    given" at best.  Say so by name before anything is launched instead
    of guessing: a blank file path would otherwise resolve to the working
    directory itself.
    """
    for name, value in arguments.items():
        if value is not None and not value.strip():
            raise ValueError(f"{tool}: `{name}` must not be empty or blank; omit it instead")


def resolve_launch_config(
    *,
    test_file: str | None,
    pytest_args: list[str] | None,
    primary_file: str | None,
    module: str | None,
    script: str | None,
    args: list[str] | None,
    cwd: str | None,
    runner: list[str] | None,
    env: dict[str, str] | None,
    env_file: str | None,
    python_executable: str | None,
    config: LaunchConfig | None,
) -> LaunchConfig:
    """Translate `SessionManager.create_session` kwargs into a `LaunchConfig`.

    See `SessionManager.create_session` for the calling-style contract.
    Exposed at module scope (rather than as a private staticmethod) so
    unit tests can exercise it directly without violating the SLF001
    "private member access" lint rule.
    """
    if config is not None:
        conflicting = {
            "test_file": test_file,
            "pytest_args": pytest_args,
            "primary_file": primary_file,
            "module": module,
            "script": script,
            "args": args,
            "cwd": cwd,
            "runner": runner,
            "env": env,
            "env_file": env_file,
            "python_executable": python_executable,
        }
        extras = [name for name, value in conflicting.items() if value is not None]
        if extras:
            raise ValueError(
                f"create_session: cannot combine `config` with: {', '.join(extras)}",
            )
        return config

    _reject_blank_arguments(
        {
            "test_file": test_file,
            "primary_file": primary_file,
            "module": module,
            "script": script,
            "python_executable": python_executable,
            "cwd": cwd,
            "env_file": env_file,
        },
    )

    # Resolve env_file -> dict, then merge with explicit env (explicit
    # wins so callers can override individual file entries inline).
    merged_env = _resolve_env(env, env_file, cwd)

    if pytest_args is not None and (module is not None or script is not None):
        raise ValueError(
            "create_session: `pytest_args` belongs to the pytest shorthand and cannot be combined with `module` or `script`.  Use `args` instead.",
        )

    # Reject mixed shorthand/general target selectors — silent drift between
    # the launched program and the breakpoint table is a debugger bug
    # waiting to happen.
    if test_file is not None and script is not None:
        raise ValueError(
            "create_session: cannot combine `test_file` with `script`.  Use `primary_file` (with `script`) instead of `test_file`.",
        )

    # Pytest shorthand path.  Triggered when:
    #   - the caller used the (test_file, pytest_args) form, OR
    #   - no module/script was provided at all (default-to-pytest).
    if module is None and script is None:
        if primary_file is not None:
            raise ValueError(
                "create_session: `primary_file` requires explicit `module` or `script`. For the pytest shorthand, use `test_file` for the pytest target.",
            )
        if test_file is None:
            raise ValueError(
                "create_session: must provide one of `script`, `module`, or `test_file` (for the pytest shorthand)",
            )
        if args is not None:
            # *args* belongs to the generalized API.  Silently appending
            # them to a default-to-pytest invocation could surprise
            # callers (they'd land *after* the test file in the argv).
            # Force the user to be explicit.
            raise ValueError(
                "create_session: `args` requires explicit `module` or `script`.  "
                "Either set `module='pytest'` (with `primary_file=`) or use "
                "`pytest_args=` for the pytest shorthand.",
            )
        return LaunchConfig.for_pytest(
            test_file=test_file,
            pytest_args=pytest_args,
            cwd=cwd,
            runner=runner,
            env=merged_env,
            python_executable=python_executable,
        )

    # General-purpose path.  *primary_file* falls back to *test_file*
    # (either name is accepted) so a module-mode launch that passes
    # only test_file still has a primary file.
    # Only override LaunchConfig's defaults when the caller explicitly
    # provided a value — otherwise let the LaunchConfig defaults apply
    # (this avoids drift between the two default sources).
    effective_primary = primary_file or test_file
    launch_kwargs: dict[str, Any] = {
        "module": module,
        "script": script,
        "primary_file": effective_primary,
        "cwd": cwd,
    }
    launch_kwargs.update(
        {
            key: value
            for key, value in {
                "args": list(args) if args is not None else None,
                "env": dict(merged_env) if merged_env is not None else None,
                "runner": list(runner) if runner is not None else None,
                "python_executable": python_executable,
            }.items()
            if value is not None
        },
    )
    return LaunchConfig(**launch_kwargs)


class SessionManager:
    """Thread-safe manager for debug sessions."""

    def __init__(self) -> None:
        self._sessions: dict[str, DebugSession] = {}
        self._lock = threading.Lock()
        # Environment checks and sessions being created or terminated.
        # Their program may be running, but they are not in `_sessions`:
        # a new session is registered only when its constructor returns,
        # and `terminate_session` removes a session before it ends it.
        self._in_flight = 0
        self._none_in_flight = threading.Condition(self._lock)
        self._shutting_down = threading.Event()
        self._probes: set[threading.Event] = set()

    def _begin(self, tool: str, probe: threading.Event | None = None) -> None:
        with self._lock:
            if self._shutting_down.is_set():
                raise RuntimeError(f"{tool}: the server is shutting down")
            if probe is not None:
                self._probes.add(probe)
            self._in_flight += 1

    def check_environment(self, *, cancel: threading.Event | None = None, **options: Any) -> dict[str, str | bool]:
        """Register the worker before launch so shutdown can stop it at any stage."""
        cancel = cancel or threading.Event()
        self._begin("check_environment", cancel)
        try:
            return check_environment(cancel=cancel, **options)
        finally:
            self._done(cancel)

    def create_session(
        self,
        test_file: str | None = None,
        breakpoint_lines: list[int] | None = None,
        pytest_args: list[str] | None = None,
        *,
        # General-purpose launch parameters (preferred).
        primary_file: str | None = None,
        module: str | None = None,
        script: str | None = None,
        args: list[str] | None = None,
        cwd: str | None = None,
        runner: list[str] | None = None,
        env: dict[str, str] | None = None,
        env_file: str | None = None,
        python_executable: str | None = None,
        config: LaunchConfig | None = None,
        connect_timeout: float | None = None,
        breakpoint_config: str | None = None,
        breakpoint_confirmation: str | None = None,
    ) -> DebugSession:
        """Create a new debug session.

        Three calling styles are supported:

        1. **Pre-configured `LaunchConfig`** (preferred for non-pytest use)::

               create_session(config=LaunchConfig(script="myscript.py"),
                              breakpoint_lines=[10, 20])

        2. **Generalized kwargs**::

               create_session(primary_file="src/app.py", module="myapp",
                              args=["--port", "8080"], breakpoint_lines=[42])

        3. **Pytest shorthand**::

               create_session(test_file="tests/test_x.py",
                              breakpoint_lines=[10],
                              pytest_args=["-s", "--headed"])

        ``env_file`` (optional) is a path to a dotenv-format file
        whose ``KEY=VALUE`` entries are loaded into the debuggee
        subprocess environment.  When both ``env_file`` and ``env``
        are supplied, ``env`` overrides matching keys from the file
        (so callers can layer per-call overrides on top of a shared
        environment).  Blank file entries (``KEY`` or ``KEY=``) are
        ignored rather than used to shadow inherited environment
        variables with empty strings.

        When *config* is supplied, all other launch-related parameters
        (``module``, ``script``, ``primary_file``, ``args``, ``cwd``,
        ``runner``, ``env``, ``env_file``, ``python_executable``,
        ``test_file``, ``pytest_args``) must be ``None``.

        When neither *config*, *module*, nor *script* is supplied, this
        falls back to ``module="pytest"`` (the pytest shorthand).

        ``connect_timeout`` (optional) is how many seconds to wait for
        debugpy to start listening; the default is
        `DEFAULT_CONNECT_TIMEOUT`.  It may be combined with *config*.

        To restore saved breakpoints, pass *breakpoint_config* with the
        same explicit project cwd and an empty *breakpoint_lines* list.
        Pass *breakpoint_confirmation* only after reviewing the saved
        requests for this project with get_breakpoint_config.
        """
        if breakpoint_lines is None:
            raise ValueError("create_session: `breakpoint_lines` is required")

        self._begin("create_session")
        try:
            return self._launch_and_register(
                breakpoint_lines,
                connect_timeout if connect_timeout is not None else DEFAULT_CONNECT_TIMEOUT,
                resolve_launch_config(
                    test_file=test_file,
                    pytest_args=pytest_args,
                    primary_file=primary_file,
                    module=module,
                    script=script,
                    args=args,
                    cwd=cwd,
                    runner=runner,
                    env=env,
                    env_file=env_file,
                    python_executable=python_executable,
                    config=config,
                ),
                breakpoint_config,
                breakpoint_confirmation,
            )
        finally:
            self._done()

    def _launch_and_register(
        self,
        breakpoint_lines: list[int],
        connect_timeout: float,
        resolved_config: LaunchConfig,
        breakpoint_config: str | None,
        breakpoint_confirmation: str | None,
    ) -> DebugSession:
        session = DebugSession(
            config=resolved_config,
            breakpoint_lines=breakpoint_lines,
            connect_timeout=connect_timeout,
            breakpoint_config=breakpoint_config,
            breakpoint_confirmation=breakpoint_confirmation,
            shutdown=self._shutting_down,
        )
        with self._lock:
            cancelled = self._shutting_down.is_set()
            if not cancelled:
                self._sessions[session.session_id] = session
        if cancelled:
            error = RuntimeError("create_session: the server is shutting down")
            session.abort_startup(error)
            raise error
        logger.info(
            "Created session %s for %s",
            session.session_id,
            resolved_config.primary_file,
        )
        return session

    def _done(self, probe: threading.Event | None = None) -> None:
        """Record that an environment check, creation or termination has finished."""
        with self._none_in_flight:
            if probe is not None:
                self._probes.discard(probe)
            self._in_flight -= 1
            self._none_in_flight.notify_all()

    def get_session(self, session_id: str) -> DebugSession | None:
        with self._lock:
            return self._sessions.get(session_id)

    def list_sessions(self, *, include_exited: bool = False) -> list[dict[str, Any]]:
        """Snapshot the registry before polling individual programs."""
        with self._lock:
            sessions = list(self._sessions.values())
        return [summary for session in sessions if (summary := session.summary(include_exited=include_exited)) is not None]

    def terminate_session(self, session_id: str) -> bool:
        """Claim the session and stop it. Only the caller that stopped it can report success."""
        with self._lock:
            session = self._sessions.pop(session_id, None)
            if session is None:
                return False
            self._in_flight += 1
        try:
            session.terminate()
        except Exception:
            # Keep ownership of a partially stopped tree for a retry.
            with self._lock:
                self._sessions[session_id] = session
            raise
        finally:
            self._done()
        logger.info("Terminated session %s", session_id)
        return True

    def terminate_all(self) -> None:
        """Terminate all active sessions (used on server shutdown).

        Refuse new work and wake pending launch and probe workers. Wait
        for them to stop their own processes and for any explicit stops
        to finish before draining registered sessions. Bound the wait in
        case a worker is stuck outside the cancellable operations.
        """
        with self._none_in_flight:
            self._shutting_down.set()
            for probe in self._probes:
                probe.set()
            if self._sessions or self._in_flight:
                logger.info(
                    "Shutting down: %d open session(s), %d launch, termination or check operation(s) in progress",
                    len(self._sessions),
                    self._in_flight,
                )
            if not self._none_in_flight.wait_for(lambda: self._in_flight == 0, timeout=SHUTDOWN_WAIT):
                logger.warning(
                    "%d operation(s) still in progress after %.0f seconds; their programs may be left running",
                    self._in_flight,
                    SHUTDOWN_WAIT,
                )
            sessions = list(self._sessions.values())
            self._sessions.clear()
        for session in sessions:
            try:
                session.terminate()
            except OSError, RuntimeError:
                if sys.platform != "win32":
                    raise
                logger.exception("Failed to stop a session during shutdown")
                if session.proc is not None:
                    session.proc.close_job()
