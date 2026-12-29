"""Unit tests for DAPClient message framing and read deadlines.

A connected socket pair stands in for debugpy: each test writes framed
DAP messages to one end and the client reads them from the other.
"""

import json
import socket
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from typing import Any, TYPE_CHECKING
from unittest.mock import Mock, patch

import pytest

from py_debug_mcp.dap_client import DAPClient, IO_TIMEOUT


if TYPE_CHECKING:
    from collections.abc import Iterator


def _frame(msg: dict[str, Any]) -> bytes:
    body = json.dumps(msg).encode("utf-8")
    return f"Content-Length: {len(body)}\r\n\r\n".encode() + body


@pytest.fixture
def wired() -> Iterator[tuple[DAPClient, socket.socket]]:
    """A DAPClient whose socket is one end of a pair; the test holds the other end."""
    ours, theirs = socket.socketpair()
    # Same timeout that DAPClient.connect() configures on a real connection.
    ours.settimeout(30.0)
    client = DAPClient()
    client.sock = ours
    try:
        yield client, theirs
    finally:
        ours.close()
        theirs.close()


@pytest.fixture(autouse=True)
def _short_step_confirmation(monkeypatch: pytest.MonkeyPatch) -> None:
    """An adapter can omit the continued event. Keep these socket tests fast."""
    monkeypatch.setattr("py_debug_mcp.dap_client.RESUME_CONFIRM_WAIT", 0.1)


class TestDeadlines:
    def test_shutdown_interrupts_startup_read(self, wired) -> None:
        client, peer = wired
        cancel = client.startup_cancel = threading.Event()
        peer.settimeout(5)
        with ThreadPoolExecutor() as pool:
            request = pool.submit(client.initialize)
            assert peer.recv(1024)
            cancel.set()
            with pytest.raises(RuntimeError, match="shutting down"):
                request.result(timeout=5)
        # The owner still needs to prepare Windows cleanup before disconnect.
        assert client.sock.fileno() >= 0

    def test_shutdown_interrupts_a_partial_startup_write(self) -> None:
        client = DAPClient()
        cancel = client.startup_cancel = threading.Event()
        # Windows loopback can accept the entire request despite SO_SNDBUF.
        # Send a prefix, then simulate shutdown while the next send times out.
        sock = client.sock = Mock(spec=socket.socket)

        def send(data: memoryview) -> int:
            if sock.send.call_count == 1:
                return len(b"Content-")
            assert bytes(data).startswith(b"Length:")
            cancel.set()
            raise TimeoutError

        sock.send.side_effect = send
        with pytest.raises(RuntimeError, match="shutting down"):
            client.send_request("setBreakpoints")
        # The peer is still expecting the rest of the request.
        client.disconnect()
        assert sock.send.call_count == 2
        sock.sendall.assert_not_called()
        sock.close.assert_called_once()

    def test_stalled_startup_send_reports_a_write_timeout(self) -> None:
        client = DAPClient()
        client.startup_cancel = threading.Event()
        sock = client.sock = Mock(spec=socket.socket)
        sock.send.side_effect = TimeoutError
        with patch("py_debug_mcp.dap_client.time") as clock:
            clock.monotonic.side_effect = [0, 0, 1]
            with pytest.raises(TimeoutError, match="Timed out sending a DAP message"):
                client.send_request("initialize", timeout=1)

    @pytest.mark.parametrize("timeout", [IO_TIMEOUT, 0])
    def test_shutdown_while_configuration_done_is_pending(self, timeout: float) -> None:
        client = DAPClient()
        cancel = client.startup_cancel = threading.Event()
        sock = client.sock = Mock(spec=socket.socket)

        def send(data: memoryview) -> int:
            cancel.set()
            return len(data)

        sock.send.side_effect = send
        # debugpy answers configurationDone before it acts on disconnect.
        sock.recv.side_effect = [_frame({"type": "response", "request_seq": seq, "success": True}) for seq in (1, 2)]
        with pytest.raises(RuntimeError, match="shutting down"):
            client.configuration_done()
        client.disconnect(timeout=timeout)
        sock.sendall.assert_called_once()
        if timeout:
            assert sock.recv.call_count == 2
            assert 0 < sock.settimeout.call_args.args[0] <= 0.25
        else:
            sock.recv.assert_not_called()
        sock.close.assert_called_once()

    def test_slow_setup_keeps_the_request_deadline_and_partial_frame(self, wired, monkeypatch) -> None:
        client, peer = wired
        monkeypatch.setattr("py_debug_mcp.dap_client._STARTUP_POLL", 0.01)
        client.startup_cancel = threading.Event()
        response = _frame({"type": "response", "request_seq": 1, "success": True})
        peer.sendall(response[:-1])
        with ThreadPoolExecutor() as pool:
            request = pool.submit(client.initialize)
            peer.settimeout(5)
            assert peer.recv(1024)
            time.sleep(0.1)
            peer.sendall(response[-1:])
            assert request.result(timeout=5)["success"]

    def test_a_startup_check_that_raises_ends_the_wait(self, wired, monkeypatch) -> None:
        client, peer = wired
        monkeypatch.setattr("py_debug_mcp.dap_client._STARTUP_POLL", 0.01)
        client.startup_cancel = threading.Event()
        gone = threading.Event()

        def check() -> None:
            if gone.is_set():
                raise RuntimeError("the program has exited")

        client.startup_check = check
        peer.settimeout(5)
        with ThreadPoolExecutor() as pool:
            request = pool.submit(client.initialize)
            assert peer.recv(1024)  # The request is out. No answer comes.
            gone.set()
            with pytest.raises(RuntimeError, match="the program has exited"):
                request.result(timeout=5)

    def test_shutdown_is_reported_before_a_failed_startup_check(self, wired) -> None:
        client, _ = wired
        client.startup_cancel = threading.Event()
        client.startup_cancel.set()
        client.startup_check = Mock(side_effect=RuntimeError("the program has exited"))
        with pytest.raises(RuntimeError, match="shutting down"):
            client.initialize()
        client.startup_check.assert_not_called()

    def test_wait_for_event_returns_none_at_the_deadline_on_a_silent_socket(self, wired) -> None:
        client, _ = wired
        started = time.monotonic()
        assert client.wait_for_event("stopped", timeout=0.2) is None
        assert time.monotonic() - started < 5.0

    def test_wait_for_response_raises_at_the_deadline_on_a_silent_socket(self, wired) -> None:
        client, _ = wired
        started = time.monotonic()
        with pytest.raises(TimeoutError, match="seq 7"):
            client.wait_for_response(7, timeout=0.2)
        assert time.monotonic() - started < 5.0

    def test_send_after_a_short_read_deadline_uses_the_io_timeout(self, wired) -> None:
        client, peer = wired
        assert client.wait_for_event("stopped", timeout=0.05) is None
        seq = client.send_request("threads")
        assert client.sock is not None
        assert client.sock.gettimeout() == IO_TIMEOUT
        header, _, body = peer.recv(4096).partition(b"\r\n\r\n")
        assert header.startswith(b"Content-Length: ")
        assert json.loads(body) == {"seq": seq, "type": "request", "command": "threads"}

    @pytest.mark.parametrize("cancelled", [True, False])
    def test_disconnect_notifies_a_writable_peer_even_without_a_reply(self, wired, cancelled: bool) -> None:
        client, peer = wired
        peer.settimeout(2)
        if cancelled:
            client.startup_cancel = threading.Event()
            client.startup_cancel.set()
            client.disconnect()
        else:
            client.disconnect(timeout=0)
        assert client.sock is None
        with peer.makefile("rb") as stream:
            _, _, body = stream.read().partition(b"\r\n\r\n")
        assert json.loads(body) == {"type": "request", "seq": 1, "command": "disconnect", "arguments": {"terminateDebuggee": True}}


class TestFraming:
    def test_partial_message_survives_a_timeout(self, wired) -> None:
        client, peer = wired
        frame = _frame({"type": "event", "event": "stopped", "body": {"threadId": 1}})
        # Stop in the middle of the body, after the header is complete.
        peer.sendall(frame[:-10])
        assert client.wait_for_event("stopped", timeout=0.1) is None
        peer.sendall(frame[-10:])
        event = client.wait_for_event("stopped", timeout=5.0)
        assert event is not None
        assert event["body"]["threadId"] == 1

    def test_partial_header_survives_a_timeout(self, wired) -> None:
        client, peer = wired
        frame = _frame({"type": "event", "event": "stopped", "body": {"threadId": 2}})
        peer.sendall(frame[:8])
        assert client.wait_for_event("stopped", timeout=0.1) is None
        peer.sendall(frame[8:])
        event = client.wait_for_event("stopped", timeout=5.0)
        assert event is not None
        assert event["body"]["threadId"] == 2

    def test_messages_sharing_a_segment_are_all_delivered(self, wired) -> None:
        client, peer = wired
        peer.sendall(
            _frame({"type": "response", "request_seq": 3, "success": True, "command": "threads"})
            + _frame({"type": "event", "event": "thread"})
            + _frame({"type": "event", "event": "stopped", "body": {"threadId": 9}}),
        )
        stopped = client.wait_for_event("stopped", timeout=5.0)
        assert stopped is not None
        assert stopped["body"]["threadId"] == 9
        # The response and the event that arrived first were queued, not dropped.
        assert client.wait_for_response(3, timeout=0.1)["command"] == "threads"
        assert client.wait_for_event("thread", timeout=0.1) is not None

    def test_closed_connection_raises(self, wired) -> None:
        client, peer = wired
        peer.close()
        with pytest.raises(ConnectionError, match="closed"):
            client.wait_for_event("stopped", timeout=5.0)


class TestWaitForAnyEvent:
    def test_returns_the_first_event_of_a_wanted_type(self, wired) -> None:
        client, peer = wired
        peer.sendall(_frame({"type": "event", "event": "thread", "body": {}}) + _frame({"type": "event", "event": "terminated", "body": {}}))

        event = client.wait_for_any_event(("stopped", "terminated"), timeout=2)

        assert event is not None
        assert event["event"] == "terminated"
        # The event that was not wanted stays queued for a later caller.
        assert client.wait_for_event("thread", timeout=0) == {"type": "event", "event": "thread", "body": {}}

    def test_queued_events_are_taken_oldest_first(self, wired) -> None:
        client, peer = wired
        peer.sendall(
            _frame({"type": "event", "event": "stopped", "body": {"threadId": 1}})
            + _frame({"type": "event", "event": "terminated", "body": {}})
            + _frame({"type": "response", "request_seq": 5, "success": True}),
        )
        # Reading up to the response queues both events.
        client.wait_for_response(5, timeout=2)

        first = client.wait_for_any_event(("terminated", "stopped"), timeout=0)
        second = client.wait_for_any_event(("terminated", "stopped"), timeout=0)

        assert (first or {}).get("event") == "stopped"
        assert (second or {}).get("event") == "terminated"

    def test_zero_timeout_returns_none_without_waiting(self, wired) -> None:
        client, _ = wired
        started = time.monotonic()
        assert client.wait_for_any_event(("stopped", "terminated"), timeout=0) is None
        assert time.monotonic() - started < 1.0

    def test_zero_timeout_returns_an_event_that_has_already_arrived(self, wired) -> None:
        """A client that polls must see a stop that is waiting on the connection."""
        client, peer = wired
        stopped = {"type": "event", "event": "stopped", "body": {"threadId": 1}}
        peer.sendall(_frame(stopped))

        assert client.wait_for_any_event(("stopped", "terminated"), timeout=0) == stopped
        assert client.wait_for_any_event(("stopped", "terminated"), timeout=0) is None

    def test_zero_timeout_keeps_a_partial_message_for_the_next_call(self, wired) -> None:
        client, peer = wired
        frame = _frame({"type": "event", "event": "stopped", "body": {"threadId": 4}})
        peer.sendall(frame[:-10])
        assert client.wait_for_event("stopped", timeout=0) is None
        peer.sendall(frame[-10:])
        event = client.wait_for_event("stopped", timeout=0)
        assert event is not None
        assert event["body"]["threadId"] == 4

    def test_checking_for_arrived_events_leaves_the_io_timeout_in_place(self, wired) -> None:
        client, _ = wired
        assert client.wait_for_event("stopped", timeout=0) is None
        assert client.sock is not None
        assert client.sock.gettimeout() == IO_TIMEOUT

    def test_an_event_that_arrived_before_the_peer_closed_is_still_delivered(self, wired) -> None:
        client, peer = wired
        peer.sendall(_frame({"type": "event", "event": "terminated", "body": {}}))
        peer.close()

        event = client.wait_for_any_event(("stopped", "terminated"), timeout=0)

        assert event is not None
        assert event["event"] == "terminated"
        # The close itself is reported by the next read that has to wait.
        with pytest.raises(ConnectionError, match="closed"):
            client.wait_for_any_event(("stopped", "terminated"), timeout=5.0)


def _thread_event(thread_id: int) -> dict[str, Any]:
    return {"type": "event", "event": "thread", "body": {"reason": "started", "threadId": thread_id}}


def _output_event(text: str, category: str = "stdout") -> dict[str, Any]:
    return {"type": "event", "event": "output", "body": {"category": category, "output": text}}


class TestEventBacklog:
    """Events that no caller takes must not pile up for the life of a session."""

    def test_output_events_become_text_and_are_not_queued(self, wired) -> None:
        client, peer = wired
        peer.sendall(
            _frame(_output_event("hit 1\n"))
            + _frame(_output_event("ptvsd", category="telemetry"))
            + _frame(_output_event("hit 2\n"))
            + _frame({"type": "event", "event": "stopped", "body": {"threadId": 1}}),
        )

        assert client.wait_for_event("stopped", timeout=2) is not None

        assert client.output() == "hit 1\nhit 2\n"
        assert client.wait_for_event("output", timeout=0) is None

    def test_output_arriving_while_a_response_is_awaited_is_kept_too(self, wired) -> None:
        client, peer = wired
        peer.sendall(_frame(_output_event("from a logpoint\n")) + _frame({"type": "response", "request_seq": 2, "success": True}))
        client.wait_for_response(2, timeout=2)
        assert client.output() == "from a logpoint\n"

    def test_only_the_end_of_the_output_is_kept(self, wired, monkeypatch) -> None:
        client, peer = wired
        monkeypatch.setattr("py_debug_mcp.dap_client.OUTPUT_TAIL_CHARS", 10)
        peer.sendall(b"".join(_frame(_output_event(text)) for text in ("0123456789", "abc", "de")))

        assert client.wait_for_event("stopped", timeout=0) is None

        assert client.output() == "56789abcde"

    def test_one_long_output_event_is_cut_to_the_limit(self, wired, monkeypatch) -> None:
        client, peer = wired
        monkeypatch.setattr("py_debug_mcp.dap_client.OUTPUT_TAIL_CHARS", 4)
        peer.sendall(_frame(_output_event("0123456789")))
        assert client.wait_for_event("stopped", timeout=0) is None
        assert client.output() == "6789"

    def test_events_nobody_waits_for_are_limited_to_the_newest(self, wired, monkeypatch) -> None:
        client, peer = wired
        monkeypatch.setattr("py_debug_mcp.dap_client.EVENT_BACKLOG", 3)
        peer.sendall(b"".join(_frame(_thread_event(n)) for n in range(8)))
        assert client.wait_for_event("stopped", timeout=0) is None

        kept = []
        while (event := client.wait_for_event("thread", timeout=0)) is not None:
            kept.append(event["body"]["threadId"])

        assert kept == [5, 6, 7]

    def test_events_that_callers_wait_for_are_never_dropped(self, wired, monkeypatch) -> None:
        client, peer = wired
        monkeypatch.setattr("py_debug_mcp.dap_client.EVENT_BACKLOG", 2)
        peer.sendall(
            _frame({"type": "event", "event": "stopped", "body": {"threadId": 1}})
            + b"".join(_frame(_thread_event(n)) for n in range(6))
            + _frame({"type": "event", "event": "terminated", "body": {}}),
        )
        # Read everything without taking any of it.
        assert client.wait_for_event("initialized", timeout=0) is None

        first = client.wait_for_any_event(("stopped", "terminated", "exited"), timeout=0)
        second = client.wait_for_any_event(("stopped", "terminated", "exited"), timeout=0)

        assert (first or {}).get("event") == "stopped"
        assert (second or {}).get("event") == "terminated"


class TestDiscardEvents:
    def test_drops_the_events_of_one_type_that_have_arrived(self, wired) -> None:
        client, peer = wired
        peer.sendall(
            _frame({"type": "event", "event": "stopped", "body": {"threadId": 1}}) + _frame({"type": "response", "request_seq": 5, "success": True}),
        )
        # The first stop is queued while the response is read; the second is still on the connection.
        client.wait_for_response(5, timeout=2)
        peer.sendall(_frame({"type": "event", "event": "stopped", "body": {"threadId": 2}}) + _frame(_thread_event(7)))

        peer.sendall(_frame({"type": "event", "event": "exited", "body": {"exitCode": 0}}))

        assert client.discard_events("stopped", "exited") == 3

        assert client.wait_for_any_event(("stopped", "exited"), timeout=0) is None
        assert client.wait_for_event("thread", timeout=0) == _thread_event(7)

    def test_an_event_that_arrives_afterwards_is_delivered(self, wired) -> None:
        client, peer = wired
        assert client.discard_events("stopped") == 0
        peer.sendall(_frame({"type": "event", "event": "stopped", "body": {"threadId": 3}}))
        event = client.wait_for_event("stopped", timeout=2)
        assert event is not None
        assert event["body"]["threadId"] == 3


class TestStaleStops:
    """A stop that was followed by a ``continued`` event is over and must not be reported."""

    def test_a_queued_stop_is_dropped_when_the_program_runs_on(self, wired) -> None:
        client, peer = wired
        peer.sendall(
            _frame({"type": "event", "event": "stopped", "body": {"reason": "step", "threadId": 1}})
            + _frame({"type": "response", "request_seq": 5, "success": True})
            + _frame({"type": "event", "event": "continued", "body": {"threadId": 1}})
            + _frame({"type": "event", "event": "stopped", "body": {"reason": "breakpoint", "threadId": 1}}),
        )
        # The stop of the step is queued while the response is read.
        client.wait_for_response(5, timeout=2)

        first = client.wait_for_event("stopped", timeout=2)
        second = client.wait_for_event("stopped", timeout=0)

        assert first is not None
        assert first["body"]["reason"] == "breakpoint"
        assert second is None

    def test_waiting_for_the_continued_event_drops_the_stop_before_it(self, wired) -> None:
        client, peer = wired
        peer.sendall(
            _frame({"type": "event", "event": "stopped", "body": {"reason": "goto", "threadId": 1}})
            + _frame({"type": "event", "event": "continued", "body": {"threadId": 1}}),
        )

        assert client.wait_for_event("continued", timeout=2) is not None

        assert client.wait_for_event("stopped", timeout=0) is None

    def test_a_stop_after_the_continued_event_is_kept(self, wired) -> None:
        client, peer = wired
        peer.sendall(
            _frame({"type": "event", "event": "continued", "body": {"threadId": 1}})
            + _frame({"type": "event", "event": "stopped", "body": {"reason": "step", "threadId": 1}}),
        )
        # Read both without taking the stop.
        assert client.wait_for_event("continued", timeout=2) is not None
        assert client.wait_for_event("initialized", timeout=0) is None

        event = client.wait_for_event("stopped", timeout=0)

        assert event is not None
        assert event["body"]["reason"] == "step"


def _stopped(reason: str = "breakpoint", *, thread_id: int = 1) -> bytes:
    return _frame({"type": "event", "event": "stopped", "body": {"reason": reason, "threadId": thread_id, "allThreadsStopped": True}})


def _continued(*, thread_id: int = 1, all_threads: bool | None = True) -> bytes:
    body = {"threadId": thread_id}
    if all_threads is not None:
        body["allThreadsContinued"] = all_threads
    return _frame({"type": "event", "event": "continued", "body": body})


def _reply(seq: int, **body: Any) -> bytes:
    return _frame({"type": "response", "request_seq": seq, "success": True, "body": body})


class TestEvaluationReferences:
    def test_resume_during_stack_trace_discards_the_frames(self, wired) -> None:
        client, peer = wired
        wait = client.wait_for_response

        def resume(seq):
            peer.sendall(_continued() + _reply(seq, stackFrames=[{"id": 11}]))
            return wait(seq)

        with patch.object(client, "wait_for_response", side_effect=resume), pytest.raises(RuntimeError, match="expired"):
            client.stack_trace(1)
        with patch.object(client, "send_request", side_effect=AssertionError), pytest.raises(RuntimeError, match="stale"):
            client.variables(11)

    def test_stack_trace_after_a_step_that_finished_unread(self, wired) -> None:
        client, peer = wired
        peer.sendall(_reply(1, stackFrames=[{"id": 11}]))
        client.stack_trace(1)
        # The thread resumed and stopped again before this request.
        peer.sendall(_continued() + _stopped("step") + _reply(2, stackFrames=[{"id": 11}]))
        assert client.stack_trace(1)["body"]["stackFrames"] == [{"id": 11}]
        peer.sendall(_reply(3, scopes=[]))
        client.scopes(11, require_current=True)

    def test_a_complete_stack_needs_only_one_request(self, wired) -> None:
        client, peer = wired
        # Answer an unexpected second request too so the assertion fails without a timeout.
        peer.sendall(_reply(1, stackFrames=[{"id": 11}], totalFrames=1) + _reply(2, stackFrames=[]))
        with patch.object(client, "send_request", wraps=client.send_request) as send:
            client.stack_trace(1)
        send.assert_called_once_with("stackTrace", {"threadId": 1, "startFrame": 0, "levels": 20})

    def test_frames_on_both_pages_are_current(self, wired) -> None:
        client, peer = wired
        peer.sendall(_reply(1, stackFrames=[{"id": 11}], totalFrames=3) + _reply(2, stackFrames=[{"id": 12}, {"id": 13}]))
        with patch.object(client, "send_request", wraps=client.send_request) as send:
            # The caller still gets the page it asked for.
            assert client.stack_trace(1)["body"]["stackFrames"] == [{"id": 11}]
        assert send.call_args_list[1].args == ("stackTrace", {"threadId": 1, "startFrame": 1})
        for seq, frame_id in enumerate((11, 12, 13), start=3):
            peer.sendall(_reply(seq, scopes=[]))
            client.scopes(frame_id, require_current=True)

    def test_a_failed_read_of_deeper_frames_leaves_them_unknown(self, wired) -> None:
        client, peer = wired
        failed = _frame({"type": "response", "request_seq": 2, "success": False, "message": "Thread is not paused"})
        peer.sendall(_reply(1, stackFrames=[{"id": 11}], totalFrames=2) + failed + _reply(3, scopes=[]))
        client.stack_trace(1)
        client.scopes(11, require_current=True)
        with patch.object(client, "send_request", side_effect=AssertionError), pytest.raises(RuntimeError, match="expired frame_id"):
            client.scopes(12, require_current=True)

    def test_read_the_frames_of_stops_that_no_caller_collected(self, wired) -> None:
        client, peer = wired
        with patch.object(client, "send_request", side_effect=AssertionError):
            client.read_pending_stacks()  # still running
        peer.sendall(_stopped(thread_id=1) + _stopped(thread_id=2))
        peer.sendall(_reply(1, stackFrames=[{"id": 11}]) + _reply(2, stackFrames=[{"id": 21}]))
        client.read_pending_stacks()
        with patch.object(client, "send_request", side_effect=AssertionError):
            client.read_pending_stacks()  # both stacks are known
        for seq, frame in ((3, 11), (4, 21)):
            peer.sendall(_reply(seq, scopes=[]))
            client.scopes(frame, require_current=True)
        # Only the thread that stepped needs another request.
        peer.sendall(_continued(thread_id=2, all_threads=False) + _stopped("step", thread_id=2) + _reply(5, stackFrames=[{"id": 22}]))
        with patch.object(client, "send_request", wraps=client.send_request) as send:
            client.read_pending_stacks()
        send.assert_called_once_with("stackTrace", {"threadId": 2, "startFrame": 0, "levels": 20})
        with patch.object(client, "send_request", side_effect=AssertionError), pytest.raises(RuntimeError, match="expired frame_id"):
            client.scopes(21, require_current=True)

    def test_a_failed_stack_request_leaves_the_frame_unknown(self, wired) -> None:
        client, peer = wired
        peer.sendall(_stopped() + _frame({"type": "response", "request_seq": 1, "success": False, "message": "Thread is not paused"}))
        client.read_pending_stacks()
        with patch.object(client, "send_request", side_effect=AssertionError), pytest.raises(RuntimeError, match="expired frame_id"):
            client.scopes(11, require_current=True)

    def test_resume_during_membership_check_prevents_assignment(self, wired) -> None:
        client, peer = wired
        peer.sendall(_reply(1, stackFrames=[{"id": 11}]))
        client.stack_trace(1)
        wait = client.wait_for_response

        def resume(seq, **kwargs):
            peer.sendall(_continued() + _reply(seq, result="True"))
            return wait(seq, **kwargs)

        with (
            patch.object(client, "wait_for_response", side_effect=resume),
            patch.object(client, "send_request", wraps=client.send_request) as send,
            pytest.raises(RuntimeError, match="expired"),
        ):
            client.set_variable(11, "rate", "7")
        assert [call.args[0] for call in send.call_args_list] == ["evaluate"]

    def test_resume_during_assignment_preserves_the_value_without_a_stale_handle(self, wired) -> None:
        client, peer = wired
        peer.sendall(_reply(1, stackFrames=[{"id": 11}]) + _reply(2, variables=[{"name": "items", "variablesReference": 12}]))
        client.stack_trace(1)
        client.variables(11)
        wait = client.wait_for_response

        def resume(seq):
            peer.sendall(_continued() + _reply(seq, value="[2]", variablesReference=23))
            return wait(seq)

        with patch.object(client, "wait_for_response", side_effect=resume):
            assert client.set_variable(12, "0", "[2]")["body"] == {"value": "[2]"}
        with patch.object(client, "send_request", side_effect=AssertionError), pytest.raises(RuntimeError, match="stale"):
            client.variables(23)

    def test_writable_alias_does_not_authorize_a_write_on_another_thread(self, wired) -> None:
        client, peer = wired
        peer.sendall(_reply(1, stackFrames=[{"id": 11}]) + _reply(2, variables=[{"name": "shared", "variablesReference": 42}]))
        client.stack_trace(1)
        client.variables(11)
        peer.sendall(_reply(3, stackFrames=[{"id": 21}]) + _reply(4, result="[1]", variablesReference=42))
        client.stack_trace(2)
        client.evaluate("items.pop()", 21)
        with patch.object(client, "send_request", side_effect=AssertionError), pytest.raises(RuntimeError, match="read-only"):
            client.set_variable(42, "0", "7")
        peer.sendall(_continued(thread_id=2, all_threads=False) + _reply(5, value="7"))
        assert client.set_variable(42, "0", "7")["body"]["value"] == "7"

    def test_evaluation_makes_an_index_read_only_in_every_thread(self, wired) -> None:
        client, peer = wired
        listing = _reply(2, variables=[{"name": "marker", "variablesReference": 12}]) + _reply(3, variables=[{"name": "0", "variablesReference": 42}])
        peer.sendall(_reply(1, stackFrames=[{"id": 11}]) + listing)
        client.stack_trace(1)
        client.variables(11)
        client.variables(12)
        peer.sendall(_reply(4, stackFrames=[{"id": 21}]) + _reply(5, result="[[1]]", variablesReference=42))
        client.stack_trace(2)
        client.evaluate("shared.pop(0)", 21)
        # marker[0] names the next element now, also after thread 2 resumes.
        peer.sendall(_continued(thread_id=2, all_threads=False))
        with patch.object(client, "send_request", side_effect=AssertionError), pytest.raises(RuntimeError, match="read-only"):
            client.set_variable(42, "0", "[[99]]")
        # A fresh listing names the element that is first now.
        peer.sendall(_reply(6, variables=[{"name": "0", "variablesReference": 43}]) + _reply(7, value="[[99]]"))
        client.variables(12)
        assert client.set_variable(43, "0", "[[99]]")["body"]["value"] == "[[99]]"
        with patch.object(client, "send_request", side_effect=AssertionError), pytest.raises(RuntimeError, match="read-only"):
            client.set_variable(42, "0", "[[99]]")

    def test_evaluation_keeps_a_name_writable_but_not_an_index(self, wired) -> None:
        client, peer = wired
        listed = [{"name": "items", "variablesReference": 12}, {"name": "last", "variablesReference": 14}]
        peer.sendall(_reply(1, stackFrames=[{"id": 11}]) + _reply(2, variables=listed) + _reply(3, variables=[{"name": "0", "variablesReference": 13}]))
        client.stack_trace(1)
        client.variables(11)
        client.variables(12)
        # debugpy returns each object under the number and path it already has.
        peer.sendall(_reply(4, result="[1]", variablesReference=13) + _reply(5, result="[2]", variablesReference=14))
        client.evaluate("items.pop(0)", 11)
        client.evaluate("items.pop()", 11)
        with patch.object(client, "send_request", side_effect=AssertionError), pytest.raises(RuntimeError, match="read-only"):
            client.set_variable(13, "0", "9")
        peer.sendall(_reply(6, value="9"))
        assert client.set_variable(14, "0", "9")["body"]["value"] == "9"
        # Listing the container again gives its entry a current path.
        peer.sendall(_reply(7, variables=[{"name": "0", "variablesReference": 13}]) + _reply(8, value="9"))
        client.variables(12)
        assert client.set_variable(13, "0", "9")["body"]["value"] == "9"

    def test_an_assigned_variable_keeps_its_name_as_the_path(self, wired) -> None:
        client, peer = wired
        peer.sendall(_reply(1, stackFrames=[{"id": 11}]) + _reply(2, result="True") + _reply(3, value="[[1]]", variablesReference=12))
        client.stack_trace(1)
        assert client.set_variable(11, "last", "[[1]]")["body"]["variablesReference"] == 12
        peer.sendall(_reply(4, result="[[1]]", variablesReference=12) + _reply(5, value="[7]"))
        client.evaluate("last", 11)
        assert client.set_variable(12, "0", "[7]")["body"]["value"] == "[7]"

    def test_children_of_an_evaluated_value_omit_the_expression(self, evaluated) -> None:
        client, peer = evaluated
        child = {"name": "0", "value": "3", "evaluateName": "items.pop()[0]", "variablesReference": 0}
        peer.sendall(_reply(4, variables=[dict(child)]) + _reply(5, variables=[dict(child, evaluateName="items")]))
        assert client.variables(22)["body"]["variables"] == [{"name": "0", "value": "3", "variablesReference": 0}]
        assert client.variables(21)["body"]["variables"][0]["evaluateName"] == "items"

    def test_a_variable_that_holds_a_frame_keeps_the_frame_current(self, wired) -> None:
        client, peer = wired
        peer.sendall(_reply(1, stackFrames=[{"id": 11}, {"id": 12}]) + _reply(2, variables=[{"name": "caller", "variablesReference": 12}]))
        client.stack_trace(1)
        client.variables(11)
        peer.sendall(_reply(3, scopes=[{"name": "Locals", "variablesReference": 13}]) + _reply(4, result="True") + _reply(5, value="5"))
        assert client.scopes(12, require_current=True)["body"]["scopes"]
        with patch.object(client, "send_request", wraps=client.send_request) as send:
            client.set_variable(12, "n", "5")
        assert [request.args[0] for request in send.call_args_list] == ["evaluate", "setExpression"]

    @pytest.mark.parametrize(("first", "last"), [(2, 1), (1, 2)])
    def test_shared_value_and_children_survive_until_the_last_owner_resumes(self, wired, first, last) -> None:
        client, peer = wired
        for tid in (1, 2):
            peer.sendall(_stopped(thread_id=tid) + _reply(2 * tid - 1, stackFrames=[{"id": 10 * tid}]))
            client.stack_trace(tid)
            peer.sendall(_reply(2 * tid, result="[[3]]", variablesReference=42))
            client.evaluate("shared", 10 * tid)
        peer.sendall(_reply(5, variables=[{"name": "0", "variablesReference": 43}]))
        client.variables(42)
        peer.sendall(_continued(thread_id=first, all_threads=False) + _reply(6, variables=[{"name": "0", "value": "3"}]))
        assert client.variables(43)["body"]["variables"][0]["value"] == "3"
        peer.sendall(_reply(7, variables=[{"name": "0", "variablesReference": 43}]))
        client.variables(42)
        peer.sendall(_continued(thread_id=last, all_threads=False))
        with patch.object(client, "send_request", side_effect=AssertionError):
            for ref in (42, 43):
                with pytest.raises(RuntimeError, match="stale"):
                    client.variables(ref)

    def test_a_listing_fails_when_one_of_two_owners_resumes(self, wired) -> None:
        client, peer = wired
        for tid in (1, 2):
            peer.sendall(_stopped(thread_id=tid) + _reply(2 * tid - 1, stackFrames=[{"id": 10 * tid}]))
            client.stack_trace(tid)
            peer.sendall(_reply(2 * tid, result="[[3]]", variablesReference=42))
            client.evaluate("shared", 10 * tid)
        wait = client.wait_for_response

        def resume(seq):
            peer.sendall(_continued(thread_id=2, all_threads=False) + _reply(seq, variables=[{"name": "0", "variablesReference": 43}]))
            return wait(seq)

        # debugpy registers the children with one owner and does not say which.
        with patch.object(client, "wait_for_response", side_effect=resume), pytest.raises(RuntimeError, match="Retry if another paused thread"):
            client.variables(42)
        with patch.object(client, "send_request", side_effect=AssertionError), pytest.raises(RuntimeError, match="stale"):
            client.variables(43)
        # The thread that is still paused can list the value again.
        peer.sendall(_reply(6, variables=[{"name": "0", "variablesReference": 43}]) + _reply(7, variables=[{"name": "0", "value": "3"}]))
        client.variables(42)
        assert client.variables(43)["body"]["variables"][0]["value"] == "3"

    @pytest.mark.parametrize("first", [1, 2])
    def test_an_assigned_value_is_recorded_for_every_owner(self, wired, first) -> None:
        client, peer = wired
        for tid in (1, 2):
            listing = _reply(2 * tid, variables=[{"name": "shared", "variablesReference": 42}])
            peer.sendall(_stopped(thread_id=tid) + _reply(2 * tid - 1, stackFrames=[{"id": 10 * tid}]) + listing)
            client.stack_trace(tid)
            client.variables(10 * tid)
        peer.sendall(_reply(5, value="[5]", variablesReference=44))
        assert client.set_variable(42, "0", "[5]")["body"]["variablesReference"] == 44
        # Either thread can resume. The other still holds the new entry.
        peer.sendall(_continued(thread_id=first, all_threads=False) + _reply(6, variables=[{"name": "0", "value": "5"}]))
        assert client.variables(44)["body"]["variables"][0]["value"] == "5"

    def test_a_partial_resume_retires_a_value_without_a_known_thread(self, wired) -> None:
        client, peer = wired
        peer.sendall(_reply(1, result="[3]", variablesReference=12) + _reply(2, variables=[]))
        client.evaluate("items", 11)
        client.variables(12)
        peer.sendall(_continued(thread_id=2, all_threads=False))
        with patch.object(client, "send_request", side_effect=AssertionError), pytest.raises(RuntimeError, match="stale"):
            client.variables(12)

    @pytest.fixture
    def evaluated(self, wired) -> tuple[DAPClient, socket.socket]:
        client, peer = wired
        peer.sendall(_reply(1, stackFrames=[{"id": 21}]))
        client.stack_trace(2)
        peer.sendall(_reply(2, result="[[3]]", variablesReference=22))
        client.evaluate("items", 21)
        peer.sendall(_reply(3, variables=[{"name": "0", "variablesReference": 23}]))
        client.variables(22)
        return client, peer

    def test_children_follow_the_frame_thread_through_partial_resumes(self, evaluated) -> None:
        client, peer = evaluated
        peer.sendall(_continued(thread_id=1, all_threads=False) + _reply(4, variables=[{"name": "0", "value": "3"}]))
        assert client.variables(23)["body"]["variables"][0]["value"] == "3"
        peer.sendall(_continued(thread_id=2, all_threads=False))
        with patch.object(client, "send_request", side_effect=AssertionError):
            for ref in (22, 23):
                with pytest.raises(RuntimeError, match="stale"):
                    client.variables(ref)

    @pytest.mark.parametrize("motion", ["continue_execution", "step_over", "goto", "terminated", "thread_exit", "disconnect"])
    def test_retire_the_value_and_children(self, evaluated, motion) -> None:
        client, peer = evaluated
        if motion == "terminated":
            peer.sendall(_frame({"type": "event", "event": "terminated"}))
        elif motion == "thread_exit":
            peer.sendall(_frame({"type": "event", "event": "thread", "body": {"reason": "exited", "threadId": 2}}))
        elif motion == "disconnect":
            client.disconnect(notify=False)
        else:
            peer.sendall(_reply(4))
            if motion == "goto":
                client.goto(2, 5)
            else:
                getattr(client, motion)(2)
        with patch.object(client, "send_request", side_effect=AssertionError):
            for ref in (22, 23):
                with pytest.raises(RuntimeError, match="stale"):
                    client.variables(ref)
                with pytest.raises(RuntimeError, match="unknown variables_reference"):
                    client.set_variable(ref, "0", "4")

    @pytest.mark.parametrize("tracked", [True, False])
    def test_resume_during_evaluation_keeps_only_the_display_data(self, wired, tracked) -> None:
        client, peer = wired
        if tracked:
            peer.sendall(_reply(1, stackFrames=[{"id": 11}]))
            client.stack_trace(1)
        peer.sendall(_continued() + _reply(2 if tracked else 1, result="[3]", type="list", variablesReference=12))
        assert client.evaluate("items.pop()", 11)["body"] == {"result": "[3]", "type": "list"}
        with patch.object(client, "send_request", side_effect=AssertionError), pytest.raises(RuntimeError, match="stale"):
            client.variables(12)

    def test_resume_during_scopes_without_a_stack_trace(self, wired) -> None:
        client, peer = wired
        peer.sendall(_continued() + _reply(1, scopes=[{"name": "Locals", "variablesReference": 12}]))
        with pytest.raises(RuntimeError, match="expired"):
            client.scopes(11)

    def test_other_scopes_remain_readable_and_scalars_are_not_expandable(self, wired) -> None:
        client, peer = wired
        peer.sendall(_reply(1, scopes=[{"name": "Registers", "variablesReference": 8}]))
        client.scopes(2)
        peer.sendall(_reply(2, variables=[]))
        assert client.variables(8)["body"]["variables"] == []
        peer.sendall(_reply(3, result="3", variablesReference=0))
        client.evaluate("3", 2)
        with patch.object(client, "send_request", side_effect=AssertionError), pytest.raises(RuntimeError, match="positive"):
            client.variables(0)

    def test_refreshing_another_thread_keeps_the_previous_locals_hint(self, wired) -> None:
        client, peer = wired
        scopes = [{"name": "Locals", "variablesReference": 22}]
        peer.sendall(_reply(1, stackFrames=[{"id": 21}]) + _reply(2, scopes=scopes))
        client.stack_trace(2)
        client.scopes(21)
        peer.sendall(_continued() + _stopped())
        assert client.wait_for_event("stopped", timeout=2)
        peer.sendall(_reply(3, stackFrames=[{"id": 11}]) + _reply(4, stackFrames=[{"id": 21}]))
        client.stack_trace(1)
        client.stack_trace(2)
        peer.sendall(_reply(5, scopes=scopes) + _reply(6, variables=[{"name": "n", "value": "7"}]))
        assert client.variables(22)["body"]["variables"][0]["value"] == "7"

    def test_old_scope_needs_confirmation_even_when_the_frame_id_is_reused(self, wired) -> None:
        client, peer = wired
        peer.sendall(_reply(1, stackFrames=[{"id": 11}]) + _reply(2, scopes=[{"name": "Locals", "variablesReference": 12}]))
        client.stack_trace(1)
        client.scopes(11)
        peer.sendall(_continued() + _stopped())
        assert client.wait_for_event("stopped", timeout=2)
        peer.sendall(_reply(3, stackFrames=[{"id": 11}]))
        client.stack_trace(1)
        peer.sendall(_reply(4, scopes=[{"name": "Locals", "variablesReference": 13}]))
        with patch.object(client, "send_request", wraps=client.send_request) as send, pytest.raises(RuntimeError, match="stale"):
            client.variables(12)
        send.assert_called_once_with("scopes", {"frameId": 11})

    def test_resume_during_expansion_cannot_restore_children(self, evaluated) -> None:
        client, peer = evaluated

        def reply_then_resume(seq):
            peer.sendall(_reply(seq, variables=[{"variablesReference": 24}]) + _continued())
            return wait(seq)

        wait = client.wait_for_response
        with patch.object(client, "wait_for_response", side_effect=reply_then_resume), pytest.raises(RuntimeError, match="expired"):
            client.variables(23)
        with patch.object(client, "send_request", side_effect=AssertionError), pytest.raises(RuntimeError, match="stale"):
            client.variables(24)


class TestExceptionInfo:
    @pytest.fixture
    def paused(self, wired) -> tuple[DAPClient, socket.socket]:
        client, peer = wired
        peer.sendall(_reply(1, supportsExceptionInfoRequest=True) + _stopped("exception"))
        client.initialize()
        assert client.wait_until_paused(2)
        return client, peer

    @pytest.mark.parametrize("capabilities", [{}, {"supportsExceptionInfoRequest": False}])
    def test_unsupported_adapter_keeps_the_pause(self, wired, capabilities) -> None:
        client, peer = wired
        peer.sendall(_reply(1, **capabilities) + _stopped("exception"))
        client.initialize()
        with patch.object(client, "send_request") as send, pytest.raises(RuntimeError, match="does not support exceptionInfo"):
            client.exception_info(1)
        send.assert_not_called()
        assert client.wait_for_event("stopped", timeout=2) == client.current_stop

    def test_selects_the_exception_thread_even_after_another_stop(self, paused) -> None:
        client, peer = paused
        other = _frame({"type": "event", "event": "stopped", "body": {"reason": "breakpoint", "threadId": 2}})
        peer.sendall(other + _reply(2, exceptionId="ValueError", breakMode="always"))
        with patch.object(client, "send_request", wraps=client.send_request) as send:
            for thread_id in (2, 999):
                with pytest.raises(RuntimeError, match=f"Thread {thread_id} is not paused on an exception"):
                    client.exception_info(thread_id)
            assert client.exception_info(1)["body"] == {"exceptionId": "ValueError", "breakMode": "always"}
            send.assert_called_once_with("exceptionInfo", {"threadId": 1})
        assert client.current_stop["body"]["threadId"] == 2
        assert client.wait_for_event("stopped", timeout=0)["body"]["threadId"] == 1
        assert client.wait_for_event("stopped", timeout=0) == client.current_stop

    def test_capability_change_takes_effect_while_paused(self, paused) -> None:
        client, peer = paused
        capabilities = {"supportsExceptionInfoRequest": False}
        peer.sendall(_frame({"type": "event", "event": "capabilities", "body": {"capabilities": capabilities}}))
        with pytest.raises(RuntimeError, match="does not support exceptionInfo"):
            client.exception_info(1)

    @pytest.mark.parametrize("update", [{}, {"supportsExceptionInfoRequest": None}])
    def test_partial_capabilities_preserve_exception_support(self, paused, update) -> None:
        client, peer = paused
        peer.sendall(_frame({"type": "event", "event": "capabilities", "body": {"capabilities": update}}))
        peer.sendall(_reply(2, exceptionId="KeyError", breakMode="always"))
        assert client.exception_info(1)["body"]["exceptionId"] == "KeyError"

    @pytest.mark.parametrize("message", ["x" * 61, "é" * 11, "\udcff" * 11, "🐍" * 6])
    def test_large_debugpy_message_refuses_lookup_without_losing_the_stop(self, wired, monkeypatch, message) -> None:
        client, peer = wired
        monkeypatch.setattr("py_debug_mcp.dap_client._DEBUGPY_MESSAGE_BYTES", 60)
        peer.sendall(_reply(1, supportsExceptionInfoRequest=True) + _frame({"type": "event", "event": "debugpyWaitingForServer"}))
        client.initialize()
        body = {"reason": "exception", "threadId": 1, "description": message}
        peer.sendall(_frame({"type": "event", "event": "stopped", "body": body}))
        assert client.wait_until_paused(2)
        with patch.object(client, "send_request") as send, pytest.raises(RuntimeError, match=r"too large.*get_stack_trace"):
            client.exception_info(1)
        send.assert_not_called()
        assert client.wait_for_event("stopped", timeout=0)["body"] == body

        # A later exception on this thread fits exactly after JSON escaping.
        body["description"] = "é" * 10
        peer.sendall(_continued() + _frame({"type": "event", "event": "stopped", "body": body}) + _reply(2, exceptionId="OSError", breakMode="always"))
        assert client.exception_info(1)["body"]["exceptionId"] == "OSError"

    @pytest.mark.parametrize("collected", [True, False])
    def test_redundant_pause_preserves_exception_until_the_thread_moves(self, paused, collected) -> None:
        client, peer = paused
        if collected:
            assert client.wait_for_event("stopped", timeout=0)
        peer.sendall(_reply(2) + _stopped("pause") + _reply(3, exceptionId="ValueError", breakMode="unhandled"))
        client.pause(1)
        assert client.exception_info(1)["body"]["exceptionId"] == "ValueError"
        if not collected:
            assert client.wait_for_event("stopped", timeout=0)["body"]["reason"] == "exception"
        assert client.wait_for_event("stopped", timeout=0)["body"]["reason"] == "pause"

        peer.sendall(_continued(all_threads=False) + _stopped("pause"))
        assert client.wait_for_event("continued", timeout=2)
        with pytest.raises(RuntimeError, match="not paused on an exception"):
            client.exception_info(1)

    @pytest.mark.parametrize(
        "event",
        [
            _continued(),
            _stopped("step"),
            _frame({"type": "event", "event": "thread", "body": {"reason": "exited", "threadId": 1}}),
            _frame({"type": "event", "event": "terminated"}),
        ],
    )
    def test_retired_pause_cannot_supply_a_traceback(self, paused, event) -> None:
        client, peer = paused
        peer.sendall(event)
        with patch.object(client, "send_request") as send, pytest.raises(RuntimeError, match="not paused on an exception"):
            client.exception_info(1)
        send.assert_not_called()

    def test_fast_stop_before_resume_reply_is_a_new_exception(self, paused) -> None:
        client, peer = paused
        peer.sendall(_continued() + _stopped("exception") + _reply(2))
        client.continue_execution(1)
        peer.sendall(_reply(3, exceptionId="KeyError", breakMode="always"))
        assert client.exception_info(1)["body"]["exceptionId"] == "KeyError"
        peer.sendall(_reply(4))
        client.step_over(1)
        with pytest.raises(RuntimeError, match="not paused on an exception"):
            client.exception_info(1)

    def test_partial_resume_preserves_the_other_exception(self, paused) -> None:
        client, peer = paused
        peer.sendall(_frame({"type": "event", "event": "stopped", "body": {"reason": "exception", "threadId": 2}}))
        client.poll()
        peer.sendall(_reply(2, allThreadsContinued=False))
        client.continue_execution(1)
        with pytest.raises(RuntimeError, match="not paused on an exception"):
            client.exception_info(1)
        peer.sendall(_reply(3, exceptionId="KeyError", breakMode="always"))
        assert client.exception_info(2)["body"]["exceptionId"] == "KeyError"

    def test_partial_continue_keeps_new_stop_and_other_threads_stop(self, paused) -> None:
        client, peer = paused
        peer.sendall(_stopped(thread_id=2))
        client.poll()
        # Thread 1 stops again before the reply, without a continued event.
        peer.sendall(_stopped("exception") + _reply(2, allThreadsContinued=False))
        client.continue_execution(1)
        assert client.wait_for_event("stopped", timeout=0)["body"]["threadId"] == 2
        assert client.wait_for_event("stopped", timeout=0) is client.current_stop
        assert client.wait_for_event("stopped", timeout=0) is None

    @pytest.mark.parametrize("all_threads", [None, True, False])
    def test_continued_event_on_another_thread(self, paused, all_threads) -> None:
        client, peer = paused
        peer.sendall(_continued(thread_id=2, all_threads=all_threads))
        assert client.wait_for_event("continued", timeout=2)
        if all_threads is False:
            peer.sendall(_reply(2, exceptionId="KeyError", breakMode="always"))
            assert client.exception_info(1)["body"]["exceptionId"] == "KeyError"
            assert client.wait_for_event("stopped", timeout=0) == client.current_stop
        else:
            assert client.current_stop is None
            assert client.execution_state == "running"
            assert client.wait_for_event("stopped", timeout=0) is None
            with patch.object(client, "send_request") as send, pytest.raises(RuntimeError, match="not paused on an exception"):
                client.exception_info(1)
            send.assert_not_called()

    def test_continue_reply_without_a_flag_retires_other_exceptions(self, paused) -> None:
        client, peer = paused
        peer.sendall(_reply(2))
        client.continue_execution(2)
        with pytest.raises(RuntimeError, match="not paused on an exception"):
            client.exception_info(1)

    def test_connection_loss_retires_the_exception(self, paused) -> None:
        client, peer = paused
        peer.close()
        with pytest.raises(RuntimeError, match="not paused on an exception"):
            client.exception_info(1)

    def test_stop_without_a_thread_id_cannot_authorize_a_lookup(self, wired) -> None:
        client, peer = wired
        peer.sendall(_reply(1, supportsExceptionInfoRequest=True) + _frame({"type": "event", "event": "stopped", "body": {"reason": "exception"}}))
        client.initialize()
        assert client.wait_until_paused(2)
        with pytest.raises(RuntimeError, match="not paused on an exception"):
            client.exception_info(1)

    @pytest.mark.parametrize("response_first", [True, False])
    def test_another_exception_on_the_same_thread_invalidates_the_reply(self, paused, response_first) -> None:
        client, peer = paused
        wait = client.wait_for_response

        def receive(seq: int):
            response = _reply(2, exceptionId="Old", breakMode="always")
            motion = _continued() + _stopped("exception")
            peer.sendall(response + motion if response_first else motion + response)
            return wait(seq, timeout=2)

        with patch.object(client, "wait_for_response", side_effect=receive), pytest.raises(RuntimeError, match="stop on thread 1 changed"):
            client.exception_info(1)
        assert client.wait_for_event("stopped", timeout=0) == client.current_stop

    @pytest.mark.parametrize(
        ("reply", "error"),
        [
            (_frame({"type": "response", "request_seq": 2, "success": False, "message": "unknown thread"}), "unknown thread"),
            (_reply(2), "incomplete exceptionInfo"),
            (_reply(2, exceptionId="ValueError"), "incomplete exceptionInfo"),
            (_reply(2, exceptionId="ValueError", breakMode=1), "incomplete exceptionInfo"),
        ],
    )
    def test_failed_lookup_leaves_the_exception_queued(self, paused, reply, error) -> None:
        client, peer = paused
        peer.sendall(reply)
        with pytest.raises(RuntimeError, match=error):
            client.exception_info(1)
        assert client.wait_for_event("stopped", timeout=0) == client.current_stop

    @pytest.mark.parametrize("step", ["step_over", "step_in", "step_out"])
    def test_step_without_continued_retires_other_thread(self, paused, step) -> None:
        client, peer = paused
        peer.sendall(_reply(2))
        getattr(client, step)(2)
        with patch.object(client, "send_request") as send, pytest.raises(RuntimeError, match="not paused on an exception"):
            client.exception_info(1)
        send.assert_not_called()
        assert client.current_stop is None
        assert client.execution_state == "running"
        assert client.wait_for_event("stopped", timeout=0) is None

    @pytest.fixture(params=["current", "partial"])
    def blocked_worker(self, paused, request: pytest.FixtureRequest) -> tuple[DAPClient, socket.socket]:
        client, peer = paused
        peer.sendall(_frame({"type": "event", "event": "debugpyWaitingForServer"}))
        if request.param == "partial":
            peer.sendall(_stopped(thread_id=2) + _continued(thread_id=2, all_threads=False))
            client.poll()
            assert client.current_stop is None
            assert client.execution_state == "partial"
        return client, peer

    @pytest.mark.parametrize("pause_thread", [None, 1, 3], ids=["unchanged", "worker-pauses", "third-thread-pauses"])
    def test_debugpy_acknowledging_a_blocked_step_leaves_the_worker_inspectable(self, blocked_worker, pause_thread) -> None:
        client, peer = blocked_worker
        pause = _stopped("pause", thread_id=pause_thread) if pause_thread is not None else b""
        peer.sendall(_reply(2) + pause)
        client.step_over(2)
        assert client.wait_until_paused(0)
        peer.sendall(_reply(3, exceptionId="KeyError", breakMode="always"))
        assert client.exception_info(1)["body"]["exceptionId"] == "KeyError"
        assert client.wait_for_event("stopped", timeout=0)["body"]["reason"] == "exception"
        if pause_thread is not None:
            body = client.wait_for_event("stopped", timeout=0)["body"]
            assert (body["reason"], body["threadId"]) == ("pause", pause_thread)
        peer.sendall(_continued(thread_id=2))
        with pytest.raises(RuntimeError, match="not paused on an exception"):
            client.exception_info(1)

    def test_a_delayed_worker_pause_cannot_hide_a_completed_step(self, blocked_worker) -> None:
        client, peer = blocked_worker
        stepped = _stopped("step", thread_id=2)
        peer.sendall(stepped + _reply(2) + _stopped("pause"))
        client.step_over(2)
        with patch.object(client, "send_request") as send, pytest.raises(RuntimeError, match="not paused on an exception"):
            client.exception_info(1)
        send.assert_not_called()
        assert client.wait_for_event("stopped", timeout=0)["body"]["reason"] == "step"
        assert client.wait_for_event("stopped", timeout=0)["body"]["reason"] == "pause"

    @pytest.mark.parametrize("response_first", [True, False])
    def test_explicit_partial_step_keeps_the_other_exception(self, paused, response_first) -> None:
        client, peer = paused
        partial = _continued(thread_id=2, all_threads=False)
        peer.sendall(_reply(2) + partial if response_first else partial + _reply(2))
        client.step_in(2)
        peer.sendall(_reply(3, exceptionId="ValueError", breakMode="always"))
        assert client.exception_info(1)["body"]["exceptionId"] == "ValueError"
        assert client.wait_for_event("stopped", timeout=0) == client.current_stop

    @pytest.mark.parametrize("response_first", [True, False])
    def test_step_without_continued_keeps_only_the_new_exception(self, paused, response_first) -> None:
        client, peer = paused
        stop = _stopped("exception")
        peer.sendall(_reply(2) + stop if response_first else stop + _reply(2))
        client.step_out(1)
        peer.sendall(_reply(3, exceptionId="KeyError", breakMode="always"))
        assert client.exception_info(1)["body"]["exceptionId"] == "KeyError"
        assert client.wait_for_event("stopped", timeout=0) == client.current_stop
        assert client.wait_for_event("stopped", timeout=0) is None


class TestWaitUntilPaused:
    """The client follows the debugger's ``stopped`` and ``continued`` events to know whether the program is paused."""

    def test_a_program_that_has_not_stopped_yet_is_not_paused(self, wired) -> None:
        client, _ = wired
        started = time.monotonic()

        assert client.wait_until_paused(0.2) is False

        assert 0.15 < time.monotonic() - started < 5.0

    def test_a_stop_that_has_arrived_is_seen_without_waiting(self, wired) -> None:
        client, peer = wired
        peer.sendall(_stopped())
        time.sleep(0.05)

        assert client.wait_until_paused(0) is True

    def test_the_stop_stays_queued_for_the_caller_that_collects_it(self, wired) -> None:
        client, peer = wired
        peer.sendall(_frame(_thread_event(7)) + _stopped("step"))

        assert client.wait_until_paused(2) is True

        event = client.wait_for_event("stopped", timeout=0)
        assert event is not None
        assert event["body"]["reason"] == "step"

    def test_the_wait_ends_when_the_stop_arrives(self, wired) -> None:
        client, peer = wired
        sender = threading.Timer(0.2, peer.sendall, args=(_stopped(),))
        sender.start()
        try:
            started = time.monotonic()
            assert client.wait_until_paused(10) is True
            assert time.monotonic() - started < 5.0
        finally:
            sender.join()

    def test_a_program_that_was_set_running_again_is_not_paused(self, wired) -> None:
        client, peer = wired
        peer.sendall(_stopped() + _continued())

        assert client.wait_until_paused(0.1) is False

    def test_a_stop_after_the_program_was_set_running_counts(self, wired) -> None:
        client, peer = wired
        peer.sendall(_stopped() + _continued() + _stopped("step"))

        assert client.wait_until_paused(2) is True

    def test_a_thread_that_continues_alone_leaves_the_program_paused(self, wired) -> None:
        """An explicit false leaves other threads paused."""
        client, peer = wired
        peer.sendall(_stopped() + _continued(all_threads=False))
        time.sleep(0.05)

        assert client.wait_until_paused(0) is True
        assert client.current_stop is None
        assert client.execution_state == "partial"

    @pytest.mark.parametrize("event", ["terminated", "exited"])
    def test_a_program_that_has_ended_is_not_paused(self, wired, event) -> None:
        client, peer = wired
        peer.sendall(_stopped() + _frame({"type": "event", "event": event, "body": {}}))

        assert client.wait_until_paused(0.1) is False
        assert client.current_stop is None
        assert client.execution_state == "exited"

    def test_a_response_that_arrives_during_the_wait_is_kept(self, wired) -> None:
        client, peer = wired
        peer.sendall(_frame({"type": "response", "request_seq": 9, "success": True}) + _stopped())

        assert client.wait_until_paused(2) is True

        assert client.wait_for_response(9, timeout=0)["success"] is True

    def test_a_closed_connection_is_reported(self, wired) -> None:
        client, peer = wired
        peer.close()

        with pytest.raises(ConnectionError):
            client.wait_until_paused(2)


class TestCurrentStop:
    def test_a_reset_during_a_request_invalidates_the_stop(self) -> None:
        sock = Mock(spec=socket.socket)
        sock.recv.side_effect = [_stopped(), BlockingIOError, ConnectionResetError]
        client = DAPClient()
        client.sock = sock
        assert client.wait_until_paused(0)
        with pytest.raises(ConnectionResetError):
            client.wait_for_response(1, timeout=2)
        assert client.current_stop is None
        assert client.execution_state == "disconnected"

    def test_a_late_continued_event_cannot_revive_an_exited_program(self, wired) -> None:
        client, peer = wired
        peer.sendall(_frame({"type": "event", "event": "terminated"}) + _continued())
        assert client.wait_for_event("continued", timeout=2)
        assert client.execution_state == "exited"

    def test_disconnect_invalidates_the_stop(self, wired) -> None:
        client, peer = wired
        peer.sendall(_stopped())
        assert client.wait_until_paused(2)
        client.disconnect()
        assert client.current_stop is None
        assert client.execution_state == "disconnected"

    def test_eof_during_a_request_invalidates_the_stop(self, wired) -> None:
        client, peer = wired
        peer.sendall(_stopped())
        assert client.wait_until_paused(2)
        peer.close()
        with pytest.raises(ConnectionError):
            client.wait_for_response(1, timeout=2)
        assert client.current_stop is None
        assert client.execution_state == "disconnected"

    @pytest.mark.parametrize("response_first", [True, False])
    def test_partial_step_then_resume_all(self, wired, response_first) -> None:
        client, peer = wired
        peer.sendall(_stopped())
        assert client.wait_until_paused(2)
        response = _frame({"type": "response", "request_seq": 1, "success": True})
        continued = _continued(all_threads=False)
        peer.sendall(response + continued if response_first else continued + response)
        client.step_over(1)
        assert client.execution_state == "partial"
        assert client.current_stop is None
        assert client.wait_until_paused(0)

        # No retained frame in a partial stop. The response alone still
        # confirms that all threads are running again.
        peer.sendall(_frame({"type": "response", "request_seq": 2, "success": True, "body": {"allThreadsContinued": True}}))
        client.continue_execution(2)
        assert client.execution_state == "running"
        assert not client.wait_until_paused(0)

    def test_delayed_partial_step_keeps_the_stopped_thread_and_its_event(self, wired) -> None:
        client, peer = wired
        peer.sendall(_stopped())
        assert client.wait_until_paused(2)
        stop = client.current_stop
        assert stop is not None
        wait = client.wait_for_event

        def confirm(event, timeout):
            peer.sendall(_continued(thread_id=2, all_threads=False))
            return wait(event, timeout)

        peer.sendall(_reply(1))
        with patch.object(client, "wait_for_event", side_effect=confirm):
            client.step_over(2)
        assert client.execution_state == "stopped"
        assert client.current_stop is stop
        assert client.wait_for_event("stopped", timeout=0) == stop

    @pytest.mark.parametrize("response_first", [True, False])
    @pytest.mark.parametrize("method", ["step_over", "goto"])
    def test_motion_on_one_thread_preserves_the_other_pending_stop(self, wired, response_first, method) -> None:
        client, peer = wired
        first = {"type": "event", "event": "stopped", "body": {"reason": "breakpoint", "threadId": 1}}
        second = {"type": "event", "event": "stopped", "body": {"reason": "breakpoint", "threadId": 2}}
        peer.sendall(_frame(first) + _frame(second))
        client.poll()
        assert client.current_stop == second

        response = _frame({"type": "response", "request_seq": 1, "success": True})
        continued = _frame({"type": "event", "event": "continued", "body": {"threadId": 2, "allThreadsContinued": False}})
        peer.sendall(response + continued if response_first else continued + response)
        if method == "goto":
            client.goto(2, 3)
            assert client.wait_for_event("continued", timeout=2)
        else:
            client.step_over(2)

        assert client.wait_until_paused(0)
        assert client.wait_for_event("stopped", timeout=0) == first
        assert client.wait_for_event("stopped", timeout=0) is None

    @pytest.mark.parametrize("method", ["continue_execution", "step_over", "step_in", "step_out", "goto"])
    def test_success_invalidates_an_uncollected_stop_even_before_continued(self, wired, method) -> None:
        client, peer = wired
        peer.sendall(_stopped())
        assert client.wait_until_paused(2)
        peer.sendall(_frame({"type": "response", "request_seq": 1, "success": True}))

        if method == "goto":
            client.goto(1, 2)
        else:
            getattr(client, method)(1)

        assert client.current_stop is None
        assert client.execution_state == "running"
        assert client.wait_for_event("stopped", timeout=0) is None

    def test_failed_jump_without_a_message_points_to_the_program_output(self, wired) -> None:
        client, peer = wired
        peer.sendall(_frame({"type": "response", "request_seq": 1, "success": False, "command": "goto", "message": ""}))
        with pytest.raises(RuntimeError, match=r"goto.*get_status.*stderr"):
            client.goto(1, 2)

    def test_resume_retires_variable_references(self, wired) -> None:
        client, peer = wired
        scopes = [{"name": "Locals", "variablesReference": 7}]
        peer.sendall(_frame({"type": "response", "request_seq": 1, "success": True, "body": {"scopes": scopes}}))
        client.scopes(2)
        peer.sendall(_frame({"type": "response", "request_seq": 2, "success": True, "body": {"variables": [{"variablesReference": 8}]}}))
        client.variables(7)
        peer.sendall(_frame({"type": "response", "request_seq": 3, "success": True}))
        client.step_over(1)
        for reference in (7, 8):
            with pytest.raises(RuntimeError, match="get_scopes"):
                client.set_variable(reference, "rate", "4")

    def test_partial_resume_only_retires_the_resumed_threads_handles(self, wired) -> None:
        client, peer = wired

        def response(seq, **body):
            peer.sendall(_frame({"type": "response", "request_seq": seq, "success": True, "body": body}))

        response(1, stackFrames=[{"id": 11}])
        client.stack_trace(1)
        response(2, stackFrames=[{"id": 22}])
        client.stack_trace(2)
        response(3, scopes=[{"name": "Locals", "variablesReference": 23}])
        client.scopes(22)
        response(4, variables=[{"name": "items", "variablesReference": 24}])
        client.variables(23)
        peer.sendall(_reply(5) + _continued(all_threads=False))
        client.step_over(1)
        with pytest.raises(RuntimeError, match="get_scopes"):
            client.set_variable(11, "n", "3")
        response(6, value="[1]", variablesReference=25)
        client.set_variable(24, "0", "[1]")
        peer.sendall(_continued())
        assert client.wait_for_event("continued", timeout=2)
        for ref in (22, 23, 24, 25):
            with pytest.raises(RuntimeError, match="get_scopes"):
                client.set_variable(ref, "n", "3")

    def test_a_fast_step_can_stop_before_the_response(self, wired) -> None:
        client, peer = wired
        peer.sendall(_stopped("step"))
        old = client.wait_for_event("stopped", timeout=2)
        assert old is not None
        assert client.current_stop == old
        peer.sendall(_continued() + _stopped("step") + _frame({"type": "response", "request_seq": 1, "success": True}))

        client.step_over(1)

        assert client.current_stop is not old
        assert client.current_stop == old
        assert client.wait_for_event("stopped", timeout=0) == old

    @pytest.mark.parametrize("collected", [True, False])
    def test_poll_detects_eof_and_invalidates_frames(self, wired, collected) -> None:
        client, peer = wired
        peer.sendall(_stopped())
        if collected:
            assert client.wait_for_event("stopped", timeout=2)
        peer.close()

        client.poll()

        assert client.execution_state == "disconnected"
        assert client.current_stop is None
        assert client.wait_for_event("stopped", timeout=0) is None

    def test_eof_after_termination_preserves_the_exit(self, wired) -> None:
        client, peer = wired
        peer.sendall(_stopped() + _frame({"type": "event", "event": "terminated"}))
        peer.close()
        client.poll()

        assert client.current_stop is None
        assert client.execution_state == "exited"
        assert client.wait_for_event("terminated", timeout=0)


class TestPoll:
    """`poll` makes `output` current for a caller that sends no request."""

    @pytest.mark.parametrize("terminated", [False, True])
    def test_reset_preserves_complete_frames_received_before_it(self, terminated: bool) -> None:
        # Deterministic equivalent of a TCP reset immediately after a write.
        data = _frame(_output_event("final log\n"))
        if terminated:
            data += _frame({"type": "event", "event": "terminated"})
        sock = Mock(spec=socket.socket)
        sock.recv.side_effect = [data, ConnectionResetError]
        client = DAPClient()
        client.sock = sock

        client.poll()

        assert client.output() == "final log\n"
        assert client.execution_state == ("exited" if terminated else "disconnected")

    def test_output_that_has_arrived_is_taken_in(self, wired) -> None:
        client, peer = wired
        peer.sendall(_frame(_output_event("n=1\n")) + _frame(_output_event("n=2\n")))
        time.sleep(0.05)
        assert client.output() == ""

        client.poll()

        assert client.output() == "n=1\nn=2\n"

    def test_events_that_callers_wait_for_stay_queued(self, wired) -> None:
        client, peer = wired
        peer.sendall(_stopped("step") + _frame(_output_event("n=1\n")))
        time.sleep(0.05)

        client.poll()

        event = client.wait_for_event("stopped", timeout=0)
        assert event is not None
        assert event["body"]["reason"] == "step"

    def test_returns_at_once_when_nothing_has_arrived(self, wired) -> None:
        client, _ = wired
        started = time.monotonic()

        client.poll()

        assert time.monotonic() - started < 1.0

    def test_does_nothing_after_the_peer_closed_the_connection(self, wired) -> None:
        client, peer = wired
        peer.sendall(_frame(_output_event("last\n")))
        peer.close()
        time.sleep(0.05)

        client.poll()
        client.poll()

        assert client.output() == "last\n"

    def test_does_nothing_when_not_connected(self) -> None:
        client = DAPClient()

        client.poll()

        assert client.output() == ""

    def test_a_connection_error_is_not_raised(self, wired) -> None:
        client, _ = wired
        assert client.sock is not None
        # Reading a socket that this side has closed fails with OSError.
        client.sock.close()

        client.poll()
        assert client.execution_state == "disconnected"


def test_function_breakpoints_need_adapter_support(wired) -> None:
    client, peer = wired
    peer.sendall(_reply(1))
    client.initialize()
    with patch.object(client, "send_request", wraps=client.send_request) as send:
        with pytest.raises(RuntimeError, match="does not support setFunctionBreakpoints"):
            client.set_function_breakpoints(["second"])
        send.assert_not_called()
        peer.sendall(_frame({"type": "event", "event": "capabilities", "body": {"capabilities": {"supportsFunctionBreakpoints": True}}}))
        peer.sendall(_reply(2, breakpoints=[{"verified": True}]))
        client.set_function_breakpoints(["second"])
        send.assert_called_once_with("setFunctionBreakpoints", {"breakpoints": [{"name": "second"}]})
        peer.sendall(_frame({"type": "response", "request_seq": 3, "success": False, "message": "rejected"}))
        with pytest.raises(RuntimeError, match="rejected"):
            client.set_function_breakpoints([])
        assert send.call_args.args == ("setFunctionBreakpoints", {"breakpoints": []})


class TestStepInTargets:
    @pytest.fixture
    def paused(self, wired):
        client, peer = wired
        peer.sendall(_reply(1, supportsStepInTargetsRequest=True) + _stopped() + _reply(2, stackFrames=[{"id": 11}]))
        client.initialize()
        client.stack_trace(1)
        return client, peer

    def test_zero_and_ranges_then_a_rejected_step(self, paused) -> None:
        client, peer = paused
        target = {"id": 0, "label": "first(n)", "line": 3, "column": 5, "endLine": 3, "endColumn": 13}
        peer.sendall(_reply(3, targets=[target]))
        with patch.object(client, "send_request", wraps=client.send_request) as send:
            assert client.step_in_targets(11)["body"]["targets"] == [target]
            send.assert_called_once_with("stepInTargets", {"frameId": 11})
            peer.sendall(_frame({"type": "response", "request_seq": 4, "success": False, "message": "target rejected"}))
            with pytest.raises(RuntimeError, match="target rejected"):
                client.step_in(1, 0)
            assert send.call_count == 2
            assert send.call_args.args == ("stepIn", {"threadId": 1, "targetId": 0})
        assert client.wait_for_event("stopped", timeout=0) == client.current_stop
        wait = client.wait_for_response

        def accept(seq):
            peer.sendall(_reply(seq) + _continued() + _stopped("step"))
            return wait(seq)

        with patch.object(client, "wait_for_response", side_effect=accept):
            client.step_in(1, 0)
        assert client.wait_for_event("stopped", timeout=1)["body"]["reason"] == "step"
        with patch.object(client, "send_request", side_effect=AssertionError), pytest.raises(RuntimeError, match="expired target_id"):
            client.step_in(1, 0)

    def test_stop_without_an_owner_expires_all_targets(self, paused) -> None:
        client, peer = paused
        peer.sendall(_reply(3, targets=[{"id": 0, "label": "first"}]))
        client.step_in_targets(11)
        peer.sendall(_frame({"type": "event", "event": "stopped", "body": {"threadId": None}}))
        with patch.object(client, "send_request", side_effect=AssertionError), pytest.raises(RuntimeError, match="expired target_id"):
            client.step_in(1, 0)

    def test_only_the_latest_list_on_the_right_thread_is_usable(self, paused) -> None:
        client, peer = paused
        peer.sendall(_reply(3, targets=[{"id": 0, "label": "first"}]) + _reply(4, targets=[]))
        client.step_in_targets(11)
        with patch.object(client, "send_request", side_effect=AssertionError), pytest.raises(RuntimeError, match="expired target_id"):
            client.step_in(2, 0)
        assert client.step_in_targets(11)["body"]["targets"] == []
        with patch.object(client, "send_request", side_effect=AssertionError), pytest.raises(RuntimeError, match="expired target_id"):
            client.step_in(1, 0)

    def test_partial_resume_then_step_without_continued(self, paused) -> None:
        client, peer = paused
        peer.sendall(_reply(3, targets=[{"id": 1, "label": "second"}]))
        client.step_in_targets(11)
        peer.sendall(_continued(thread_id=2, all_threads=False) + _reply(4))
        client.step_in(1, 1)
        with patch.object(client, "send_request", side_effect=AssertionError):
            with pytest.raises(RuntimeError, match="expired target_id"):
                client.step_in(1, 1)
            with pytest.raises(RuntimeError, match="expired frame_id"):
                client.step_in_targets(11)

    def test_resume_during_lookup(self, paused) -> None:
        client, peer = paused
        wait = client.wait_for_response

        def resume(seq):
            peer.sendall(_continued() + _reply(seq, targets=[{"id": 0, "label": "first"}]))
            return wait(seq)

        with patch.object(client, "wait_for_response", side_effect=resume), pytest.raises(RuntimeError, match="pause changed"):
            client.step_in_targets(11)
        with patch.object(client, "send_request", side_effect=AssertionError), pytest.raises(RuntimeError, match="expired target_id"):
            client.step_in(1, 0)

    def test_unsupported_adapter_still_accepts_an_ordinary_step(self, wired) -> None:
        client, peer = wired
        peer.sendall(_reply(1) + _stopped())
        client.initialize()
        with patch.object(client, "send_request", wraps=client.send_request) as send:
            with pytest.raises(RuntimeError, match="does not support stepInTargets"):
                client.step_in_targets(11)
            with pytest.raises(RuntimeError, match="does not support stepInTargets"):
                client.step_in(1, 0)
            send.assert_not_called()
            peer.sendall(_reply(2))
            client.step_in(1)
            send.assert_called_once_with("stepIn", {"threadId": 1})


def test_other_adapters_receive_no_startup_evaluation(wired) -> None:
    client, peer = wired
    peer.sendall(_frame({"type": "event", "event": "initialized"}))
    with patch.object(client, "send_request", side_effect=AssertionError):
        client.quiet_debugpy_startup()


@pytest.fixture
def startup_expression(wired) -> str:
    client, peer = wired
    peer.sendall(_frame({"type": "event", "event": "debugpyWaitingForServer"}) + _frame({"type": "event", "event": "initialized"}) + _reply(1))
    with patch.object(client, "send_request", wraps=client.send_request) as send:
        client.quiet_debugpy_startup()
    command, arguments = send.call_args.args
    assert command == "evaluate"
    assert "frameId" not in arguments
    return arguments["expression"]


def test_unsupported_debugpy_version_rejects_startup_hook(startup_expression, monkeypatch) -> None:
    monkeypatch.setitem(sys.modules, "debugpy", SimpleNamespace(__version__="1.9.0"))
    with pytest.raises(RuntimeError, match=r"debugpy 1\.9\.0"):
        exec(startup_expression, {})


def test_startup_evaluation_rejected_keeps_requested_filter(wired, caplog) -> None:
    client, peer = wired
    peer.sendall(_frame({"type": "event", "event": "debugpyWaitingForServer"}) + _frame({"type": "event", "event": "initialized"}))
    peer.sendall(_frame({"type": "response", "request_seq": 1, "success": False}) + _reply(2))
    with patch.object(client, "send_request", wraps=client.send_request) as send:
        client.quiet_debugpy_startup()
        assert "Could not disable tracing for debugpy's package scan" in caplog.text
        client.set_exception_breakpoints(["raised"])
        send.assert_called_with("setExceptionBreakpoints", {"filters": ["raised"]})


@pytest.mark.parametrize("tracing", [None, True], ids=["new-thread", "already-tracing"])
def test_debugpy_package_scan_restores_tracing_even_if_logging_fails(startup_expression, monkeypatch, tracing) -> None:
    def trace(enabled):
        nonlocal tracing
        # pydevd ignores a disable if the thread has no monitoring state yet.
        if enabled or tracing is not None:
            tracing = enabled

    def describe(header):
        assert tracing is False
        raise OSError("log failed")

    log = SimpleNamespace(describe_environment=describe)
    monkeypatch.setitem(sys.modules, "debugpy", SimpleNamespace(__version__="1.8.22", trace_this_thread=trace))
    monkeypatch.setitem(sys.modules, "debugpy.server.cli", SimpleNamespace(log=log))
    exec(startup_expression, {})
    with pytest.raises(OSError, match="log failed"):
        log.describe_environment("Pre-launch environment:")
    assert tracing is True
    assert log.describe_environment is describe


def test_typed_exception_options_replace_general_filters(wired) -> None:
    client, peer = wired
    peer.sendall(_reply(1, supportsExceptionOptions=True) + _reply(2, result="") + _reply(3) + _reply(4) + _reply(5))
    client.initialize()
    with patch.object(client, "send_request", wraps=client.send_request) as send:
        client.set_exception_breakpoints([], {"KeyError": "always", "myapp.BadInput": "unhandled", "OSError": "userUnhandled"})
        assert send.call_args_list[0].args[0] == "evaluate"
        assert "frameId" not in send.call_args_list[0].args[1]
        send.assert_called_with(
            "setExceptionBreakpoints",
            {
                "filters": [],
                "exceptionOptions": [
                    {"path": [{"names": ["Python Exceptions"]}, {"names": ["KeyError"]}], "breakMode": "always"},
                    {"path": [{"names": ["Python Exceptions"]}, {"names": ["myapp.BadInput"]}], "breakMode": "unhandled"},
                    {"path": [{"names": ["Python Exceptions"]}, {"names": ["OSError"]}], "breakMode": "userUnhandled"},
                ],
            },
        )
        client.set_exception_breakpoints(["raised"])
        assert send.call_args.args == ("setExceptionBreakpoints", {"filters": ["raised"]})
        client.set_exception_breakpoints([])
        assert send.call_args.args == ("setExceptionBreakpoints", {"filters": []})


def test_rejected_target_check_never_replaces_the_exception_selection(wired) -> None:
    client, peer = wired
    peer.sendall(_reply(1, supportsExceptionOptions=True) + _frame({"type": "response", "request_seq": 2, "success": False}))
    client.initialize()
    with patch.object(client, "send_request", wraps=client.send_request) as send:
        with pytest.raises(ValueError, match=r"builtins\.ExceptionGroup"):
            client.set_exception_breakpoints([], {"KeyError": "always", "builtins.ExceptionGroup": "unhandled"})
        assert [request.args[0] for request in send.call_args_list] == ["evaluate"]
        expression = send.call_args.args[1]["expression"]
        assert "('builtins', 'KeyError')" in expression
        assert "('builtins', 'ExceptionGroup')" in expression


def test_missing_exception_options_never_broadens_a_selection(wired) -> None:
    client, peer = wired
    peer.sendall(_reply(1) + _reply(2))
    client.initialize()
    with patch.object(client, "send_request", wraps=client.send_request) as send:
        with pytest.raises(RuntimeError, match="does not support exceptionOptions"):
            client.set_exception_breakpoints([], {"KeyError": "always"})
        with pytest.raises(ValueError, match="filters="):
            client.set_exception_breakpoints(["raised"], {"KeyError": "always"})
        send.assert_not_called()
        client.set_exception_breakpoints(["uncaught"])
        send.assert_called_once_with("setExceptionBreakpoints", {"filters": ["uncaught"]})


@pytest.mark.parametrize("name", ["KeyError()", "unknown", "object", "builtins.str", "pkg..Error", "pkg.class.Error", "pkg.Error or KeyError", ""])
def test_invalid_exception_names_never_reach_debugpy(wired, name) -> None:
    client, _ = wired
    with patch.object(client, "send_request", side_effect=AssertionError), pytest.raises(ValueError, match="exception"):
        client.set_exception_breakpoints([], {name: "always"})


@pytest.mark.parametrize("total", [{}, {"totalFrames": 100}])
def test_stack_page_registers_only_the_returned_frames(wired, total) -> None:
    client, peer = wired
    peer.sendall(_reply(1, supportsDelayedStackTraceLoading=True) + _reply(2, stackFrames=[{"id": 42}], **total) + _reply(3, scopes=[]))
    client.initialize()
    with patch.object(client, "send_request", wraps=client.send_request) as send:
        assert client.stack_trace(1, start_frame=21, frame_count=4)["body"] == {"stackFrames": [{"id": 42}], **total}
        send.assert_called_once_with("stackTrace", {"threadId": 1, "startFrame": 21, "levels": 4})
    client.scopes(42, require_current=True)
    with pytest.raises(RuntimeError, match="expired frame_id"):
        client.scopes(41, require_current=True)


def test_running_snapshot_does_not_hide_a_deep_caller_at_the_next_stop(wired) -> None:
    client, peer = wired
    peer.sendall(_reply(1, stackFrames=[{"id": 1}], totalFrames=1))
    client.stack_trace(1)
    peer.sendall(_stopped() + _reply(2, stackFrames=[{"id": 2}], totalFrames=2) + _reply(3, stackFrames=[{"id": 3}]))
    client.stack_trace(1)
    peer.sendall(_reply(4, scopes=[]))
    client.scopes(3, require_current=True)


def test_malformed_total_does_not_mark_a_short_page_complete(wired) -> None:
    client, peer = wired
    peer.sendall(_reply(1, supportsDelayedStackTraceLoading=True) + _stopped() + _reply(2, stackFrames=[{"id": 1}], totalFrames=True))
    client.initialize()
    client.stack_trace(1, frame_count=1)
    peer.sendall(_reply(3, stackFrames=[{"id": 1}, {"id": 2}]) + _reply(4, scopes=[]))
    client.read_pending_stacks()
    client.scopes(2, require_current=True)


def test_later_page_does_not_hide_an_uncollected_stops_top_frame(wired) -> None:
    client, peer = wired
    peer.sendall(_reply(1, supportsDelayedStackTraceLoading=True) + _stopped() + _reply(2, stackFrames=[{"id": 42}]) + _reply(3, stackFrames=[{"id": 11}]))
    client.initialize()
    client.stack_trace(1, start_frame=20)
    client.read_pending_stacks()
    for seq, frame_id in enumerate((11, 42), start=4):
        peer.sendall(_reply(seq, scopes=[]))
        client.scopes(frame_id, require_current=True)
    assert client.wait_for_event("stopped", timeout=0) == client.current_stop


def test_missing_pagination_support_preserves_the_default_lookup(wired) -> None:
    client, peer = wired
    peer.sendall(_reply(1) + _reply(2, stackFrames=[{"id": 11}]))
    client.initialize()
    with patch.object(client, "send_request", wraps=client.send_request) as send:
        with pytest.raises(RuntimeError, match="does not support stack trace pagination"):
            client.stack_trace(1, start_frame=20)
        assert client.stack_trace(1)["body"]["stackFrames"] == [{"id": 11}]
        send.assert_called_once_with("stackTrace", {"threadId": 1, "startFrame": 0, "levels": 20})


@pytest.mark.parametrize(("start", "count"), [(-1, 1), (0, -1), (0, 0), (True, 1), (0, False), (1.5, 3)])
def test_invalid_stack_pages_send_nothing(wired, start, count) -> None:
    client, _ = wired
    with patch.object(client, "send_request", side_effect=AssertionError), pytest.raises(ValueError, match="integer"):
        client.stack_trace(1, start_frame=start, frame_count=count)
