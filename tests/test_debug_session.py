"""Unit tests for DebugSession operations.

The debuggee process and the DAP client are mocks, so these tests cover
what the session does with paths and with the debugger's answers without
starting debugpy.  tests/test_debugpy_smoke.py covers a real session.
"""

import subprocess
import sys
import threading
import time
from typing import Any, TYPE_CHECKING
from unittest.mock import ANY, call, MagicMock, patch

import pytest

from py_debug_mcp.launch_config import LaunchConfig
from py_debug_mcp.server.session_manager import DebugSession


if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path


def _running_child() -> MagicMock:
    child = MagicMock()
    child.stdout = None
    child.stderr = None
    child.poll.return_value = None  # still running
    return child


def _bind_as_requested(_path: str, lines: list[int], **_kwargs: Any) -> dict[str, Any]:
    """Answer a setBreakpoints request the way debugpy does when every line is usable."""
    return {"success": True, "body": {"breakpoints": [{"verified": True, "line": line} for line in lines]}}


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A session working directory that is not the server's working directory."""
    server_cwd = tmp_path / "server"
    project_dir = tmp_path / "project"
    server_cwd.mkdir()
    project_dir.mkdir()
    monkeypatch.chdir(server_cwd)
    return project_dir


@pytest.fixture
def dap() -> MagicMock:
    client = MagicMock()
    client.set_breakpoints.side_effect = _bind_as_requested
    client.output.return_value = ""
    client.wait_until_paused.return_value = True
    client.current_stop = None
    client.execution_state = "running"
    return client


@pytest.fixture
def child() -> MagicMock:
    return _running_child()


@pytest.fixture
def session(project: Path, dap: MagicMock, child: MagicMock) -> Iterator[DebugSession]:
    """A started session for ``app.py`` in *project* with a breakpoint on line 3."""
    with (
        patch.object(LaunchConfig, "start", return_value=child),
        patch("py_debug_mcp.server.session_manager.DAPClient", return_value=dap),
    ):
        yield DebugSession(LaunchConfig(script="app.py", cwd=str(project), runner=[]), breakpoint_lines=[3])


def _stopped_event(reason: str = "breakpoint") -> dict[str, Any]:
    return {"type": "event", "event": "stopped", "body": {"reason": reason, "threadId": 1}}


def _frame(frame_id: int, name: str, line: int, path: Path) -> dict[str, Any]:
    return {"id": frame_id, "name": name, "line": line, "source": {"path": str(path)}}


class TestEvaluate:
    @pytest.mark.parametrize(
        ("metadata", "expected"),
        [
            ({}, {}),
            ({"type": "list"}, {"type": "list"}),
            ({"variablesReference": 7}, {"variables_reference": 7}),
            ({"variablesReference": 0}, {"variables_reference": 0}),
            ({"type": None, "variablesReference": True}, {}),
            ({"variablesReference": -1}, {}),
        ],
    )
    def test_optional_metadata(self, session: DebugSession, dap: MagicMock, metadata, expected) -> None:
        dap.evaluate.return_value = {"body": {"result": "value", **metadata}}
        assert session.evaluate_expression("f()", 2) == {"result": "value", **expected}
        dap.evaluate.assert_called_once_with("f()", 2, track_reference=True)

    def test_watches_keep_string_results_and_errors(self, session: DebugSession, dap: MagicMock) -> None:
        dap.evaluate.side_effect = [{"body": {"result": "[1]", "type": "list", "variablesReference": 7}}, RuntimeError("missing")]
        session.add_watch("items")
        session.add_watch("x")
        assert session.evaluate_watches(2) == [
            {"expression": "items", "result": "[1]"},
            {"expression": "x", "result": "<error: missing>"},
        ]
        assert dap.evaluate.call_args_list == [call("items", 2, track_reference=False), call("x", 2, track_reference=False)]


class TestUncollectedStop:
    def test_inspection_reads_pending_frames_first(self, session: DebugSession, dap: MagicMock) -> None:
        dap.evaluate.return_value = {"body": {"result": "[1]"}}
        session.get_scopes(2)
        session.get_variables(7)
        session.evaluate_expression("items", 2)
        assert dap.mock_calls[-6:] == [
            call.read_pending_stacks(),
            call.scopes(2, require_current=True),
            call.read_pending_stacks(),
            call.variables(7),
            call.read_pending_stacks(),
            call.evaluate("items", 2, track_reference=True),
        ]

    def test_a_watch_evaluates_in_the_frame_the_stop_gave(self, session: DebugSession, dap: MagicMock) -> None:
        dap.evaluate.return_value = {"body": {"result": "[1]"}}
        session.evaluate("items", 2)
        dap.read_pending_stacks.assert_not_called()

    def test_a_failed_stack_read_is_an_evaluation_error(self, session: DebugSession, dap: MagicMock) -> None:
        dap.read_pending_stacks.side_effect = TimeoutError("no reply")
        assert session.evaluate_expression("items", 2) == {"result": "<error: no reply>"}
        dap.evaluate.assert_not_called()


class TestBreakpointFilePaths:
    def test_relative_file_is_taken_from_the_session_cwd(self, session: DebugSession, dap: MagicMock, project: Path) -> None:
        helpers = str(project / "helpers.py")
        assert session.add_breakpoints([7], file="helpers.py")["breakpoints"][helpers] == [7]
        assert dap.set_breakpoints.call_args.args[:2] == (helpers, [7])

        assert helpers not in session.remove_breakpoints([7], file="helpers.py")["breakpoints"]
        assert dap.set_breakpoints.call_args.args[:2] == (helpers, [])

    def test_goto_targets_takes_a_relative_file_from_the_session_cwd(self, session: DebugSession, dap: MagicMock, project: Path) -> None:
        session.goto_targets(12, file="helpers.py")
        dap.goto_targets.assert_called_once_with(str(project / "helpers.py"), 12)

    def test_no_file_means_the_primary_file(self, session: DebugSession, project: Path) -> None:
        assert session.add_breakpoints([9])["breakpoints"] == {str(project / "app.py"): [3, 9]}

    def test_absolute_file_is_used_as_given(self, session: DebugSession, tmp_path: Path) -> None:
        elsewhere = str(tmp_path / "lib" / "util.py")
        assert session.add_breakpoints([4], file=elsewhere)["breakpoints"][elsewhere] == [4]


class TestBreakpointResults:
    def test_startup_breakpoints_carry_the_debugger_answer(self, session: DebugSession, project: Path) -> None:
        app = str(project / "app.py")
        assert session.startup_breakpoints() == {
            "breakpoints": {app: [3]},
            "results": [{"file": app, "line": 3, "verified": True, "bound_line": 3}],
        }

    def test_a_moved_breakpoint_reports_where_it_was_bound(self, session: DebugSession, dap: MagicMock, project: Path) -> None:
        app = str(project / "app.py")
        dap.set_breakpoints.side_effect = None
        dap.set_breakpoints.return_value = {"body": {"breakpoints": [{"verified": True, "line": 3}, {"verified": True, "line": 30}]}}

        added = session.add_breakpoints([31])

        # The table keeps the lines as requested, so the same numbers remove them again.
        assert added["breakpoints"] == {app: [3, 31]}
        assert added["results"] == [
            {"file": app, "line": 3, "verified": True, "bound_line": 3},
            {"file": app, "line": 31, "verified": True, "bound_line": 30},
        ]

    def test_an_unverified_breakpoint_reports_the_debugger_message(self, session: DebugSession, dap: MagicMock, tmp_path: Path) -> None:
        dap.set_breakpoints.side_effect = None
        dap.set_breakpoints.return_value = {
            "body": {"breakpoints": [{"verified": False, "line": 1, "message": "Breakpoint in file that does not exist."}]},
        }

        missing = str(tmp_path / "missing.py")
        added = session.add_breakpoints([1], file=missing)

        assert added["results"] == [
            {"file": missing, "line": 1, "verified": False, "bound_line": 1, "message": "Breakpoint in file that does not exist."},
        ]

    def test_a_line_without_an_answer_is_reported_as_unverified(self, session: DebugSession, dap: MagicMock, project: Path) -> None:
        app = str(project / "app.py")
        dap.set_breakpoints.side_effect = None
        dap.set_breakpoints.return_value = {"body": {"breakpoints": [{"verified": True, "line": 3}]}}

        added = session.add_breakpoints([8])

        assert added["results"][1] == {"file": app, "line": 8, "verified": False, "bound_line": None}

    def test_remove_reports_the_lines_that_remain(self, session: DebugSession, project: Path) -> None:
        app = str(project / "app.py")
        session.add_breakpoints([8])

        removed = session.remove_breakpoints([3])

        assert removed == {
            "breakpoints": {app: [8]},
            "results": [{"file": app, "line": 8, "verified": True, "bound_line": 8}],
        }

    def test_edits_refresh_ids_only_for_the_changed_file(self, session: DebugSession, dap: MagicMock, project: Path) -> None:
        dap.set_breakpoints.side_effect = [
            {"body": {"breakpoints": [{"verified": True, "line": 6, "id": 0}]}},
            {"body": {"breakpoints": [{"verified": True, "line": 3, "id": 1}, {"verified": True, "line": 9, "id": 2}]}},
            TimeoutError,
            {"body": {"breakpoints": [{"verified": True, "line": 3, "id": 4}]}},
            {"body": {"breakpoints": []}},
            {"body": {"breakpoints": [{"verified": True, "line": 3}]}},
        ]
        helper = session.add_breakpoints([7], file="helper.py")["results"]
        assert helper == [{"file": str(project / "helper.py"), "line": 7, "verified": True, "bound_line": 6, "breakpoint_id": 0}]
        added = session.add_breakpoints([9])["results"]
        assert [result["breakpoint_id"] for result in added] == [1, 2]
        with pytest.raises(TimeoutError):
            session.remove_breakpoints([9])
        assert session.breakpoint_snapshot(include_results=True)["results"] == added + helper

        remaining = session.remove_breakpoints([9])["results"]
        assert remaining[0]["breakpoint_id"] == 4
        assert session.breakpoint_snapshot(include_results=True)["results"] == remaining + helper
        session.remove_breakpoints([7], file="helper.py")
        session.add_breakpoints([3])
        assert session.breakpoint_snapshot(include_results=True) == session.startup_breakpoints()


class TestBreakpointTables:
    """What the session remembers must match what debugpy was last told."""

    def test_a_failed_add_leaves_lines_and_options_as_they_were(self, session: DebugSession, dap: MagicMock, project: Path) -> None:
        app = str(project / "app.py")
        session.add_breakpoints([5], options={5: {"condition": "x > 1"}})
        dap.set_breakpoints.side_effect = TimeoutError("Timed out waiting for response")
        with pytest.raises(TimeoutError):
            session.add_breakpoints([9], options={9: {"logMessage": "n={n}"}})
        dap.set_breakpoints.side_effect = _bind_as_requested

        session.add_breakpoints([7])

        # Line 9 and its logpoint were never accepted, so the next request does not carry them.
        assert dap.set_breakpoints.call_args.args[:2] == (app, [3, 5, 7])
        assert dap.set_breakpoints.call_args.kwargs == {"breakpoint_options": {5: {"condition": "x > 1"}}}

    def test_a_failed_remove_keeps_the_line_and_its_condition(self, session: DebugSession, dap: MagicMock, project: Path) -> None:
        app = str(project / "app.py")
        session.add_breakpoints([5], options={5: {"condition": "x > 1"}})
        dap.set_breakpoints.side_effect = TimeoutError("Timed out waiting for response")
        with pytest.raises(TimeoutError):
            session.remove_breakpoints([5])
        dap.set_breakpoints.side_effect = _bind_as_requested

        session.add_breakpoints([7])

        assert session.list_breakpoints() == {app: [3, 5, 7]}
        assert dap.set_breakpoints.call_args.kwargs == {"breakpoint_options": {5: {"condition": "x > 1"}}}

    def test_removing_a_line_forgets_its_options(self, session: DebugSession, dap: MagicMock) -> None:
        session.add_breakpoints([5], options={5: {"condition": "x > 1"}})
        session.remove_breakpoints([5])

        session.add_breakpoints([5])

        assert dap.set_breakpoints.call_args.kwargs == {"breakpoint_options": None}

    def test_listing_is_safe_while_another_call_adds_and_removes_files(self, session: DebugSession) -> None:
        """`list_breakpoints` runs without the DAP lock, next to add and remove calls in worker threads."""
        for n in range(200):
            session.add_breakpoints([1], file=f"keep{n}.py")
        # Switch threads as often as possible, so the reader is interrupted mid-snapshot.
        interval = sys.getswitchinterval()
        sys.setswitchinterval(1e-6)
        stop = threading.Event()

        def churn() -> None:
            n = 0
            while not stop.is_set():
                session.add_breakpoints([1], file=f"f{n % 50}.py")
                session.remove_breakpoints([1], file=f"f{n % 50}.py")
                n += 1

        writer = threading.Thread(target=churn)
        writer.start()
        try:
            deadline = time.monotonic() + 0.5
            while time.monotonic() < deadline:
                assert len(session.list_breakpoints()) >= 201
        finally:
            stop.set()
            writer.join()
            sys.setswitchinterval(interval)


class TestResume:
    @pytest.mark.parametrize("method", ["continue_execution", "step_over", "step_in", "step_out"])
    def test_a_resume_checks_for_a_pause_and_waits_until_debugpy_confirms_it(self, session: DebugSession, dap: MagicMock, method: str) -> None:
        dap.reset_mock()

        getattr(session, method)(1)

        expected = ["wait_until_paused", "discard_events", method]
        if method == "continue_execution":
            expected.append("wait_for_event")
            dap.wait_for_event.assert_called_once_with("continued", timeout=2.0)
        assert [name for name, _args, _kwargs in dap.mock_calls] == expected
        dap.wait_until_paused.assert_called_once_with(0.5)
        # Only an earlier confirmation is discarded.  A stop that was never
        # collected goes when the client reads the confirmation of this
        # request, so it stays when debugpy rejects the request.
        dap.discard_events.assert_called_once_with("continued")
        expected_args = (1, None) if method == "step_in" else (1,)
        getattr(dap, method).assert_called_once_with(*expected_args)

    @pytest.mark.parametrize("method", ["continue_execution", "step_over", "step_in", "step_out"])
    def test_a_resume_is_refused_while_the_program_is_not_paused(self, session: DebugSession, dap: MagicMock, method: str) -> None:
        dap.wait_until_paused.return_value = False

        with pytest.raises(RuntimeError, match="The program is not paused"):
            getattr(session, method)(1)

        getattr(dap, method).assert_not_called()

    def test_a_resume_is_refused_when_the_connection_has_ended(self, session: DebugSession, dap: MagicMock) -> None:
        """debugpy closes the connection when the program has ended."""
        dap.wait_until_paused.side_effect = ConnectionError("DAP connection closed")

        with pytest.raises(RuntimeError, match="The program is not paused"):
            session.continue_execution(1)

        dap.continue_execution.assert_not_called()

    def test_a_rejected_resume_does_not_wait_for_a_confirmation(self, session: DebugSession, dap: MagicMock) -> None:
        dap.reset_mock()
        dap.step_over.side_effect = RuntimeError("DAP next (stepOver) failed")

        with pytest.raises(RuntimeError, match="stepOver"):
            session.step_over(999999)

        dap.wait_for_event.assert_not_called()

    def test_a_resume_succeeds_when_the_connection_ends_before_it_is_confirmed(self, session: DebugSession, dap: MagicMock) -> None:
        """The program can run to its end, and debugpy can close the connection, right after the request."""
        dap.continue_execution.return_value = {"success": True}
        dap.wait_for_event.side_effect = ConnectionError("DAP connection closed")

        assert session.continue_execution(1) == {"success": True}

    def test_pause_keeps_queued_events(self, session: DebugSession, dap: MagicMock) -> None:
        session.pause(1)

        dap.discard_events.assert_not_called()


class TestGoto:
    @pytest.fixture(autouse=True)
    def _paused_frame(self, dap: MagicMock, project: Path) -> None:
        dap.stack_trace.return_value = {"body": {"stackFrames": [_frame(2, "score", 3, project / "app.py")]}}
        dap.evaluate.return_value = {"body": {"result": "False"}}

    def test_goto_returns_when_the_stop_at_the_target_has_arrived(self, session: DebugSession, dap: MagicMock) -> None:
        dap.reset_mock()
        dap.goto.return_value = {"success": True}

        assert session.goto(1, 4) == {"success": True}

        # debugpy confirms the jump with `continued` and then reports the
        # stop.  The stop is waited for and left queued.
        assert dap.mock_calls == [
            call.wait_until_paused(0.5),
            call.stack_trace(1),
            call.evaluate(ANY, 2, track_reference=False),
            call.discard_events("continued"),
            call.goto(1, 4),
            call.wait_for_event("continued", timeout=2.0),
            call.wait_until_paused(2.0),
        ]

    def test_goto_is_refused_while_the_program_is_not_paused(self, session: DebugSession, dap: MagicMock) -> None:
        dap.wait_until_paused.return_value = False

        with pytest.raises(RuntimeError, match="The program is not paused"):
            session.goto(1, 4)

        dap.goto.assert_not_called()

    def test_goto_does_not_wait_for_a_stop_that_debugpy_did_not_announce(self, session: DebugSession, dap: MagicMock) -> None:
        dap.reset_mock()
        dap.wait_for_event.return_value = None

        session.goto(1, 4)

        dap.wait_until_paused.assert_called_once_with(0.5)


class TestStatus:
    def test_exception_lookup_holds_the_connection(self, session: DebugSession, dap: MagicMock) -> None:
        def lookup(thread_id: int) -> dict:
            assert session.get_status()["status"] == "busy"
            return {"body": {"exceptionId": "ValueError", "breakMode": "always"}}

        dap.exception_info.side_effect = lookup
        assert session.get_exception_info(1)["body"]["exceptionId"] == "ValueError"

    def test_exception_info_preserves_nested_details_and_bounds_text(self, session: DebugSession, dap: MagicMock) -> None:
        trace = "in fail\nKeyError: " + "x" * 40_000 + "\nin main\nRuntimeError: FINAL-ERROR\n"
        details = {"stackTrace": trace, "innerException": [{"message": "bad-\udcff café", "typeName": "OSError"}]}
        dap.exception_info.return_value = {
            "success": True,
            "body": {"exceptionId": "RuntimeError", "breakMode": "always", "description": "é" * 3000, "details": details},
        }
        dap.reset_mock()
        body = session.get_exception_info(7)["body"]
        assert dap.method_calls == [call.exception_info(7)]
        assert body["description"] == "é" * 3000
        assert body["details"]["innerException"] == [{"message": r"bad-\udcff café", "typeName": "OSError"}]
        shown = body["details"]["stackTrace"]
        assert len(shown) == 32_000
        assert shown.startswith("in fail\nKeyError: ")
        assert f"\n… [middle omitted from {len(trace)} characters] …\n" in shown
        assert shown.endswith("in main\nRuntimeError: FINAL-ERROR\n")

    def test_inner_traceback_keeps_complete_escapes_at_both_cuts(self, session: DebugSession, dap: MagicMock) -> None:
        # The original fits until escaping expands each surrogate to six characters.
        inner = {"stackTrace": "\ud800" * 3000 + "\udcff" * 3000, "message": "m" * 40_000}
        dap.exception_info.return_value = {"body": {"details": {"innerException": [inner]}}}
        [shown] = session.get_exception_info(1)["body"]["details"]["innerException"]
        notice = "\n… [middle omitted from 6000 characters] …\n"
        room = 32_000 - len(notice)
        assert shown["stackTrace"] == r"\ud800" * (room // 2 // 6) + notice + r"\udcff" * ((room - room // 2) // 6)
        assert len(shown["message"]) == 32_000
        assert shown["message"].endswith("… [truncated from 40000 characters]")

    def test_exception_info_error_handles_a_lone_surrogate(self, session: DebugSession, dap: MagicMock) -> None:
        dap.exception_info.side_effect = RuntimeError("unavailable for bad-\udcff")
        with pytest.raises(RuntimeError) as error:
            session.get_exception_info(7)
        assert str(error.value) == r"unavailable for bad-\udcff"

    def test_exception_summary_limits_include_escapes_and_the_truncation_notice(self, session: DebugSession, dap: MagicMock, project: Path) -> None:
        event = _stopped_event("exception")
        event["body"].update(text="é" * 2000, description="x" * 200_000)
        dap.current_stop = dap.wait_for_any_event.return_value = event
        dap.stack_trace.return_value = {"body": {"stackFrames": [_frame(2, "main", 3, project / "app.py")]}}

        for stop in (session.get_status(), session.wait_for_stopped(timeout=0)):
            assert stop["exception_text"] == "é" * 2000
            message = stop["exception_description"]
            assert len(message) == 2000
            assert message.startswith("x" * 1900)
            assert message.endswith("… [truncated from 200000 characters]")

        # A short input can exceed the limit after escaping lone surrogates.
        # Only 327 complete escapes fit alongside the notice.
        event["body"]["text"] = "\udcff" * 400
        assert session.get_status()["exception_text"] == r"\udcff" * 327 + "… [truncated from 400 characters]"

        # Two characters remain. Keep a literal backslash and u, but never
        # the first two characters of a generated escape.
        event["body"].update(text="a" * 1964 + "\ud800" + "z" * 5000, description="a" * 1964 + r"\u" + "z" * 4999)
        stop = session.wait_for_stopped(timeout=0)
        notice = "… [truncated from 6965 characters]"
        assert stop["exception_text"] == "a" * 1964 + notice
        assert stop["exception_description"] == "a" * 1964 + r"\u" + notice

    @pytest.mark.parametrize(
        ("reason", "fields", "expected"),
        [
            ("breakpoint", {"hitBreakpointIds": [0, 8], "text": "other", "description": "moved"}, {"hit_breakpoint_ids": [0, 8]}),
            ("breakpoint", {"hitBreakpointIds": []}, {"hit_breakpoint_ids": []}),
            ("exception", {"text": "KeyError"}, {"exception_text": "KeyError"}),
            ("exception", {"text": "Bad\ud800Name"}, {"exception_text": r"Bad\ud800Name"}),
            ("exception", {"description": ""}, {"exception_description": ""}),
            ("exception", {}, {}),
        ],
    )
    def test_optional_stop_fields_come_from_the_event(self, session: DebugSession, dap: MagicMock, project: Path, reason, fields, expected) -> None:
        event = _stopped_event(reason)
        event["body"].update(fields)
        dap.current_stop = dap.wait_for_any_event.return_value = event
        dap.stack_trace.return_value = {"body": {"stackFrames": [_frame(2, "main", 3, project / "app.py")]}}

        dap.reset_mock()
        status = session.get_status()
        # No event collection, expression evaluation or exceptionInfo request.
        assert dap.method_calls == [call.poll(), call.stack_trace(1), call.poll(), call.output()]
        for stop in (status, session.wait_for_stopped(timeout=0), session.get_status()):
            assert stop["reason"] == reason
            assert {key: stop[key] for key in ("exception_text", "exception_description", "hit_breakpoint_ids") if key in stop} == expected

    def test_only_status_reads_the_stack_and_neither_call_evaluates_code(self, session: DebugSession, dap: MagicMock, project: Path) -> None:
        dap.execution_state = "stopped"
        dap.current_stop = _stopped_event()
        dap.stack_trace.return_value = {"body": {"stackFrames": [_frame(2, "score", 3, project / "app.py")]}}
        dap.output.return_value = "private output"
        session.add_watch("side_effect()")

        summary = session.summary()
        assert summary is not None
        assert summary["status"] == "stopped"
        assert "debugger_output" not in summary
        dap.stack_trace.assert_not_called()
        assert session.get_status()["frame_id"] == 2
        dap.evaluate.assert_not_called()

    def test_exit_during_stack_request_invalidates_the_stop(self, session: DebugSession, dap: MagicMock) -> None:
        dap.execution_state = "stopped"
        dap.current_stop = _stopped_event()

        def exit_during_request(_thread: int) -> None:
            dap.execution_state = "exited"
            dap.current_stop = None
            raise ConnectionError("DAP connection closed")

        dap.stack_trace.side_effect = exit_during_request
        assert session.get_status() == {"session_id": session.session_id, "alive": True, "status": "exited"}
        assert session.summary() is None

    def test_process_exit_overrides_a_pause(self, session: DebugSession, dap: MagicMock, child: MagicMock) -> None:
        dap.execution_state = "stopped"
        dap.current_stop = _stopped_event()
        child.poll.return_value = child.returncode = 2

        assert session.get_status() == {"session_id": session.session_id, "alive": False, "status": "exited", "return_code": 2}
        assert session.summary() is None
        dap.stack_trace.assert_not_called()

    def test_resume_after_stack_response_discards_the_old_frames(self, session: DebugSession, dap: MagicMock, project: Path) -> None:
        dap.current_stop = _stopped_event()
        dap.execution_state = "stopped"
        dap.stack_trace.return_value = {"body": {"stackFrames": [_frame(2, "main", 3, project / "app.py")]}}

        def poll() -> None:
            if dap.stack_trace.called:
                dap.current_stop = None
                dap.execution_state = "running"

        dap.poll.side_effect = poll
        assert session.get_status() == {"session_id": session.session_id, "alive": True, "status": "running"}

    @pytest.mark.parametrize(("cleanup", "expected"), [("stopping", "busy"), ("failed", "disconnected")])
    @pytest.mark.parametrize("summary", [True, False])
    @pytest.mark.parametrize("closed", [True, False])
    def test_cleanup_begins_during_status_poll(
        self, session: DebugSession, dap: MagicMock, child: MagicMock, monkeypatch, cleanup, expected, summary, closed
    ) -> None:
        def during_poll():
            monkeypatch.setattr(session, "_cleanup", cleanup)
            child.poll.return_value = 0
            if closed:
                raise RuntimeError("Not connected — call connect() first")

        dap.poll.side_effect = during_poll
        result = session.summary() if summary else session.get_status()
        assert result is not None
        assert result["status"] == expected

    def test_termination_invalidates_the_stop_even_before_process_exit(self, session: DebugSession, dap: MagicMock) -> None:
        dap.current_stop = _stopped_event()
        dap.execution_state = "stopped"
        session.terminate()
        assert session.get_status()["status"] == "exited"
        dap.stack_trace.assert_not_called()

    def test_termination_takes_precedence_over_a_busy_connection(self, session: DebugSession, dap: MagicMock) -> None:
        def during_stack_request(_thread_id: int, *_page: int) -> None:
            session.terminate()
            assert session.get_status()["status"] == "exited"
            summary = session.summary(include_exited=True)
            assert summary is not None
            assert summary["status"] == "exited"

        dap.stack_trace.side_effect = during_stack_request
        session.get_stack_trace(1)

    def test_debugger_output_is_reported_while_the_program_runs(self, session: DebugSession, dap: MagicMock) -> None:
        dap.output.return_value = "x" * 2500 + "n=3\n"

        status = session.get_status()

        assert status["alive"] is True
        assert len(status["debugger_output"]) == 2000
        assert status["debugger_output"].endswith("n=3\n")

    def test_no_debugger_output_is_reported_when_there_is_none(self, session: DebugSession) -> None:
        assert "debugger_output" not in session.get_status()

    def test_status_takes_in_what_the_debugger_has_sent_before_it_reads_the_output(self, session: DebugSession, dap: MagicMock) -> None:
        """A client that only polls the status sends no request that would read the connection."""
        dap.reset_mock()

        session.get_status()

        assert [name for name, _args, _kwargs in dap.mock_calls] == ["poll", "output"]

    def test_status_does_not_wait_for_a_call_that_holds_the_connection(self, session: DebugSession, dap: MagicMock) -> None:
        """A stack request holds the lock and reads the connection itself."""
        dap.reset_mock()
        dap.output.return_value = "n=3\n"
        entered, release = threading.Event(), threading.Event()

        def long_wait(*_args: Any, **_kwargs: Any) -> None:
            entered.set()
            release.wait(timeout=10)

        dap.stack_trace.side_effect = long_wait
        waiter = threading.Thread(target=session.get_stack_trace, args=(1,))
        waiter.start()
        try:
            assert entered.wait(timeout=10)
            status = session.get_status()
            assert status["debugger_output"] == "n=3\n"
            assert status["status"] == "busy"
            assert "frame_id" not in status
            dap.poll.assert_not_called()
        finally:
            release.set()
            waiter.join(timeout=10)


class TestWaitForStopped:
    def test_wait_retries_a_busy_connection_while_time_remains(self, session: DebugSession, dap: MagicMock, project: Path) -> None:
        dap.wait_for_any_event.return_value = _stopped_event()
        dap.stack_trace.return_value = {"body": {"stackFrames": [_frame(3, "main", 3, project / "app.py")]}}
        with patch.object(session, "_dap_lock") as lock:
            lock.acquire.side_effect = [False, True]
            assert session.wait_for_stopped(timeout=2)["status"] == "stopped"
            lock.release.assert_called_once()
        dap.wait_for_any_event.assert_called_once()

    def test_disconnected_adapter_is_not_a_timeout(self, session: DebugSession, dap: MagicMock) -> None:
        dap.execution_state = "disconnected"
        dap.wait_for_any_event.return_value = None
        with pytest.raises(ConnectionError, match="DAP connection closed"):
            session.wait_for_stopped(timeout=0)

    def test_cancel_during_lock_acquisition_leaves_the_event_queued(self, session: DebugSession, dap: MagicMock) -> None:
        cancel = threading.Event()

        def acquire(**_kwargs: Any) -> bool:
            cancel.set()
            return True

        with patch.object(session, "_dap_lock") as lock:
            lock.acquire.side_effect = acquire
            assert session.wait_for_stopped(timeout=10, cancel=cancel) == {"status": "timeout"}
            lock.release.assert_called_once()
        dap.wait_for_any_event.assert_not_called()

    @pytest.mark.parametrize("late", [True, False])
    def test_short_wait_checks_the_deadline_before_collecting_a_stop(self, session: DebugSession, dap: MagicMock, project: Path, late: bool) -> None:
        dap.wait_for_any_event.return_value = None
        dap.stack_trace.return_value = {"body": {"stackFrames": [_frame(3, "main", 3, project / "app.py")]}}
        cancel = threading.Event()
        with patch("py_debug_mcp.server.session_manager.time") as clock:
            clock.monotonic.return_value = 0

            def sleep(seconds: float) -> bool:
                # The stop arrives while the waiter sleeps. The scheduler
                # can give the waiter its next turn after the deadline.
                clock.monotonic.return_value += 1 if late else seconds
                dap.wait_for_any_event.return_value = _stopped_event()
                return False

            with patch.object(cancel, "wait", side_effect=sleep):
                result = session.wait_for_stopped(timeout=0.02, cancel=cancel)

        assert result["status"] == ("timeout" if late else "stopped")
        assert dap.wait_for_any_event.call_count == (1 if late else 2)

    @pytest.mark.parametrize("timeout", [0, 0.1, 60])
    def test_timeout_or_cancellation_does_not_wait_for_a_busy_connection(self, session: DebugSession, dap: MagicMock, timeout: float) -> None:
        cancel = threading.Event()
        result = {}

        def wait() -> None:
            result.update(session.wait_for_stopped(timeout=timeout, cancel=cancel))

        def during_stack_request(_thread_id: int, *_page: int) -> None:
            # If a broken wait proceeds to its own stack request, it must
            # not start another waiter.
            dap.stack_trace.side_effect = None
            waiter = threading.Thread(target=wait)
            waiter.start()
            if timeout == 60:
                cancel.set()
            waiter.join(timeout=2)
            assert not waiter.is_alive()

        dap.stack_trace.side_effect = during_stack_request
        session.get_stack_trace(1)
        assert result == {"status": "timeout"}
        dap.wait_for_any_event.assert_not_called()

    def test_queued_stop_followed_by_exit_needs_no_stack_request(self, session: DebugSession, dap: MagicMock, child: MagicMock) -> None:
        dap.execution_state = "exited"
        dap.wait_for_any_event.return_value = _stopped_event()
        child.wait.return_value = 0
        assert session.wait_for_stopped(timeout=0) == {"status": "exited", "return_code": 0}
        dap.stack_trace.assert_not_called()

    def test_reports_the_frame_where_execution_stopped(self, session: DebugSession, dap: MagicMock, project: Path) -> None:
        """Stopped in a helper called from the primary file: both frames are reported."""
        dap.wait_for_any_event.return_value = _stopped_event()
        dap.stack_trace.return_value = {
            "body": {
                "stackFrames": [
                    _frame(22, "score", 2, project / "helper.py"),
                    _frame(3, "<module>", 3, project / "app.py"),
                ],
            },
        }

        assert session.wait_for_stopped(timeout=5) == {
            "status": "stopped",
            "reason": "breakpoint",
            "thread_id": 1,
            "frame_id": 22,
            "primary_frame_id": 3,
            "file": str(project / "helper.py"),
            "line": 2,
            "function": "score",
        }
        dap.wait_for_any_event.assert_called_once_with(("stopped", "terminated", "exited"), timeout=0)

    def test_both_frame_ids_are_equal_for_a_stop_in_the_primary_file(self, session: DebugSession, dap: MagicMock, project: Path) -> None:
        dap.wait_for_any_event.return_value = _stopped_event("step")
        dap.stack_trace.return_value = {"body": {"stackFrames": [_frame(3, "<module>", 4, project / "app.py")]}}

        result = session.wait_for_stopped(timeout=5)

        assert (result["reason"], result["frame_id"], result["primary_frame_id"]) == ("step", 3, 3)

    def test_playwright_timeouts_are_disabled_in_the_primary_frame(self, session: DebugSession, dap: MagicMock, project: Path) -> None:
        dap.wait_for_any_event.return_value = _stopped_event()
        dap.stack_trace.return_value = {
            "body": {"stackFrames": [_frame(22, "score", 2, project / "helper.py"), _frame(3, "<module>", 3, project / "app.py")]},
        }
        inspector = MagicMock()
        inspector.is_available.return_value = True

        with patch.object(session, "_inspector", inspector):
            session.wait_for_stopped(timeout=5)

        inspector.is_available.assert_called_once_with(3)
        inspector.disable_timeouts.assert_called_once_with(3)

    def test_reports_a_timeout_while_the_program_is_running(self, session: DebugSession, dap: MagicMock) -> None:
        dap.wait_for_any_event.return_value = None

        assert session.wait_for_stopped(timeout=0.1) == {"status": "timeout"}

    def test_reports_the_exit_code_when_the_program_ends(self, session: DebugSession, dap: MagicMock, child: MagicMock) -> None:
        dap.wait_for_any_event.return_value = {"type": "event", "event": "terminated", "body": {}}
        child.wait.return_value = 3

        assert session.wait_for_stopped(timeout=5) == {"status": "exited", "return_code": 3}

    def test_later_waits_answer_at_once_after_the_program_ended(self, session: DebugSession, dap: MagicMock, child: MagicMock) -> None:
        dap.wait_for_any_event.side_effect = [{"type": "event", "event": "terminated", "body": {}}, None]
        child.wait.return_value = 0
        session.wait_for_stopped(timeout=5)

        assert session.wait_for_stopped(timeout=60) == {"status": "exited", "return_code": 0}
        dap.wait_for_any_event.assert_called_once()

    def test_exit_code_is_none_when_the_process_has_not_finished(self, session: DebugSession, dap: MagicMock, child: MagicMock) -> None:
        dap.wait_for_any_event.return_value = {"type": "event", "event": "terminated", "body": {}}
        child.wait.side_effect = subprocess.TimeoutExpired(cmd="python", timeout=5)

        assert session.wait_for_stopped(timeout=5) == {"status": "exited", "return_code": None}

    def test_a_process_that_exited_without_an_event_is_reported_as_exited(self, session: DebugSession, dap: MagicMock, child: MagicMock) -> None:
        dap.wait_for_any_event.return_value = None
        child.poll.return_value = 1
        child.wait.return_value = 1

        assert session.wait_for_stopped(timeout=5) == {"status": "exited", "return_code": 1}

    @pytest.mark.parametrize("error", [RuntimeError("Not connected — call connect() first"), OSError("closed socket")])
    def test_disconnect_during_wait_observes_cleanup(self, session: DebugSession, dap: MagicMock, monkeypatch, error: Exception) -> None:
        def disconnect(*_args, **_kwargs):
            # Termination starts after the initial cleanup check.
            monkeypatch.setattr(session, "_cleanup", "stopping")
            raise error

        dap.wait_for_any_event.side_effect = disconnect
        assert session.wait_for_stopped(timeout=0) == {"status": "timeout"}

        # An unexpected error from a live session must still reach the caller.
        monkeypatch.setattr(session, "_cleanup", None)
        dap.wait_for_any_event.side_effect = error
        with pytest.raises(type(error)) as raised:
            session.wait_for_stopped(timeout=0)
        assert raised.value is error

    def test_a_closed_connection_after_exit_is_reported_as_exited(self, session: DebugSession, dap: MagicMock, child: MagicMock) -> None:
        dap.wait_for_any_event.side_effect = ConnectionError("DAP connection closed")
        child.poll.return_value = 0
        child.wait.return_value = 0

        assert session.wait_for_stopped(timeout=5) == {"status": "exited", "return_code": 0}

    def test_a_closed_connection_while_the_process_runs_is_an_error(self, session: DebugSession, dap: MagicMock) -> None:
        dap.wait_for_any_event.side_effect = ConnectionError("DAP connection closed")

        with pytest.raises(ConnectionError):
            session.wait_for_stopped(timeout=5)


def test_function_bindings_survive_a_rejected_replacement(session: DebugSession, dap: MagicMock) -> None:
    dap.set_function_breakpoints.side_effect = [
        {"body": {"breakpoints": [{"verified": True, "id": 0}, {"verified": False, "message": "unknown"}]}},
        RuntimeError("rejected"),
    ]
    result = session.set_function_breakpoints(["first", "second", "third"])
    assert result["results"] == [
        {"name": "first", "verified": True, "breakpoint_id": 0},
        {"name": "second", "verified": False, "message": "unknown"},
        {"name": "third", "verified": False},
    ]
    with pytest.raises(RuntimeError, match="rejected"):
        session.set_function_breakpoints([])
    assert session.list_function_breakpoints() == result
    result["results"][0].clear()
    assert session.list_function_breakpoints()["results"][0]["name"] == "first"


@pytest.mark.parametrize("names", [[""], ["obj.run"], ["first", "first"], ["def"], ["run()"]])
def test_invalid_function_names_never_replace_a_list(session: DebugSession, dap: MagicMock, names) -> None:
    with pytest.raises(ValueError, match="function"):
        session.set_function_breakpoints(names)
    dap.set_function_breakpoints.assert_not_called()
