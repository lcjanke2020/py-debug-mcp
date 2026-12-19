"""Unit tests for the py-debug-mcp service layer.

Tests the transport-independent service functions directly with a mocked
SessionManager, verifying all DAP sequencing, state management, and error
handling without any MCP, HTTP, or transport dependency.
"""

import asyncio
import threading
from unittest.mock import ANY, MagicMock

import pytest

from py_debug_mcp.server.service import (
    SessionNotFoundError,
    add_breakpoints,
    add_watch,
    continue_execution,
    create_session,
    evaluate,
    evaluate_watches,
    get_exception_info,
    get_page_state,
    get_scopes,
    get_stack_trace,
    get_status,
    get_threads,
    get_variables,
    goto,
    goto_targets,
    health_check,
    list_breakpoints,
    list_watches,
    pause,
    remove_breakpoints,
    remove_watch,
    set_exception_breakpoints,
    set_variable,
    step_in,
    step_out,
    step_over,
    terminate_session,
    wait_for_stopped,
)
from py_debug_mcp.server.session_manager import SessionManager


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def mock_manager() -> MagicMock:
    """Return a mock SessionManager."""
    return MagicMock()


@pytest.fixture
def mock_session() -> MagicMock:
    """Return a mock DebugSession with sensible defaults."""
    session = MagicMock()
    session.session_id = "abc123"
    session.get_status.return_value = {"alive": True, "session_id": "abc123"}
    session.wait_for_stopped.return_value = {
        "status": "stopped",
        "reason": "breakpoint",
        "thread_id": 1,
        "frame_id": 42,
        "primary_frame_id": 40,
        "file": "/path/to/helpers.py",
        "line": 7,
        "function": "helper",
    }
    session.startup_breakpoints.return_value = {
        "breakpoints": {"/path/to/test.py": [10, 20]},
        "results": [
            {"file": "/path/to/test.py", "line": 10, "verified": True, "bound_line": 10},
            {"file": "/path/to/test.py", "line": 20, "verified": True, "bound_line": 21},
        ],
    }
    session.get_page_state.return_value = {
        "url": "https://example.com",
        "title": "Example",
        "body_text": "Hello",
    }
    session.get_threads.return_value = {
        "body": {"threads": [{"id": 1, "name": "MainThread"}]},
    }
    session.get_stack_trace.return_value = {"body": {"stackFrames": []}}
    session.evaluate_expression.return_value = {"result": "'result_value'", "type": "str", "variables_reference": 0}
    return session


# ---------------------------------------------------------------------------
# Health check
# ---------------------------------------------------------------------------


class TestHealthCheck:
    @pytest.mark.asyncio
    async def test_health_returns_ok(self) -> None:
        result = await health_check()
        assert result["ok"] is True
        assert result["status"] == "running"


# ---------------------------------------------------------------------------
# Session creation
# ---------------------------------------------------------------------------


class TestCreateSession:
    @pytest.mark.asyncio
    async def test_create_session_success(
        self,
        mock_manager: MagicMock,
        mock_session: MagicMock,
    ) -> None:
        mock_manager.create_session.return_value = mock_session

        result = await create_session(
            manager=mock_manager,
            test_file="/tmp/test.py",
            breakpoint_lines=[10, 20],
        )

        assert result["ok"] is True
        assert result["session_id"] == "abc123"
        # The startup breakpoints come back with debugpy's answers, so a
        # moved or unverified breakpoint is visible from the first call.
        assert result["data"]["breakpoints"] == {"/path/to/test.py": [10, 20]}
        assert result["data"]["results"][1] == {"file": "/path/to/test.py", "line": 20, "verified": True, "bound_line": 21}
        mock_manager.create_session.assert_called_once_with(
            test_file="/tmp/test.py",
            breakpoint_lines=[10, 20],
            pytest_args=None,
            primary_file=None,
            module=None,
            script=None,
            args=None,
            cwd=None,
            runner=None,
            env=None,
            env_file=None,
            python_executable=None,
            connect_timeout=None,
            breakpoint_config=None,
            breakpoint_confirmation=None,
        )

    @pytest.mark.asyncio
    async def test_create_session_propagates_error(
        self,
        mock_manager: MagicMock,
    ) -> None:
        mock_manager.create_session.side_effect = RuntimeError("debugpy failed")

        with pytest.raises(RuntimeError, match="debugpy failed"):
            await create_session(
                manager=mock_manager,
                test_file="/tmp/test.py",
                breakpoint_lines=[10],
            )


# ---------------------------------------------------------------------------
# Session termination
# ---------------------------------------------------------------------------


class TestTerminateSession:
    @pytest.mark.asyncio
    async def test_terminate_session(self, mock_manager: MagicMock) -> None:
        result = await terminate_session(
            manager=mock_manager,
            session_id="abc123",
        )
        assert result["ok"] is True
        mock_manager.terminate_session.assert_called_once_with("abc123")

    @pytest.mark.asyncio
    async def test_only_one_client_can_report_success(self, monkeypatch: pytest.MonkeyPatch, mock_session: MagicMock) -> None:
        manager = SessionManager()
        manager._sessions["abc123"] = mock_session  # noqa: SLF001
        claim = manager.terminate_session
        ready = threading.Barrier(2)

        def concurrent_stop(session_id: str) -> bool:
            ready.wait(timeout=5)
            return claim(session_id)

        monkeypatch.setattr(manager, "terminate_session", concurrent_stop)
        results = await asyncio.gather(terminate_session(manager, "abc123"), terminate_session(manager, "abc123"), return_exceptions=True)
        assert results.count({"ok": True}) == 1
        assert any(isinstance(result, SessionNotFoundError) for result in results)
        mock_session.terminate.assert_called_once_with()


# ---------------------------------------------------------------------------
# Session status
# ---------------------------------------------------------------------------


class TestGetStatus:
    @pytest.mark.asyncio
    async def test_status_found(
        self,
        mock_manager: MagicMock,
        mock_session: MagicMock,
    ) -> None:
        mock_manager.get_session.return_value = mock_session

        result = await get_status(
            manager=mock_manager,
            session_id="abc123",
        )

        assert result["ok"] is True
        assert result["data"]["alive"] is True

    @pytest.mark.asyncio
    async def test_status_not_found(self, mock_manager: MagicMock) -> None:
        mock_manager.get_session.return_value = None

        with pytest.raises(SessionNotFoundError):
            await get_status(manager=mock_manager, session_id="nonexistent")


# ---------------------------------------------------------------------------
# Wait for stopped
# ---------------------------------------------------------------------------


class TestWaitForStopped:
    @pytest.mark.asyncio
    async def test_cancelling_a_wait_releases_the_worker(self, mock_manager: MagicMock, mock_session: MagicMock) -> None:
        mock_manager.get_session.return_value = mock_session
        entered, finished = threading.Event(), threading.Event()

        def wait(*, timeout: float, cancel: threading.Event) -> dict[str, str]:
            entered.set()
            if cancel.wait(timeout=5):
                finished.set()
            return {"status": "timeout"}

        mock_session.wait_for_stopped.side_effect = wait
        task = asyncio.create_task(wait_for_stopped(mock_manager, "abc123"))
        assert await asyncio.to_thread(entered.wait, 2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert await asyncio.to_thread(finished.wait, 2)

    @pytest.mark.asyncio
    async def test_wait_stopped_returns_breakpoint(
        self,
        mock_manager: MagicMock,
        mock_session: MagicMock,
    ) -> None:
        mock_manager.get_session.return_value = mock_session
        mock_session.list_watches.return_value = []

        result = await wait_for_stopped(
            manager=mock_manager,
            session_id="abc123",
            timeout=5.0,
        )

        assert result["ok"] is True
        assert result["data"] == {
            "status": "stopped",
            "reason": "breakpoint",
            "thread_id": 1,
            "frame_id": 42,
            "primary_frame_id": 40,
            "file": "/path/to/helpers.py",
            "line": 7,
            "function": "helper",
        }
        mock_session.wait_for_stopped.assert_called_once_with(timeout=5.0, cancel=ANY)

    @pytest.mark.asyncio
    async def test_wait_stopped_default_timeout(
        self,
        mock_manager: MagicMock,
        mock_session: MagicMock,
    ) -> None:
        mock_manager.get_session.return_value = mock_session

        await wait_for_stopped(
            manager=mock_manager,
            session_id="abc123",
        )

        mock_session.wait_for_stopped.assert_called_once_with(timeout=60.0, cancel=ANY)

    @pytest.mark.asyncio
    async def test_wait_stopped_reports_a_timeout(
        self,
        mock_manager: MagicMock,
        mock_session: MagicMock,
    ) -> None:
        mock_manager.get_session.return_value = mock_session
        mock_session.wait_for_stopped.return_value = {"status": "timeout"}
        mock_session.list_watches.return_value = ["x"]

        result = await wait_for_stopped(
            manager=mock_manager,
            session_id="abc123",
            timeout=1.0,
        )

        assert result == {"ok": True, "data": {"status": "timeout"}}
        mock_session.evaluate_watches.assert_not_called()

    @pytest.mark.asyncio
    async def test_wait_stopped_reports_that_the_program_exited(
        self,
        mock_manager: MagicMock,
        mock_session: MagicMock,
    ) -> None:
        mock_manager.get_session.return_value = mock_session
        mock_session.wait_for_stopped.return_value = {"status": "exited", "return_code": 3}
        mock_session.list_watches.return_value = ["x"]

        result = await wait_for_stopped(
            manager=mock_manager,
            session_id="abc123",
        )

        assert result == {"ok": True, "data": {"status": "exited", "return_code": 3}}
        mock_session.evaluate_watches.assert_not_called()

    @pytest.mark.asyncio
    async def test_wait_stopped_evaluates_watches_in_the_stopped_frame(
        self,
        mock_manager: MagicMock,
        mock_session: MagicMock,
    ) -> None:
        mock_manager.get_session.return_value = mock_session
        mock_session.list_watches.return_value = ["x"]
        mock_session.evaluate_watches.return_value = [{"expression": "x", "result": "1"}]

        result = await wait_for_stopped(
            manager=mock_manager,
            session_id="abc123",
        )

        assert result["data"]["watches"] == [{"expression": "x", "result": "1"}]
        # frame_id (42) is where execution stopped; primary_frame_id (40) is not used here.
        mock_session.evaluate_watches.assert_called_once_with(42)

    @pytest.mark.asyncio
    async def test_wait_stopped_session_not_found(
        self,
        mock_manager: MagicMock,
    ) -> None:
        mock_manager.get_session.return_value = None

        with pytest.raises(SessionNotFoundError):
            await wait_for_stopped(
                manager=mock_manager,
                session_id="nonexistent",
            )


# ---------------------------------------------------------------------------
# Page state
# ---------------------------------------------------------------------------


class TestGetPageState:
    @pytest.mark.asyncio
    async def test_page_state_success(
        self,
        mock_manager: MagicMock,
        mock_session: MagicMock,
    ) -> None:
        mock_manager.get_session.return_value = mock_session

        result = await get_page_state(
            manager=mock_manager,
            session_id="abc123",
            frame_id=42,
        )

        assert result["ok"] is True
        assert result["data"]["url"] == "https://example.com"
        assert result["data"]["title"] == "Example"

    @pytest.mark.asyncio
    async def test_page_state_session_not_found(
        self,
        mock_manager: MagicMock,
    ) -> None:
        mock_manager.get_session.return_value = None

        with pytest.raises(SessionNotFoundError):
            await get_page_state(
                manager=mock_manager,
                session_id="nonexistent",
                frame_id=1,
            )


# ---------------------------------------------------------------------------
# Threads
# ---------------------------------------------------------------------------


class TestGetThreads:
    @pytest.mark.asyncio
    async def test_threads_success(
        self,
        mock_manager: MagicMock,
        mock_session: MagicMock,
    ) -> None:
        mock_manager.get_session.return_value = mock_session

        result = await get_threads(
            manager=mock_manager,
            session_id="abc123",
        )

        assert result["ok"] is True
        assert "threads" in result["data"]["body"]

    @pytest.mark.asyncio
    async def test_threads_session_not_found(
        self,
        mock_manager: MagicMock,
    ) -> None:
        mock_manager.get_session.return_value = None

        with pytest.raises(SessionNotFoundError):
            await get_threads(manager=mock_manager, session_id="nonexistent")

    @pytest.mark.asyncio
    async def test_threads_server_error(
        self,
        mock_manager: MagicMock,
        mock_session: MagicMock,
    ) -> None:
        mock_manager.get_session.return_value = mock_session
        mock_session.get_threads.side_effect = RuntimeError("DAP threads failed")

        with pytest.raises(RuntimeError, match="DAP threads failed"):
            await get_threads(manager=mock_manager, session_id="abc123")


# ---------------------------------------------------------------------------
# Stack trace
# ---------------------------------------------------------------------------


class TestGetStackTrace:
    @pytest.mark.asyncio
    async def test_stack_trace_success(
        self,
        mock_manager: MagicMock,
        mock_session: MagicMock,
    ) -> None:
        mock_manager.get_session.return_value = mock_session

        result = await get_stack_trace(
            manager=mock_manager,
            session_id="abc123",
            thread_id=1,
        )

        assert result["ok"] is True

    @pytest.mark.asyncio
    async def test_stack_trace_session_not_found(
        self,
        mock_manager: MagicMock,
    ) -> None:
        mock_manager.get_session.return_value = None

        with pytest.raises(SessionNotFoundError):
            await get_stack_trace(
                manager=mock_manager,
                session_id="nonexistent",
                thread_id=1,
            )


# ---------------------------------------------------------------------------
# Continue execution
# ---------------------------------------------------------------------------


class TestContinueExecution:
    @pytest.mark.asyncio
    async def test_continue_success(
        self,
        mock_manager: MagicMock,
        mock_session: MagicMock,
    ) -> None:
        mock_manager.get_session.return_value = mock_session

        result = await continue_execution(
            manager=mock_manager,
            session_id="abc123",
            thread_id=1,
        )

        assert result["ok"] is True
        mock_session.continue_execution.assert_called_once_with(1)

    @pytest.mark.asyncio
    async def test_continue_session_not_found(
        self,
        mock_manager: MagicMock,
    ) -> None:
        mock_manager.get_session.return_value = None

        with pytest.raises(SessionNotFoundError):
            await continue_execution(
                manager=mock_manager,
                session_id="nonexistent",
                thread_id=1,
            )


# ---------------------------------------------------------------------------
# Step over / step in / step out
# ---------------------------------------------------------------------------


class TestStepOver:
    @pytest.mark.asyncio
    async def test_step_over_success(
        self,
        mock_manager: MagicMock,
        mock_session: MagicMock,
    ) -> None:
        mock_manager.get_session.return_value = mock_session

        result = await step_over(
            manager=mock_manager,
            session_id="abc123",
            thread_id=1,
        )

        assert result["ok"] is True
        mock_session.step_over.assert_called_once_with(1)

    @pytest.mark.asyncio
    async def test_step_over_session_not_found(
        self,
        mock_manager: MagicMock,
    ) -> None:
        mock_manager.get_session.return_value = None

        with pytest.raises(SessionNotFoundError):
            await step_over(
                manager=mock_manager,
                session_id="nonexistent",
                thread_id=1,
            )


class TestStepIn:
    @pytest.mark.asyncio
    async def test_step_in_success(
        self,
        mock_manager: MagicMock,
        mock_session: MagicMock,
    ) -> None:
        mock_manager.get_session.return_value = mock_session

        result = await step_in(
            manager=mock_manager,
            session_id="abc123",
            thread_id=1,
        )

        assert result["ok"] is True
        mock_session.step_in.assert_called_once_with(1, None)

    @pytest.mark.asyncio
    async def test_step_in_session_not_found(
        self,
        mock_manager: MagicMock,
    ) -> None:
        mock_manager.get_session.return_value = None

        with pytest.raises(SessionNotFoundError):
            await step_in(
                manager=mock_manager,
                session_id="nonexistent",
                thread_id=1,
            )


class TestStepOut:
    @pytest.mark.asyncio
    async def test_step_out_success(
        self,
        mock_manager: MagicMock,
        mock_session: MagicMock,
    ) -> None:
        mock_manager.get_session.return_value = mock_session

        result = await step_out(
            manager=mock_manager,
            session_id="abc123",
            thread_id=1,
        )

        assert result["ok"] is True
        mock_session.step_out.assert_called_once_with(1)

    @pytest.mark.asyncio
    async def test_step_out_session_not_found(
        self,
        mock_manager: MagicMock,
    ) -> None:
        mock_manager.get_session.return_value = None

        with pytest.raises(SessionNotFoundError):
            await step_out(
                manager=mock_manager,
                session_id="nonexistent",
                thread_id=1,
            )


# ---------------------------------------------------------------------------
# Evaluate expression
# ---------------------------------------------------------------------------


class TestEvaluate:
    @pytest.mark.asyncio
    async def test_evaluate_success(
        self,
        mock_manager: MagicMock,
        mock_session: MagicMock,
    ) -> None:
        mock_manager.get_session.return_value = mock_session

        result = await evaluate(
            manager=mock_manager,
            session_id="abc123",
            expression="page.url",
            frame_id=42,
        )

        assert result["ok"] is True
        assert result["data"] == {"result": "'result_value'", "type": "str", "variables_reference": 0}
        mock_session.evaluate_expression.assert_called_once_with("page.url", 42)

    @pytest.mark.asyncio
    async def test_evaluate_session_not_found(
        self,
        mock_manager: MagicMock,
    ) -> None:
        mock_manager.get_session.return_value = None

        with pytest.raises(SessionNotFoundError):
            await evaluate(
                manager=mock_manager,
                session_id="nonexistent",
                expression="1+1",
                frame_id=1,
            )


# ---------------------------------------------------------------------------
# SessionNotFoundError
# ---------------------------------------------------------------------------


class TestSessionNotFoundError:
    def test_error_contains_session_id(self) -> None:
        error = SessionNotFoundError("test-session-id")
        assert error.session_id == "test-session-id"
        assert "test-session-id" in str(error)


# ---------------------------------------------------------------------------
# Breakpoint management
# ---------------------------------------------------------------------------


class TestAddBreakpoints:
    @pytest.mark.asyncio
    async def test_add_breakpoints_success(
        self,
        mock_manager: MagicMock,
        mock_session: MagicMock,
    ) -> None:
        mock_manager.get_session.return_value = mock_session
        mock_session.add_breakpoints.return_value = {"breakpoints": {"/path/to/test.py": [5, 10, 15]}, "results": []}

        result = await add_breakpoints(
            manager=mock_manager,
            session_id="abc123",
            lines=[15],
        )
        assert result["ok"] is True
        assert result["data"]["breakpoints"] == {"/path/to/test.py": [5, 10, 15]}
        mock_session.add_breakpoints.assert_called_once_with([15], None, None)

    @pytest.mark.asyncio
    async def test_add_breakpoints_session_not_found(
        self,
        mock_manager: MagicMock,
    ) -> None:
        mock_manager.get_session.return_value = None

        with pytest.raises(SessionNotFoundError):
            await add_breakpoints(
                manager=mock_manager,
                session_id="nonexistent",
                lines=[10],
            )

    @pytest.mark.asyncio
    async def test_add_breakpoints_forwards_file_argument(
        self,
        mock_manager: MagicMock,
        mock_session: MagicMock,
    ) -> None:
        mock_manager.get_session.return_value = mock_session
        mock_session.add_breakpoints.return_value = {
            "breakpoints": {
                "/path/to/test.py": [5],
                "/path/to/helpers.py": [42],
            },
            "results": [{"file": "/path/to/helpers.py", "line": 42, "verified": True, "bound_line": 42}],
        }

        result = await add_breakpoints(
            manager=mock_manager,
            session_id="abc123",
            lines=[42],
            file="/path/to/helpers.py",
        )
        assert result["ok"] is True
        assert result["data"]["breakpoints"] == {
            "/path/to/test.py": [5],
            "/path/to/helpers.py": [42],
        }
        assert result["data"]["results"] == [{"file": "/path/to/helpers.py", "line": 42, "verified": True, "bound_line": 42}]
        mock_session.add_breakpoints.assert_called_once_with(
            [42],
            None,
            "/path/to/helpers.py",
        )


class TestRemoveBreakpoints:
    @pytest.mark.asyncio
    async def test_remove_breakpoints_success(
        self,
        mock_manager: MagicMock,
        mock_session: MagicMock,
    ) -> None:
        mock_manager.get_session.return_value = mock_session
        mock_session.remove_breakpoints.return_value = {"breakpoints": {"/path/to/test.py": [5, 15]}, "results": []}

        result = await remove_breakpoints(
            manager=mock_manager,
            session_id="abc123",
            lines=[10],
        )
        assert result["ok"] is True
        assert result["data"]["breakpoints"] == {"/path/to/test.py": [5, 15]}
        mock_session.remove_breakpoints.assert_called_once_with([10], None)

    @pytest.mark.asyncio
    async def test_remove_breakpoints_session_not_found(
        self,
        mock_manager: MagicMock,
    ) -> None:
        mock_manager.get_session.return_value = None

        with pytest.raises(SessionNotFoundError):
            await remove_breakpoints(
                manager=mock_manager,
                session_id="nonexistent",
                lines=[10],
            )

    @pytest.mark.asyncio
    async def test_remove_breakpoints_forwards_file_argument(
        self,
        mock_manager: MagicMock,
        mock_session: MagicMock,
    ) -> None:
        mock_manager.get_session.return_value = mock_session
        mock_session.remove_breakpoints.return_value = {"breakpoints": {"/path/to/test.py": [5]}, "results": []}

        result = await remove_breakpoints(
            manager=mock_manager,
            session_id="abc123",
            lines=[42],
            file="/path/to/helpers.py",
        )
        assert result["ok"] is True
        mock_session.remove_breakpoints.assert_called_once_with(
            [42],
            "/path/to/helpers.py",
        )


class TestListBreakpoints:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("options", [{}, {"include_results": True}], ids=["default", "with-results"])
    async def test_list_breakpoints_success(
        self,
        mock_manager: MagicMock,
        mock_session: MagicMock,
        options: dict[str, bool],
    ) -> None:
        mock_manager.get_session.return_value = mock_session
        snapshot: dict[str, object] = {"breakpoints": {}}
        if options.get("include_results"):
            snapshot["results"] = []
        mock_session.breakpoint_snapshot.return_value = snapshot

        result = await list_breakpoints(manager=mock_manager, session_id="abc123", **options)
        mock_session.breakpoint_snapshot.assert_called_once_with(include_results=options.get("include_results", False))
        assert result == {"ok": True, "data": snapshot}

    @pytest.mark.asyncio
    async def test_list_breakpoints_session_not_found(
        self,
        mock_manager: MagicMock,
    ) -> None:
        mock_manager.get_session.return_value = None

        with pytest.raises(SessionNotFoundError):
            await list_breakpoints(
                manager=mock_manager,
                session_id="nonexistent",
            )


# ---------------------------------------------------------------------------
# Variable inspection
# ---------------------------------------------------------------------------


class TestGetScopes:
    @pytest.mark.asyncio
    async def test_scopes_success(
        self,
        mock_manager: MagicMock,
        mock_session: MagicMock,
    ) -> None:
        mock_manager.get_session.return_value = mock_session
        mock_session.get_scopes.return_value = {
            "body": {
                "scopes": [
                    {"name": "Locals", "variablesReference": 100},
                ],
            },
        }

        result = await get_scopes(
            manager=mock_manager,
            session_id="abc123",
            frame_id=42,
        )
        assert result["ok"] is True
        assert result["data"]["body"]["scopes"][0]["name"] == "Locals"
        mock_session.get_scopes.assert_called_once_with(42)

    @pytest.mark.asyncio
    async def test_scopes_session_not_found(
        self,
        mock_manager: MagicMock,
    ) -> None:
        mock_manager.get_session.return_value = None

        with pytest.raises(SessionNotFoundError):
            await get_scopes(
                manager=mock_manager,
                session_id="nonexistent",
                frame_id=1,
            )


class TestGetVariables:
    @pytest.mark.asyncio
    async def test_variables_success(
        self,
        mock_manager: MagicMock,
        mock_session: MagicMock,
    ) -> None:
        mock_manager.get_session.return_value = mock_session
        mock_session.get_variables.return_value = {
            "body": {
                "variables": [
                    {"name": "x", "value": "42", "type": "int", "variablesReference": 0},
                ],
            },
        }

        result = await get_variables(
            manager=mock_manager,
            session_id="abc123",
            variables_reference=100,
        )
        assert result["ok"] is True
        assert result["data"]["body"]["variables"][0]["name"] == "x"
        mock_session.get_variables.assert_called_once_with(100)

    @pytest.mark.asyncio
    async def test_variables_session_not_found(
        self,
        mock_manager: MagicMock,
    ) -> None:
        mock_manager.get_session.return_value = None

        with pytest.raises(SessionNotFoundError):
            await get_variables(
                manager=mock_manager,
                session_id="nonexistent",
                variables_reference=100,
            )


# ---------------------------------------------------------------------------
# Conditional breakpoints (options parameter)
# ---------------------------------------------------------------------------


class TestAddBreakpointsWithOptions:
    @pytest.mark.asyncio
    async def test_add_with_condition(
        self,
        mock_manager: MagicMock,
        mock_session: MagicMock,
    ) -> None:
        mock_manager.get_session.return_value = mock_session
        mock_session.add_breakpoints.return_value = {"breakpoints": {"/path/to/test.py": [10, 15]}, "results": []}

        result = await add_breakpoints(
            manager=mock_manager,
            session_id="abc123",
            lines=[15],
            options={15: {"condition": "x > 100"}},
        )
        assert result["ok"] is True
        assert result["data"]["breakpoints"] == {"/path/to/test.py": [10, 15]}
        mock_session.add_breakpoints.assert_called_once_with(
            [15],
            {15: {"condition": "x > 100"}},
            None,
        )

    @pytest.mark.asyncio
    async def test_add_with_log_message(
        self,
        mock_manager: MagicMock,
        mock_session: MagicMock,
    ) -> None:
        mock_manager.get_session.return_value = mock_session
        mock_session.add_breakpoints.return_value = {"breakpoints": {"/path/to/test.py": [10]}, "results": []}

        result = await add_breakpoints(
            manager=mock_manager,
            session_id="abc123",
            lines=[10],
            options={10: {"logMessage": "x = {x}"}},
        )
        assert result["ok"] is True
        mock_session.add_breakpoints.assert_called_once_with(
            [10],
            {10: {"logMessage": "x = {x}"}},
            None,
        )

    @pytest.mark.asyncio
    async def test_add_without_options(
        self,
        mock_manager: MagicMock,
        mock_session: MagicMock,
    ) -> None:
        mock_manager.get_session.return_value = mock_session
        mock_session.add_breakpoints.return_value = {"breakpoints": {"/path/to/test.py": [10, 20]}, "results": []}

        result = await add_breakpoints(
            manager=mock_manager,
            session_id="abc123",
            lines=[20],
        )
        assert result["ok"] is True
        mock_session.add_breakpoints.assert_called_once_with([20], None, None)


# ---------------------------------------------------------------------------
# Exception breakpoints
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_exception_info_requires_a_live_session(mock_manager: MagicMock) -> None:
    mock_manager.get_session.return_value = None
    with pytest.raises(SessionNotFoundError):
        await get_exception_info(mock_manager, "missing", thread_id=1)


class TestSetExceptionBreakpoints:
    @pytest.mark.asyncio
    async def test_set_exception_breakpoints_success(
        self,
        mock_manager: MagicMock,
        mock_session: MagicMock,
    ) -> None:
        mock_manager.get_session.return_value = mock_session
        mock_session.set_exception_breakpoints.return_value = {
            "body": {"breakpoints": []},
        }

        result = await set_exception_breakpoints(
            manager=mock_manager,
            session_id="abc123",
            filters=["raised", "uncaught"],
        )
        assert result["ok"] is True
        mock_session.set_exception_breakpoints.assert_called_once_with(
            ["raised", "uncaught"],
        )

    @pytest.mark.asyncio
    async def test_set_exception_breakpoints_empty_clears(
        self,
        mock_manager: MagicMock,
        mock_session: MagicMock,
    ) -> None:
        mock_manager.get_session.return_value = mock_session
        mock_session.set_exception_breakpoints.return_value = {
            "body": {"breakpoints": []},
        }

        result = await set_exception_breakpoints(
            manager=mock_manager,
            session_id="abc123",
            filters=[],
        )
        assert result["ok"] is True
        mock_session.set_exception_breakpoints.assert_called_once_with([])

    @pytest.mark.asyncio
    async def test_set_exception_breakpoints_session_not_found(
        self,
        mock_manager: MagicMock,
    ) -> None:
        mock_manager.get_session.return_value = None

        with pytest.raises(SessionNotFoundError):
            await set_exception_breakpoints(
                manager=mock_manager,
                session_id="nonexistent",
                filters=["raised"],
            )


# ---------------------------------------------------------------------------
# Set variable
# ---------------------------------------------------------------------------


class TestSetVariable:
    @pytest.mark.asyncio
    async def test_set_variable_success(
        self,
        mock_manager: MagicMock,
        mock_session: MagicMock,
    ) -> None:
        mock_manager.get_session.return_value = mock_session
        mock_session.set_variable.return_value = {
            "body": {"value": "99", "type": "int"},
        }

        result = await set_variable(
            manager=mock_manager,
            session_id="abc123",
            variables_reference=100,
            name="x",
            value="99",
        )
        assert result["ok"] is True
        assert result["data"]["body"]["value"] == "99"
        mock_session.set_variable.assert_called_once_with(100, "x", "99")

    @pytest.mark.asyncio
    async def test_set_variable_session_not_found(
        self,
        mock_manager: MagicMock,
    ) -> None:
        mock_manager.get_session.return_value = None

        with pytest.raises(SessionNotFoundError):
            await set_variable(
                manager=mock_manager,
                session_id="nonexistent",
                variables_reference=100,
                name="x",
                value="99",
            )


# ---------------------------------------------------------------------------
# Watch expressions
# ---------------------------------------------------------------------------


class TestAddWatch:
    @pytest.mark.asyncio
    async def test_add_watch_success(
        self,
        mock_manager: MagicMock,
        mock_session: MagicMock,
    ) -> None:
        mock_manager.get_session.return_value = mock_session
        mock_session.add_watch.return_value = ["x", "page.url"]

        result = await add_watch(
            manager=mock_manager,
            session_id="abc123",
            expression="page.url",
        )
        assert result["ok"] is True
        assert result["data"]["watches"] == ["x", "page.url"]

    @pytest.mark.asyncio
    async def test_add_watch_session_not_found(
        self,
        mock_manager: MagicMock,
    ) -> None:
        mock_manager.get_session.return_value = None

        with pytest.raises(SessionNotFoundError):
            await add_watch(
                manager=mock_manager,
                session_id="nonexistent",
                expression="x",
            )


class TestRemoveWatch:
    @pytest.mark.asyncio
    async def test_remove_watch_success(
        self,
        mock_manager: MagicMock,
        mock_session: MagicMock,
    ) -> None:
        mock_manager.get_session.return_value = mock_session
        mock_session.remove_watch.return_value = ["x"]

        result = await remove_watch(
            manager=mock_manager,
            session_id="abc123",
            expression="page.url",
        )
        assert result["ok"] is True
        assert result["data"]["watches"] == ["x"]


class TestListWatches:
    @pytest.mark.asyncio
    async def test_list_watches_success(
        self,
        mock_manager: MagicMock,
        mock_session: MagicMock,
    ) -> None:
        mock_manager.get_session.return_value = mock_session
        mock_session.list_watches.return_value = ["x", "y"]

        result = await list_watches(
            manager=mock_manager,
            session_id="abc123",
        )
        assert result["ok"] is True
        assert result["data"]["watches"] == ["x", "y"]


class TestEvaluateWatches:
    @pytest.mark.asyncio
    async def test_evaluate_watches_success(
        self,
        mock_manager: MagicMock,
        mock_session: MagicMock,
    ) -> None:
        mock_manager.get_session.return_value = mock_session
        mock_session.evaluate_watches.return_value = [
            {"expression": "x", "result": "42"},
            {"expression": "y", "result": "'hello'"},
        ]

        result = await evaluate_watches(
            manager=mock_manager,
            session_id="abc123",
            frame_id=42,
        )
        assert result["ok"] is True
        assert len(result["data"]["results"]) == 2
        assert result["data"]["results"][0]["expression"] == "x"

    @pytest.mark.asyncio
    async def test_evaluate_watches_session_not_found(
        self,
        mock_manager: MagicMock,
    ) -> None:
        mock_manager.get_session.return_value = None

        with pytest.raises(SessionNotFoundError):
            await evaluate_watches(
                manager=mock_manager,
                session_id="nonexistent",
                frame_id=42,
            )


# ---------------------------------------------------------------------------
# Pause / Goto
# ---------------------------------------------------------------------------


class TestPause:
    @pytest.mark.asyncio
    async def test_pause_success(
        self,
        mock_manager: MagicMock,
        mock_session: MagicMock,
    ) -> None:
        mock_manager.get_session.return_value = mock_session

        result = await pause(
            manager=mock_manager,
            session_id="abc123",
            thread_id=1,
        )
        assert result["ok"] is True
        mock_session.pause.assert_called_once_with(1)

    @pytest.mark.asyncio
    async def test_pause_session_not_found(
        self,
        mock_manager: MagicMock,
    ) -> None:
        mock_manager.get_session.return_value = None

        with pytest.raises(SessionNotFoundError):
            await pause(
                manager=mock_manager,
                session_id="nonexistent",
                thread_id=1,
            )


class TestGotoTargets:
    @pytest.mark.asyncio
    async def test_goto_targets_success(
        self,
        mock_manager: MagicMock,
        mock_session: MagicMock,
    ) -> None:
        mock_manager.get_session.return_value = mock_session
        mock_session.goto_targets.return_value = {
            "body": {"targets": [{"id": 1, "label": "line 15", "line": 15}]},
        }

        result = await goto_targets(
            manager=mock_manager,
            session_id="abc123",
            line=15,
        )
        assert result["ok"] is True
        assert result["data"]["body"]["targets"][0]["line"] == 15

    @pytest.mark.asyncio
    async def test_goto_targets_session_not_found(
        self,
        mock_manager: MagicMock,
    ) -> None:
        mock_manager.get_session.return_value = None

        with pytest.raises(SessionNotFoundError):
            await goto_targets(
                manager=mock_manager,
                session_id="nonexistent",
                line=15,
            )


class TestGoto:
    @pytest.mark.asyncio
    async def test_goto_success(
        self,
        mock_manager: MagicMock,
        mock_session: MagicMock,
    ) -> None:
        mock_manager.get_session.return_value = mock_session

        result = await goto(
            manager=mock_manager,
            session_id="abc123",
            thread_id=1,
            target_id=5,
        )
        assert result["ok"] is True
        mock_session.goto.assert_called_once_with(1, 5)

    @pytest.mark.asyncio
    async def test_goto_session_not_found(
        self,
        mock_manager: MagicMock,
    ) -> None:
        mock_manager.get_session.return_value = None

        with pytest.raises(SessionNotFoundError):
            await goto(
                manager=mock_manager,
                session_id="nonexistent",
                thread_id=1,
                target_id=5,
            )
