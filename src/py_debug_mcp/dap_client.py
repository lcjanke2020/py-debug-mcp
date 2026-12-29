"""Minimal DAP (Debug Adapter Protocol) client over TCP socket."""

from __future__ import annotations

import builtins
import json
import keyword
import logging
import socket
import threading
import time
from collections import deque
from contextlib import suppress
from typing import Any, Literal, NamedTuple, TYPE_CHECKING


if TYPE_CHECKING:
    from collections.abc import Callable, Collection

logger = logging.getLogger(__name__)

LOCAL_HOST = "127.0.0.1"
DEFAULT_PORT = 5678
DEFAULT_FRAME_COUNT = 20
# Upper bound for a single blocking send.
IO_TIMEOUT = 30.0
# Give debugpy time to report which threads resumed after a successful request.
RESUME_CONFIRM_WAIT = 2.0
_STARTUP_POLL = 0.25
_HEADER_END = b"\r\n\r\n"
_RECV_SIZE = 65536
# How many reads one check for already-arrived data may make.  The bound
# keeps a debuggee that floods the connection from holding the caller.
_POLL_READS = 16
_STOPPED_EVENT = "stopped"
_CONTINUED_EVENT = "continued"
# Events that say the program has ended.
_END_EVENTS = frozenset({"terminated", "exited"})
# Events that callers wait for.  They stay queued until a caller takes them.
_AWAITED_EVENTS = frozenset({"initialized", _STOPPED_EVENT, _CONTINUED_EVENT}) | _END_EVENTS
# How many other events (thread, module, process, ...) stay queued.  Nothing
# reads them today; the bound stops a long session from accumulating them.
EVENT_BACKLOG = 256
# Characters of debugger output that are kept; see `DAPClient.output`.
OUTPUT_TAIL_CHARS = 64 * 1024
_OUTPUT_EVENT = "output"
# Output categories that carry no text for the user.
_HIDDEN_OUTPUT_CATEGORIES = frozenset({"telemetry"})

# These expressions run in the target. debugpy overlays the paused
# frame's locals on its globals, so even __builtins__ and globals can
# be program variables. Get the caller of a running generator without
# importing or resolving a single name from that namespace.
_CALLER = "(lambda g=None: (g := (g.gi_frame.f_back for _ in (0,))).__next__())()"
# Find pydevd's evaluator, which holds the actual selected frame. A
# nested write can re-evaluate the target inside change_variable.
EVALUATOR = (
    "(lambda find, f: find(find, f))("
    "lambda find, f: f if (f.f_globals.get('__name__'), f.f_code.co_name) in ("
    "('_pydevd_bundle.pydevd_vars', 'evaluate_expression'), "
    "('_pydevd_bundle.pydevd_suspended_frames', 'change_variable')) "
    f"else find(find, f.f_back), {_CALLER})"
)
_VARIABLE_GROUPS = frozenset({"special variables", "protected variables", "function variables", "class variables"})

# After configurationDone, debugpy 1.8 logs its environment before
# running the target. Even with logging off it scans every distribution,
# raising and catching hundreds of exceptions. Wrap only that one call
# in the target. Keep the log output and restore tracing before user code.
_QUIET_DEBUGPY_STARTUP = """\
def _quiet_debugpy_startup(modules):
    debugpy = modules["debugpy"]
    if not debugpy.__version__.startswith("1.8."):
        raise RuntimeError(f"Unsupported startup hook for debugpy {debugpy.__version__}")
    log = modules["debugpy.server.cli"].log
    describe = log.describe_environment
    trace = debugpy.trace_this_thread

    def describe_once(header):
        log.describe_environment = describe
        if header != "Pre-launch environment:":
            return describe(header)
        # With no line breakpoints this thread may lack monitoring state.
        # pydevd's sys.monitoring backend ignores a disable until it exists.
        trace(True)
        trace(False)
        try:
            return describe(header)
        finally:
            trace(True)

    # Function breakpoints match co_name on entry, before we can disable
    # tracing. Use a name that cannot be a bare Python identifier.
    describe_once.__code__ = describe_once.__code__.replace(co_name="<py-debug-mcp startup>")
    log.describe_environment = describe_once

_quiet_debugpy_startup(__import__("sys").modules)
del _quiet_debugpy_startup
"""

# debugpy 1.8.22 rejects packets over 0xFFFFFF bytes. The exception
# message can appear three times. Leave about 1 MiB for frames and metadata.
_DEBUGPY_MESSAGE_BYTES = 5 * 1024 * 1024


def _oversized_exception(description: str) -> bool:
    """Estimate the message's size in debugpy's ASCII-escaped JSON."""
    # One code point takes at most twelve bytes (a pair of Unicode escapes).
    if len(description) * 12 <= _DEBUGPY_MESSAGE_BYTES:
        return False
    if len(description) > _DEBUGPY_MESSAGE_BYTES:
        return True
    # Avoid allocating a second multi-megabyte string for a large stop.
    size = 0
    chunk = 64 * 1024
    for start in range(0, len(description), chunk):
        size += len(json.dumps(description[start : start + chunk], ensure_ascii=True)) - 2  # exclude quotes
        if size > _DEBUGPY_MESSAGE_BYTES:
            return True
    return False


class _ExceptionStop(NamedTuple):
    oversized: bool


class _VariableReference(NamedTuple):
    scope: tuple[int, str] | None = None
    read_only: bool = False
    # debugpy assigns through a variable name listed in Locals or Globals.
    named: bool = False


type _References = dict[int, _VariableReference]
# Keep the mode choices inline in the MCP schema for clients without $ref support.
ExceptionTypes = dict[str, Literal["always", "unhandled", "userUnhandled"]]


def validate_exception_types(filters: list[str] | None, exception_types: ExceptionTypes) -> None:
    if exception_types and filters != []:
        raise ValueError("Use filters=[] with exception_types. debugpy ignores general filters when exception options are present.")
    for name, mode in exception_types.items():
        # debugpy evaluates the name, then tries an import. Never forward
        # an expression, or import a target module into the server.
        if any(not part.isidentifier() or keyword.iskeyword(part) for part in name.split(".")):
            raise ValueError(f"Expected an exception class name such as KeyError or myapp.errors.BadInput, got {name!r}.")
        if "." not in name or name.startswith("builtins."):
            cls = vars(builtins).get(name.removeprefix("builtins."))
            if not isinstance(cls, type) or not issubclass(cls, BaseException):
                raise ValueError(f"{name!r} is not a built-in exception. Qualify application exceptions with their module.")
        if mode not in ("always", "unhandled", "userUnhandled"):
            raise ValueError(f"Unknown break mode for {name!r}: {mode!r}")


class DAPClient:
    def __init__(self, host: str = LOCAL_HOST, port: int = DEFAULT_PORT, debug: bool = False) -> None:
        self.host = host
        self.port = port
        self.sock: socket.socket | None = None
        self.startup_cancel: threading.Event | None = None
        # Called on each of the short waits that `startup_cancel` turns on.
        # It raises to end a wait that can no longer succeed.
        self.startup_check: Callable[[], None] | None = None
        self._partial_write = False
        self._seq = 0
        self._lock = threading.Lock()
        self._event_queue: deque[dict[str, Any]] = deque()
        self._response_queue: deque[dict[str, Any]] = deque()
        # Bytes received but not yet parsed.  A read that times out part-way
        # through a message leaves the partial frame here, so the next read
        # resumes it instead of losing its place in the stream.
        self._rx = bytearray()
        # Text of `output` events, oldest first, and its total length.
        self._output: deque[str] = deque()
        self._output_size = 0
        # The queue serves one-shot waits. A new client can inspect the
        # current stop even after another client collected the event.
        self.execution_state = "running"
        self.current_stop: dict[str, Any] | None = None
        self._debugpy = False
        self._capabilities: dict[str, bool] = {}
        # A second thread can stop without resuming the first. Keep the
        # identity of each exception pause without retaining its message.
        self._exception_stops: dict[int, _ExceptionStop] = {}
        # DAP handles are valid only during a pause. A scope needs its
        # owning frame for setExpression. Nested containers use setVariable.
        # debugpy can expose the same integer in multiple paused threads.
        # Each thread owns its own table until that thread moves.
        self._variable_refs: dict[int | None, _References] = {}
        # Reading a later page first must not suppress the normal stack
        # lookup when inspecting an uncollected stop.
        self._registered_stacks: set[int] = set()
        # debugpy replaces the numbered choices on every lookup for a thread.
        self._step_targets: dict[int, set[int]] = {}
        # debugpy can reuse a scope number when the same frame stops again.
        # Remember where to recheck it, never the contents of the scope.
        self._scope_hints: dict[int, dict[int, set[int]]] = {}
        self.process_id: int | None = None
        self.debug = debug

    def _require_sock(self) -> socket.socket:
        """Return the socket, raising if not connected."""
        if self.sock is None:
            raise RuntimeError("Not connected — call connect() first")
        return self.sock

    def connect(self, timeout: float = 10.0) -> None:
        self.sock = socket.create_connection((self.host, self.port), timeout=timeout)
        self.sock.settimeout(IO_TIMEOUT)
        self._rx.clear()
        self._partial_write = False

    def disconnect(self, *, notify: bool = True, timeout: float = IO_TIMEOUT) -> None:
        """Close even if the optional disconnect request fails.

        A cancelled launch sends without blocking and allows one startup
        poll for the reply. A zero timeout skips that wait as well.
        """
        sock = self.sock
        try:
            # After a short write the peer would read the disconnect as
            # part of the unfinished request.
            if sock is not None and notify and not self._partial_write:
                cancel = self.startup_cancel
                send_timeout = 0 if cancel is not None else timeout
                with suppress(Exception):
                    seq = self.send_request("disconnect", {"terminateDebuggee": True}, timeout=send_timeout)
                    if cancel is not None and cancel.is_set() and timeout > 0:
                        # Closing immediately can break debugpy's pending
                        # configurationDone reply before it handles disconnect.
                        self.startup_cancel = None
                        self.wait_for_response(seq, timeout=min(timeout, _STARTUP_POLL))
            self._connection_lost()
        finally:
            self.sock = None
            if sock is not None:
                sock.close()

    def _connection_lost(self) -> None:
        self._retire_pause_handles(None, all_threads=True)
        self._scope_hints.clear()
        self._exception_stops.clear()
        # A normal end is often immediately followed by EOF.
        if self.execution_state != "exited":
            self.execution_state = "disconnected"
        self.current_stop = None
        self._drop_queued_events((_STOPPED_EVENT,))

    def _next_seq(self) -> int:
        with self._lock:
            self._seq += 1
            return self._seq

    def send_request(self, command: str, arguments: dict[str, Any] | None = None, *, timeout: float = IO_TIMEOUT) -> int:
        seq = self._next_seq()
        msg: dict[str, Any] = {
            "seq": seq,
            "type": "request",
            "command": command,
        }
        if arguments is not None:
            msg["arguments"] = arguments
        self._send_message(msg, timeout=timeout)
        return seq

    def _send_message(self, msg: dict[str, Any], *, timeout: float) -> None:
        sock = self._require_sock()
        body = json.dumps(msg).encode("utf-8")
        header = f"Content-Length: {len(body)}\r\n\r\n".encode()
        if self.startup_cancel is not None and timeout > 0:
            # A large breakpoint request can fill the send buffer. sendall
            # cannot tell us how much to resume after a short timeout.
            remaining = memoryview(header + body)
            deadline = time.monotonic() + timeout
            while remaining:
                sock.settimeout(self._io_timeout(deadline, "sending"))
                try:
                    sent = sock.send(remaining)
                except TimeoutError:
                    continue
                if not sent:
                    raise ConnectionError("DAP connection closed")
                remaining = remaining[sent:]
                self._partial_write = bool(remaining)
            return
        # Reads shorten the socket timeout to the caller's deadline, so set
        # it again before every send.
        sock.settimeout(timeout)
        sock.sendall(header + body)

    def _io_timeout(self, deadline: float, operation: str) -> float:
        """Keep the request deadline across short waits for shutdown during startup."""
        if self.startup_cancel is not None:
            if self.startup_cancel.is_set():
                raise RuntimeError("create_session: the server is shutting down")
            if self.startup_check is not None:
                self.startup_check()
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError(f"Timed out {operation} a DAP message")
        return min(remaining, _STARTUP_POLL) if self.startup_cancel is not None else remaining

    def _read_message(self, deadline: float) -> dict[str, Any]:
        """Read one DAP message from the socket.

        Blocks until a complete message has arrived or *deadline* (a
        ``time.monotonic()`` value) has passed, in which case it raises
        ``TimeoutError``.  Bytes of an incomplete message stay buffered for
        the next call.
        """
        sock = self._require_sock()
        while True:
            msg = self._next_buffered_message()
            if msg is not None:
                return msg
            sock.settimeout(self._io_timeout(deadline, "waiting for"))
            try:
                chunk = sock.recv(_RECV_SIZE)
            except TimeoutError:
                if self.startup_cancel is not None:
                    continue
                raise
            except OSError:
                self._connection_lost()
                raise
            if not chunk:
                self._connection_lost()
                raise ConnectionError("DAP connection closed")
            self._rx += chunk

    def _next_buffered_message(self) -> dict[str, Any] | None:
        """Take the next complete message from the receive buffer, if there is one.

        Every message passes through here once, in the order the debugger
        sent it. A ``continued`` event ends the pending stops for the
        threads that resumed. Stops for other threads stay queued.

        The same events say whether the program is paused now.
        """
        msg = self._take_buffered_message()
        if msg is None:
            return None
        if self.debug:
            self._log_debug_message(msg)
        if msg.get("type") == "event":
            self._record_event(msg)
        return msg

    def _record_event(self, msg: dict[str, Any]) -> None:
        event = msg.get("event")
        body = msg.get("body") or {}
        if event == "debugpyWaitingForServer":
            self._debugpy = True
        elif event == "process":
            # The launched process may be a wrapper such as uv.
            pid = body.get("systemProcessId")
            if isinstance(pid, int):
                self.process_id = pid
        elif event == _STOPPED_EVENT:
            self.current_stop = msg
            self.execution_state = "stopped"
            self._record_exception_stop(body)
            if (thread_id := body.get("threadId")) is not None:
                self._step_targets.pop(thread_id, None)
                self._registered_stacks.discard(thread_id)
            else:
                self._step_targets.clear()
                self._registered_stacks.clear()
        elif event == "thread" and body.get("reason") == "exited" and "threadId" in body:
            self._exception_stops.pop(body["threadId"], None)
            self._scope_hints.pop(body["threadId"], None)
            self._retire_pause_handles(body["threadId"], all_threads=False)
        elif event == "capabilities":
            self._update_capabilities(body.get("capabilities") or {})
        elif event == _CONTINUED_EVENT:
            thread_id = body.get("threadId")
            all_threads = body.get("allThreadsContinued", True)
            self._retire_pause_handles(thread_id, all_threads=all_threads)
            self._continued(thread_id, all_threads=all_threads)
        elif event in _END_EVENTS:
            self._retire_pause_handles(None, all_threads=True)
            self._scope_hints.clear()
            self._exception_stops.clear()
            self.current_stop = None
            self.execution_state = "exited"

    def _record_exception_stop(self, body: dict[str, Any]) -> None:
        thread_id = body.get("threadId")
        if thread_id is None:
            return
        if body.get("reason") == "exception":
            description = body.get("description")
            oversized = self._debugpy and isinstance(description, str) and _oversized_exception(description)
            self._exception_stops[thread_id] = _ExceptionStop(oversized)
        elif body.get("reason") != "pause":
            # debugpy can report a redundant pause at the same exception.
            # Actual motion retires the record even without a continued event.
            self._exception_stops.pop(thread_id, None)

    def _retire_pause_handles(self, thread_id: int | None, *, all_threads: bool) -> None:
        if all_threads or thread_id is None:
            self._variable_refs.clear()
            self._registered_stacks.clear()
            self._step_targets.clear()
        else:
            # A partial resume leaves other threads paused. Retire handles
            # without a known owner too, since they could now be stale.
            self._step_targets.pop(thread_id, None)
            self._registered_stacks.discard(thread_id)
            self._variable_refs.pop(thread_id, None)
            self._variable_refs.pop(None, None)

    def _owners(self, reference: int) -> dict[int | None, _References]:
        return {tid: refs for tid, refs in self._variable_refs.items() if reference in refs}

    def _frame_owners(self, frame_id: int, *, require_current: bool = False) -> dict[int | None, _References]:
        frame = _VariableReference((frame_id, "Locals"))
        owners = {tid: refs for tid, refs in self._variable_refs.items() if refs.get(frame_id) == frame}
        if owners:
            return owners
        if require_current:
            raise RuntimeError("unknown or expired frame_id. Get a fresh frame with get_stack_trace at this stop.")
        # A low-level DAP caller can request scopes before the first stack.
        return {None: self._variable_refs.setdefault(None, {})}

    def _reference_expired(self, owners: dict[int | None, _References]) -> bool:
        """Check for motion during a request before registering its children."""
        self.poll()
        return self.execution_state in ("exited", "disconnected") or any(self._variable_refs.get(tid) is not refs for tid, refs in owners.items())

    def _register_result(self, body: dict[str, Any], owners: dict[int | None, _References], *, read_only: bool, named: bool = False) -> None:
        reference = body.get("variablesReference")
        if type(reference) is not int or reference <= 0:
            return
        if self._reference_expired(owners):
            # Keep the acknowledgement so callers need not repeat a side effect.
            del body["variablesReference"]
            return
        for refs in owners.values():
            known = refs.get(reference)
            # debugpy keeps the assignment path an object already has. A
            # variable name still identifies it unless the expression
            # rebound that name. An index such as items[0] can name the
            # next element.
            if known is None or (read_only and known.scope is None and not known.named):
                refs[reference] = _VariableReference(read_only=read_only, named=named)
        if read_only:
            # Another paused thread can hold the same object under an index.
            # Its record outlives the thread that evaluated the expression.
            for refs in self._variable_refs.values():
                known = refs.get(reference)
                if known is not None and known.scope is None and not known.named:
                    refs[reference] = _VariableReference(read_only=True)

    def _continued(self, thread_id: int | None, *, all_threads: bool) -> None:
        """Retire stops only for the threads that resumed."""
        if self.execution_state in ("exited", "disconnected"):
            return
        if all_threads:
            self._exception_stops.clear()
            self._drop_queued_events((_STOPPED_EVENT,))
            self.execution_state = "running"
        else:
            if thread_id is not None:
                self._exception_stops.pop(thread_id, None)
            self._drop_thread_stops(thread_id)
            if self.current_stop is not None and self.current_stop["body"].get("threadId") != thread_id:
                return
            # A response may have cleared the frame already. Other threads
            # can still be paused and must remain resumable.
            self.execution_state = "partial"
        self.current_stop = None

    def _drop_thread_stops(self, thread_id: int | None) -> None:
        """Keep pending stops for threads that did not resume."""
        self._event_queue = deque(msg for msg in self._event_queue if msg.get("event") != _STOPPED_EVENT or msg["body"].get("threadId") != thread_id)

    def _drop_queued_events(self, event_types: Collection[str]) -> int:
        kept = [msg for msg in self._event_queue if msg.get("event") not in event_types]
        dropped = len(self._event_queue) - len(kept)
        self._event_queue = deque(kept)
        return dropped

    def _take_buffered_message(self) -> dict[str, Any] | None:
        """Remove and return the first complete message in the receive buffer, if any."""
        header_end = self._rx.find(_HEADER_END)
        if header_end < 0:
            return None
        content_length = self._parse_content_length(bytes(self._rx[:header_end]))
        body_start = header_end + len(_HEADER_END)
        body_end = body_start + content_length
        if len(self._rx) < body_end:
            return None
        body = bytes(self._rx[body_start:body_end])
        del self._rx[:body_end]
        msg: dict[str, Any] = json.loads(body.decode("utf-8"))
        return msg

    def _parse_content_length(self, header_data: bytes) -> int:
        """Extract Content-Length from DAP headers."""
        headers = header_data.decode("utf-8")
        for line in headers.split("\r\n"):
            if line.lower().startswith("content-length:"):
                return int(line.split(":", 1)[1].strip())
        raise ValueError(f"No Content-Length in DAP headers: {headers!r}")

    def _log_debug_message(self, msg: dict[str, Any]) -> None:
        """Log a DAP message for debugging."""
        msg_type = msg.get("type", "?")
        if msg_type == "event":
            logger.debug("[DAP] <<< event: %s", msg.get("event"))
        elif msg_type == "response":
            logger.debug("[DAP] <<< response: %s success=%s", msg.get("command"), msg.get("success"))
        else:
            logger.debug("[DAP] <<< %s: %s", msg_type, msg.get("command", msg.get("event", "?")))

    def wait_for_response(self, seq: int, timeout: float = 30.0) -> dict[str, Any]:
        """Read messages until we get the response matching our request seq."""
        deadline = time.monotonic() + timeout
        # Check queued responses first
        for msg in list(self._response_queue):
            if msg.get("request_seq") == seq:
                self._response_queue.remove(msg)
                return msg

        while True:
            try:
                msg = self._read_message(deadline)
            except TimeoutError:
                break
            if msg["type"] == "response" and msg.get("request_seq") == seq:
                return msg
            self._park(msg)

        raise TimeoutError(f"Timed out waiting for response to seq {seq}")

    def wait_for_event(self, event_type: str, timeout: float = 30.0) -> dict[str, Any] | None:
        """Read messages until we get the specified event type."""
        return self.wait_for_any_event((event_type,), timeout=timeout)

    def wait_for_any_event(self, event_types: Collection[str], timeout: float = 30.0) -> dict[str, Any] | None:
        """Read messages until an event of one of *event_types* arrives.

        Returns the event, or None when *timeout* passes first.  Events
        that have already arrived are considered first, oldest first, so a
        *timeout* of 0 checks for an event without waiting.
        """
        deadline = time.monotonic() + timeout
        self._read_arrived()
        for msg in list(self._event_queue):
            if msg.get("event") in event_types:
                self._event_queue.remove(msg)
                return msg

        while True:
            try:
                msg = self._read_message(deadline)
            except TimeoutError:
                return None
            if msg["type"] == "event" and msg.get("event") in event_types:
                return msg
            self._park(msg)

    def discard_events(self, *event_types: str) -> int:
        """Forget the events of *event_types* that have arrived and that no caller has taken.

        Returns how many were dropped.
        """
        self._read_arrived()
        return self._drop_queued_events(event_types)

    def wait_until_paused(self, timeout: float) -> bool:
        """Read until the debugger has reported a stop that no later event has ended.

        Returns False when *timeout* passes first.  Nothing is taken: the
        ``stopped`` event stays queued for the caller that collects it.
        """
        deadline = time.monotonic() + timeout
        self._read_arrived()
        while self.execution_state not in ("stopped", "partial"):
            try:
                self._park(self._read_message(deadline))
            except TimeoutError:
                return False
        return True

    def poll(self) -> None:
        """Take in the messages that have already arrived, without waiting for more.

        `output` only returns text from messages that have been read.  A
        caller that sends no request calls this first.  It does nothing
        when the connection is closed or fails.
        """
        if self.sock is None:
            return
        try:
            self._read_arrived()
        except OSError:
            self._connection_lost()

    def output(self) -> str:
        """Return the end of the text that the debugger sent in ``output`` events.

        debugpy reports logpoint messages this way and in no other: they
        are not written to the debuggee's stdout.  At most
        ``OUTPUT_TAIL_CHARS`` characters are kept.  Text is taken from the
        messages read so far; see `poll`.
        """
        with self._lock:
            return "".join(self._output)[-OUTPUT_TAIL_CHARS:]

    def _read_arrived(self) -> None:
        """Queue every message that has already arrived, without waiting for more."""
        sock = self._require_sock()
        sock.settimeout(0)
        closed = False
        try:
            for _ in range(_POLL_READS):
                chunk = sock.recv(_RECV_SIZE)
                if not chunk:
                    # Closed by the peer.  The next blocking read reports
                    # that; what arrived before the close is still delivered.
                    closed = True
                    break
                self._rx += chunk
        except BlockingIOError:
            # Nothing more has arrived.
            pass
        except OSError:
            # A reset can follow the final output and termination in this
            # same poll. Deliver complete messages before marking the loss.
            closed = True
        finally:
            sock.settimeout(IO_TIMEOUT)
        while (msg := self._next_buffered_message()) is not None:
            self._park(msg)
        if closed:
            self._connection_lost()

    def _park(self, msg: dict[str, Any]) -> None:
        """Keep a message that the current caller is not waiting for."""
        if msg["type"] == "response":
            self._response_queue.append(msg)
        elif msg["type"] != "event":
            return
        elif msg.get("event") == _OUTPUT_EVENT:
            self._record_output(msg.get("body") or {})
        else:
            self._event_queue.append(msg)
            if len(self._event_queue) > EVENT_BACKLOG:
                self._drop_oldest_unawaited_event()

    def _drop_oldest_unawaited_event(self) -> None:
        for queued in self._event_queue:
            if queued.get("event") not in _AWAITED_EVENTS:
                self._event_queue.remove(queued)
                return

    def _record_output(self, body: dict[str, Any]) -> None:
        text = body.get("output")
        if body.get("category") in _HIDDEN_OUTPUT_CATEGORIES or not isinstance(text, str) or not text:
            return
        text = text[-OUTPUT_TAIL_CHARS:]
        with self._lock:
            self._output.append(text)
            self._output_size += len(text)
            while self._output_size - len(self._output[0]) >= OUTPUT_TAIL_CHARS:
                self._output_size -= len(self._output.popleft())

    # --- High-level DAP commands ---

    def initialize(self) -> dict[str, Any]:
        seq = self.send_request(
            "initialize",
            {
                "clientID": "py-debug-mcp",
                "clientName": "py-debug-mcp",
                "adapterID": "python",
                "pathFormat": "path",
                "linesStartAt1": True,
                "columnsStartAt1": True,
                "supportsRunInTerminalRequest": False,
            },
        )
        resp = self.wait_for_response(seq)
        if not resp.get("success"):
            raise RuntimeError(f"DAP initialize failed: {resp}")
        self._capabilities.clear()
        self._update_capabilities(resp.get("body") or {})
        return resp

    def _update_capabilities(self, changes: dict[str, Any]) -> None:
        # Events can change a single flag and omit the rest.
        self._capabilities.update((key, value) for key, value in changes.items() if isinstance(value, bool))

    def _require_support(self, flag: str, feature: str) -> None:
        self.poll()
        if not self._capabilities.get(flag):
            raise RuntimeError(f"This debug adapter does not support {feature}.")

    def begin_attach(self) -> int:
        """Send attach request. Response is deferred until after configurationDone.

        Returns the request seq number (not used — response arrives asynchronously).
        The correct DAP flow for debugpy --listen --wait-for-client is:
          initialize → begin_attach → setBreakpoints → configurationDone
        """
        return self.send_request("attach", {"justMyCode": False})

    def set_breakpoints(
        self,
        source_path: str,
        lines: list[int],
        breakpoint_options: dict[int, dict[str, str]] | None = None,
    ) -> dict[str, Any]:
        """Set breakpoints in a source file.

        *breakpoint_options* is an optional mapping from line number to DAP
        breakpoint properties (``condition``, ``hitCondition``, ``logMessage``).
        Lines not present in the mapping get plain breakpoints.
        """
        opts = breakpoint_options or {}
        bp_list: list[dict[str, Any]] = []
        for ln in lines:
            bp: dict[str, Any] = {"line": ln}
            if ln in opts:
                bp.update(opts[ln])
            bp_list.append(bp)

        seq = self.send_request(
            "setBreakpoints",
            {
                "source": {"path": source_path},
                "breakpoints": bp_list,
            },
        )
        resp = self.wait_for_response(seq)
        if not resp.get("success"):
            raise RuntimeError(f"DAP setBreakpoints failed: {resp}")
        return resp

    def set_function_breakpoints(self, names: list[str]) -> dict[str, Any]:
        """Replace the entire function list without touching source breakpoints."""
        self._require_support("supportsFunctionBreakpoints", "setFunctionBreakpoints")
        seq = self.send_request("setFunctionBreakpoints", {"breakpoints": [{"name": name} for name in names]})
        resp = self.wait_for_response(seq)
        if not resp.get("success"):
            raise RuntimeError(f"DAP setFunctionBreakpoints failed: {resp}")
        return resp

    def exception_info(self, thread_id: int) -> dict[str, Any]:
        """Read the selected exception without consuming the stopped event."""
        self._require_support("supportsExceptionInfoRequest", "exceptionInfo")
        # debugpy can return a placeholder traceback even at a line breakpoint.
        stop = self._exception_stops.get(thread_id)
        if stop is None:
            raise RuntimeError(f"Thread {thread_id} is not paused on an exception. Check the thread_id and reason with get_status.")
        if stop.oversized:
            raise RuntimeError("The exception message is too large for a safe debugpy exceptionInfo reply. Use get_stack_trace for the frames.")
        seq = self.send_request("exceptionInfo", {"threadId": thread_id})
        resp = self.wait_for_response(seq)
        self.poll()
        if self._exception_stops.get(thread_id) is not stop:
            raise RuntimeError(f"The exception stop on thread {thread_id} changed. Check get_status before retrying.")
        if not resp.get("success"):
            message = resp.get("message") or "the adapter rejected exceptionInfo"
            raise RuntimeError(f"Exception details unavailable for thread {thread_id}: {message}")
        body = resp.get("body")
        if not isinstance(body, dict) or not all(isinstance(body.get(key), str) and body[key] for key in ("exceptionId", "breakMode")):
            raise RuntimeError(f"The adapter returned incomplete exceptionInfo for thread {thread_id}.")
        return resp

    def _check_target_exceptions(self, exception_types: ExceptionTypes) -> None:
        """Check the whole selection before debugpy removes the previous one.

        A missing attribute can disconnect debugpy and let the target run.
        A frame-less evaluation works even before configurationDone and does
        not use the program's locals. Look up names as data in loaded modules.
        Use a statement that fails on invalid input because debugpy 1.8.20
        returns an empty result even for a false frame-less expression.
        """
        names = []
        parents = []
        for name in exception_types:
            module, _, attribute = name.rpartition(".")
            names.append((module or "builtins", attribute))
            # debugpy walks the attributes from the top package. A package
            # can shadow a submodule that still exists in sys.modules.
            while "." in module:
                parent, _, child = module.rpartition(".")
                parents.append((parent, child, module))
                module = parent
        # A paused import still holds its module lock. debugpy's reader
        # would block trying to import the same module or parent package.
        paths = sorted({module for module, _ in names} | {parent for parent, _, _ in parents})
        check = (
            "if any(getattr(vars(__import__('sys').modules[path]).get('__spec__'), '_initializing', False) "
            f"for path in {paths!r}): raise ValueError('Import in progress')\n"
            "if not all(vars(modules[parent])[child] is modules[path] "
            f"for modules in [__import__('sys').modules] for parent, child, path in {parents!r}): raise TypeError('Expected a module')\n"
            "if not all(issubclass(vars(__import__('sys').modules[module])[attr], BaseException) "
            f"for module, attr in {names!r}): raise TypeError('Expected an exception class')"
        )
        seq = self.send_request("evaluate", {"expression": check, "context": "watch"})
        if not self.wait_for_response(seq).get("success"):
            raise ValueError(
                f"Could not verify exception classes in the target: {', '.join(exception_types)}. "
                "Use a built-in exception available in its Python version or a module-level name (module.Class). "
                "For a nested class, use a module-level alias. Wait for the module and its parent packages to finish importing.",
            )

    def set_exception_breakpoints(self, filters: list[str], exception_types: ExceptionTypes | None = None) -> dict[str, Any]:
        """Replace all exception breakpoints using one of debugpy's two forms."""
        arguments: dict[str, Any] = {"filters": filters}
        if exception_types:
            validate_exception_types(filters, exception_types)
            self._require_support("supportsExceptionOptions", "exceptionOptions")
            self._check_target_exceptions(exception_types)
            arguments["exceptionOptions"] = [
                {"path": [{"names": ["Python Exceptions"]}, {"names": [name]}], "breakMode": mode} for name, mode in exception_types.items()
            ]
        seq = self.send_request("setExceptionBreakpoints", arguments)
        resp = self.wait_for_response(seq)
        if not resp.get("success"):
            raise RuntimeError(f"DAP setExceptionBreakpoints failed: {resp}")
        return resp

    def set_variable(
        self,
        variables_reference: int,
        name: str,
        value: str,
    ) -> dict[str, Any]:
        """Assign once, preserving debugpy's evaluation errors for frame variables."""
        self.poll()
        owners = self._owners(variables_reference)
        if not owners:
            raise RuntimeError("set_variable: unknown variables_reference. Get fresh references with get_scopes and get_variables at this stop.")
        # setVariable has no thread selector. Every possible owner must
        # provide a target that won't replay the evaluated expression.
        targets = [refs[variables_reference] for refs in owners.values()]
        if any(target.read_only for target in targets):
            raise RuntimeError("set_variable: evaluation results are read-only. Find a named variable with get_scopes and get_variables at this stop.")
        scope = targets[0].scope
        if not value.strip():
            raise RuntimeError("set_variable: expected a Python expression for value")
        if scope is None:
            seq = self.send_request("setVariable", {"variablesReference": variables_reference, "name": name, "value": value})
        else:
            # For a frame debugpy's setVariable can silently keep the old
            # value on error, or create a new local for a misspelled name.
            # setExpression reports errors without a trial evaluation.
            frame_id, kind = scope
            # Listing variables renders every sibling and hides callables
            # and classes behind synthetic groups. Test membership directly.
            bindings = f"{EVALUATOR}.f_locals['frame'].f_{kind.lower()}"
            if (
                not name.isidentifier()
                or keyword.iskeyword(name)
                or self.evaluate(f"{name!r} in {bindings}", frame_id, track_reference=False)["body"]["result"] != "True"
            ):
                raise RuntimeError(f"set_variable: no variable {name!r} in {kind}. Check get_variables for the exact name.")
            if self._reference_expired(owners):
                raise RuntimeError("set_variable: frame expired before assignment.")
            target = f"{bindings}[{name!r}]" if kind == "Globals" else name
            # setExpression wraps the value in parentheses. Parse the
            # original text as one expression in the target interpreter so
            # those parentheses cannot turn e.g. "2) + (3" into valid code.
            # Functions created by the expression must retain the program's
            # live globals rather than debugpy's snapshot of this stop.
            rhs = (
                f"(lambda p: (lambda f: p.f_builtins['eval']({value!r}, f.f_globals, f.f_locals))"
                f"(p.f_locals['frame']))({EVALUATOR})"
            )
            seq = self.send_request("setExpression", {"frameId": frame_id, "expression": target, "value": rhs})
        resp = self.wait_for_response(seq)
        if not resp.get("success"):
            detail = resp.get("message") or "Check the value expression and scope."
            if scope is not None and detail.startswith("Error executing:"):
                detail = f"Check the expression {value!r} and the selected scope."
            raise RuntimeError(f"set_variable: could not assign {name!r}. {detail}")
        # debugpy records a new value under the variable that was assigned.
        self._register_result(resp["body"], owners, read_only=False, named=scope is not None)
        return resp

    def pause(self, thread_id: int) -> dict[str, Any]:
        """Pause (break into) a running thread."""
        seq = self.send_request("pause", {"threadId": thread_id})
        resp = self.wait_for_response(seq)
        if not resp.get("success"):
            raise RuntimeError(f"DAP pause failed: {resp}")
        return resp

    def goto_targets(self, source_path: str, line: int) -> dict[str, Any]:
        """Get available goto targets for a source location."""
        seq = self.send_request(
            "gotoTargets",
            {"source": {"path": source_path}, "line": line},
        )
        resp = self.wait_for_response(seq)
        if not resp.get("success"):
            raise RuntimeError(f"DAP gotoTargets failed: {resp}")
        return resp

    def goto(self, thread_id: int, target_id: int) -> dict[str, Any]:
        """Jump execution to a goto target."""
        return self._resume("goto", {"threadId": thread_id, "targetId": target_id})

    def quiet_debugpy_startup(self) -> None:
        """Keep restored function and exception breakpoints out of debugpy's package scan."""
        # With no line breakpoints, this may be the first read since
        # attach. debugpy identifies itself before initialized.
        if not self._debugpy:
            self.wait_for_event("initialized")
        if not self._debugpy:
            return
        seq = self.send_request("evaluate", {"expression": _QUIET_DEBUGPY_STARTUP, "context": "watch"})
        if not self.wait_for_response(seq).get("success"):
            # A custom debugger may not have the same CLI. Preserve the
            # requested breakpoints even if we cannot suppress the noise.
            logger.warning("Could not disable tracing for debugpy's package scan. Restored breakpoints may stop there.")

    def configuration_done(self) -> dict[str, Any]:
        seq = self.send_request("configurationDone")
        resp = self.wait_for_response(seq)
        if not resp.get("success"):
            raise RuntimeError(f"DAP configurationDone failed: {resp}")
        return resp

    def _step_confirmed(self, thread_id: int) -> bool:
        """Honor explicit resume scope on either side of the step response."""
        deadline = time.monotonic() + RESUME_CONFIRM_WAIT
        while True:
            event = self.wait_for_event(_CONTINUED_EVENT, timeout=max(0, deadline - time.monotonic()))
            if event is None:
                return False
            body = event["body"]
            if body.get("allThreadsContinued", True) or body.get("threadId") == thread_id:
                # The event already retired exactly the threads that moved.
                return True

    def _request_motion(self, command: str, arguments: dict[str, int]) -> dict[str, Any]:
        seq = self.send_request(command, arguments)
        resp = self.wait_for_response(seq)
        if not resp.get("success"):
            if command == "goto" and not resp.get("message"):
                raise RuntimeError("DAP goto failed without a diagnostic. Call get_status to check whether the program exited and read its stderr.")
            label = "next (stepOver)" if command == "next" else command
            raise RuntimeError(f"DAP {label} failed: {resp}")
        return resp

    def _worker_still_paused(self, worker_was_paused: bool, pending: Collection[int]) -> bool:
        """debugpy can acknowledge a step in join() while its worker remains paused."""
        if not self._debugpy or not worker_was_paused or self.execution_state not in ("stopped", "partial"):
            return False
        # A delayed pause can name whichever thread suspended first.
        # Check every new stop so a later pause cannot hide an actual step.
        new_stops = (msg["body"] for msg in self._event_queue if msg.get("event") == _STOPPED_EVENT and id(msg) not in pending)
        return all(body.get("reason") == "pause" for body in new_stops)

    def _resume(self, command: str, arguments: dict[str, int]) -> dict[str, Any]:
        stepping = command in ("next", "stepIn", "stepOut")
        if stepping:
            self._drop_queued_events((_CONTINUED_EVENT,))
        previous = self.current_stop
        previous_state = self.execution_state
        previous_thread = previous["body"].get("threadId") if previous is not None else None
        pending = {id(msg): msg for msg in self._event_queue if msg.get("event") == _STOPPED_EVENT}
        exceptions = self._exception_stops.copy()
        resp = self._request_motion(command, arguments)
        thread_id = arguments["threadId"]
        if stepping:
            with suppress(ConnectionError):
                if self._step_confirmed(thread_id):
                    return resp
            # Use the state before the request. A pause can replace a partial
            # state that had no current frame even though a worker was stopped.
            worker_was_paused = previous_state == "partial" or previous_thread not in (None, thread_id)
            all_threads = not (arguments.get("singleThread") or self._worker_still_paused(worker_was_paused, pending))
        else:
            all_threads = command == "continue" and (resp.get("body") or {}).get("allThreadsContinued", True)
        self._retire_pause_handles(thread_id, all_threads=all_threads)
        # A resume can be acknowledged without a continued event. Retire
        # only old pauses, even if a fresh stop arrived before the reply.
        for tid, stop in exceptions.items():
            if (all_threads or tid == thread_id) and self._exception_stops.get(tid) is stop:
                del self._exception_stops[tid]
        # A fresh stop can look identical to the one it replaced.
        if not all_threads:
            pending = {key: msg for key, msg in pending.items() if msg["body"].get("threadId") == thread_id}
        self._event_queue = deque(msg for msg in self._event_queue if id(msg) not in pending)
        # Events already read during this request take precedence. A fast
        # step can even have stopped again on the very same line.
        if self.current_stop is not previous or self.execution_state != previous_state:
            return resp
        if all_threads or command == "continue":
            self._continued(thread_id, all_threads=all_threads)
        elif previous_thread == thread_id:
            self.current_stop = None
            self.execution_state = "running"
        return resp

    def continue_execution(self, thread_id: int) -> dict[str, Any]:
        return self._resume("continue", {"threadId": thread_id})

    def step_over(self, thread_id: int) -> dict[str, Any]:
        """Send DAP 'next' request (step over current line)."""
        return self._resume("next", {"threadId": thread_id})

    def step_in_targets(self, frame_id: int) -> dict[str, Any]:
        """Keep only the latest choices for the frame's paused thread."""
        self._require_support("supportsStepInTargetsRequest", "stepInTargets")
        owners = self._frame_owners(frame_id, require_current=True)
        thread_id = next(iter(owners))
        if thread_id is None or len(owners) != 1:
            raise RuntimeError("get_step_in_targets: cannot identify the thread for this frame.")
        # Even a lost reply can replace debugpy's list. Invalidate old IDs
        # before sending, and discard the reply if a new stop intervened.
        choices: set[int] = set()
        self._step_targets[thread_id] = choices
        seq = self.send_request("stepInTargets", {"frameId": frame_id})
        resp = self.wait_for_response(seq)
        if not resp.get("success"):
            raise RuntimeError(f"DAP stepInTargets failed: {resp}")
        if self._reference_expired(owners) or self._step_targets.get(thread_id) is not choices:
            raise RuntimeError("get_step_in_targets: the pause changed during the lookup.")
        targets = (resp.get("body") or {}).get("targets")
        if not isinstance(targets, list) or any(
            not isinstance(target, dict) or type(target.get("id")) is not int or not isinstance(target.get("label"), str) for target in targets
        ):
            raise RuntimeError("The adapter returned incomplete stepInTargets.")
        choices.update(target["id"] for target in targets)
        return resp

    def step_in(self, thread_id: int, target_id: int | None = None) -> dict[str, Any]:
        """Take an ordinary step or enter a call from this pause's target list."""
        arguments = {"threadId": thread_id}
        if target_id is not None:
            self._require_support("supportsStepInTargetsRequest", "stepInTargets")
            if type(target_id) is not int or target_id not in self._step_targets.get(thread_id, ()):
                raise RuntimeError("step_in: unknown or expired target_id. Call get_step_in_targets for this thread at the current stop.")
            arguments["targetId"] = target_id
        return self._resume("stepIn", arguments)

    def step_out(self, thread_id: int) -> dict[str, Any]:
        """Send DAP 'stepOut' request (step out of current function)."""
        return self._resume("stepOut", {"threadId": thread_id})

    @staticmethod
    def _validate_stack_page(start_frame: int, frame_count: int) -> None:
        if type(start_frame) is not int or start_frame < 0:
            raise ValueError("get_stack_trace: start_frame must be a nonnegative integer.")
        if type(frame_count) is not int or frame_count <= 0:
            raise ValueError("get_stack_trace: frame_count must be a positive integer.")

    def stack_trace(self, thread_id: int, start_frame: int = 0, frame_count: int = DEFAULT_FRAME_COUNT) -> dict[str, Any]:
        # A step can finish before the caller reads its events. Only motion
        # during this request may discard the frames.
        self._validate_stack_page(start_frame, frame_count)
        default_page = start_frame == 0 and frame_count == DEFAULT_FRAME_COUNT
        if default_page:
            self.poll()
        else:
            # An adapter that ignores startFrame can repeat page one forever.
            self._require_support("supportsDelayedStackTraceLoading", "stack trace pagination")
        stop = self.current_stop
        refs = self._variable_refs.setdefault(thread_id, {})
        seq = self.send_request(
            "stackTrace",
            {
                "threadId": thread_id,
                "startFrame": start_frame,
                "levels": frame_count,
            },
        )
        resp = self.wait_for_response(seq)
        if not resp.get("success"):
            raise RuntimeError(f"DAP stackTrace failed: {resp}")
        frames = list(resp["body"]["stackFrames"])
        total = resp["body"].get("totalFrames")
        register_stack = default_page or (start_frame == 0 and type(total) is int and total == len(frames))
        if default_page and thread_id not in self._registered_stacks and type(total) is int and total > len(frames):
            # At the first default lookup, register deeper live frames too.
            # A client can hold an ID from an earlier stop in the same frame.
            rest = self.wait_for_response(self.send_request("stackTrace", {"threadId": thread_id, "startFrame": len(frames)}))
            if rest.get("success"):
                frames += rest["body"]["stackFrames"]
            else:
                register_stack = False  # Allow another default lookup to retry.
        if self._reference_expired({thread_id: refs}):
            raise RuntimeError("get_stack_trace: thread's pause expired while reading frames.")
        # debugpy also accepts a frame ID directly as its Locals handle.
        for frame in frames:
            frame_id = frame["id"]
            refs[frame_id] = _VariableReference((frame_id, "Locals"))
        # debugpy can return a snapshot while running, even if a stop
        # arrives before we read the reply. Keep the next lookup pending.
        if register_stack and self.execution_state in ("stopped", "partial") and self.current_stop is stop:
            self._registered_stacks.add(thread_id)
            if hints := self._scope_hints.get(thread_id):
                self._scope_hints[thread_id] = {fid: previous for fid, previous in hints.items() if fid in refs}
        return resp

    def read_pending_stacks(self) -> None:
        """Register the frames of stops whose stack no caller has read.

        A client can inspect right after a step, before it collects the
        new stop. One stackTrace request shows which frames are current.
        """
        self.poll()
        if self.execution_state not in ("stopped", "partial"):
            return
        stops = [msg for msg in self._event_queue if msg.get("event") == _STOPPED_EVENT]
        if self.current_stop is not None:
            stops.append(self.current_stop)
        for thread_id in dict.fromkeys(stop["body"].get("threadId") for stop in stops):
            if thread_id is not None and thread_id not in self._registered_stacks:
                # The thread can move again before it answers.
                with suppress(RuntimeError):
                    self.stack_trace(thread_id)

    def scopes(self, frame_id: int, *, require_current: bool = False) -> dict[str, Any]:
        # debugpy will synthesize scopes even for a frame that has returned.
        owners = self._frame_owners(frame_id, require_current=require_current)
        seq = self.send_request("scopes", {"frameId": frame_id})
        resp = self.wait_for_response(seq)
        if not resp.get("success"):
            raise RuntimeError(f"DAP scopes failed: {resp}")
        if self._reference_expired(owners):
            raise RuntimeError("get_scopes: frame expired while reading scopes.")
        scopes = resp["body"]["scopes"]
        for tid in owners:
            if tid is not None:
                self._scope_hints.setdefault(tid, {})[frame_id] = {s["variablesReference"] for s in scopes}
        for scope in scopes:
            name = scope["name"]
            binding = (frame_id, name) if name in ("Locals", "Globals") else None
            for refs in owners.values():
                refs[scope["variablesReference"]] = _VariableReference(binding)
        return resp

    def evaluate(self, expression: str, frame_id: int, *, track_reference: bool = True) -> dict[str, Any]:
        """Only register references exposed to the caller. A watch can reuse an expired ID."""
        owners = self._frame_owners(frame_id)
        seq = self.send_request(
            "evaluate",
            {
                "expression": expression,
                "frameId": frame_id,
                "context": "repl",
            },
        )
        resp = self.wait_for_response(seq, timeout=15)
        if not resp.get("success"):
            raise RuntimeError(f"DAP evaluate failed: {resp}")
        if track_reference:
            self._register_result(resp.get("body", {}), owners, read_only=True)
        return resp

    def threads(self) -> dict[str, Any]:
        """Request the list of active threads from the debuggee."""
        seq = self.send_request("threads")
        resp = self.wait_for_response(seq)
        if not resp.get("success"):
            raise RuntimeError(f"DAP threads failed: {resp}")
        return resp

    def _refresh_scope(self, reference: int) -> None:
        # Only a fresh scopes response can validate a previous scope.
        for tid, frames in self._scope_hints.items():
            refs = self._variable_refs.get(tid, {})
            for frame_id, hints in frames.items():
                if reference in hints and refs.get(frame_id) == _VariableReference((frame_id, "Locals")):
                    self.scopes(frame_id, require_current=True)
                    return

    def variables(self, variables_reference: int) -> dict[str, Any]:
        """Request variables for a given variables reference (scope or compound variable)."""
        self.poll()
        owners = self._owners(variables_reference)
        if variables_reference > 0 and not owners:
            self._refresh_scope(variables_reference)
            owners = self._owners(variables_reference)
        if variables_reference <= 0 or not owners:
            raise RuntimeError("get_variables: unknown or stale variables_reference. Use a positive reference from the current stop.")
        seq = self.send_request("variables", {"variablesReference": variables_reference})
        resp = self.wait_for_response(seq)
        if not resp.get("success"):
            raise RuntimeError(f"DAP variables failed: {resp}")
        if self._reference_expired(owners):
            raise RuntimeError("get_variables: variables_reference expired while reading children. Retry if another paused thread still holds the value.")
        if any(refs[variables_reference].read_only for refs in owners.values()):
            # debugpy builds these names from the evaluated expression.
            # A client that evaluates one would run the expression again.
            for variable in resp["body"]["variables"]:
                variable.pop("evaluateName", None)
        for refs in owners.values():
            parent = refs[variables_reference]
            # Unlike evaluate, listing children replaces debugpy's assignment
            # path. Groups share the scope. A scope lists variable names,
            # a container lists indexes and attributes.
            child = _VariableReference(read_only=parent.read_only, named=parent.scope is not None)
            for variable in resp["body"]["variables"]:
                reference = variable.get("variablesReference")
                # A variable can hold a frame object. debugpy gives it the
                # frame's own ID, which must remain a current frame.
                if reference and refs.get(reference) != _VariableReference((reference, "Locals")):
                    refs[reference] = parent if variable.get("name") in _VARIABLE_GROUPS else child
        return resp
