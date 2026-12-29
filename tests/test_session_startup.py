"""Unit tests for DebugSession startup: the connect timeout and failure cleanup.

The subprocess is mocked. A loopback socket or a mock stands in for
debugpy so these tests exercise only the startup path.  The last test
is the exception: it launches a real program.
"""

import socket
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from typing import TYPE_CHECKING
from unittest.mock import MagicMock, patch

import pytest

from py_debug_mcp.launch_config import LaunchConfig
from py_debug_mcp.process_output import OutputTail
from py_debug_mcp.server.session_manager import DEFAULT_CONNECT_TIMEOUT, DebugSession, SessionManager


if TYPE_CHECKING:
    from pathlib import Path


def _child_without_pipes() -> MagicMock:
    child = MagicMock()
    child.stdout = None
    child.stderr = None
    child.poll.return_value = None  # still running
    return child


def _printed(text: bytes) -> OutputTail:
    """Output that has been read to its end, as the drain thread leaves it."""
    tail = OutputTail()
    tail.append(text)
    tail.drained.set()
    return tail


class TestStartupFailureCleanup:
    def test_shutdown_interrupts_a_session_waiting_for_initialize(self) -> None:
        child = _child_without_pipes()
        manager = SessionManager()
        with (
            socket.create_server(("127.0.0.1", 0)) as adapter,
            patch("py_debug_mcp.server.session_manager._find_free_port", return_value=adapter.getsockname()[1]),
            patch.object(LaunchConfig, "start", return_value=child),
            ThreadPoolExecutor() as pool,
        ):
            adapter.settimeout(5)
            launch = pool.submit(manager.create_session, script="demo.py", breakpoint_lines=[], runner=[])
            with adapter.accept()[0] as peer:
                peer.settimeout(5)
                assert peer.recv(4096)  # The session has begun setup. Withhold the response.
                stop = pool.submit(manager.terminate_all)
                with pytest.raises(RuntimeError, match="shutting down"):
                    launch.result(timeout=5)
                stop.result(timeout=5)
        child.terminate.assert_called_once_with()

    def test_shutdown_during_configuration_done_reaches_disconnect(self) -> None:
        manager = SessionManager()
        shutdown = manager._shutting_down  # noqa: SLF001
        dap = MagicMock()
        # The reply arrives before the next cancellation poll. Registration
        # is the first place the worker notices shutdown.
        dap.configuration_done.side_effect = shutdown.set
        seen = []
        dap.disconnect.side_effect = lambda **_: seen.append(dap.startup_cancel)
        with (
            patch.object(LaunchConfig, "start", return_value=_child_without_pipes()),
            patch("py_debug_mcp.server.session_manager.DAPClient", return_value=dap),
            pytest.raises(RuntimeError, match="shutting down"),
        ):
            manager.create_session(script="demo.py", breakpoint_lines=[], runner=[])

        assert seen == [shutdown]

    def test_child_is_terminated_when_dap_connect_fails(self) -> None:
        child = _child_without_pipes()
        manager = SessionManager()
        with (
            patch.object(LaunchConfig, "start", return_value=child) as popen,
            patch.object(DebugSession, "_connect_dap", side_effect=ConnectionRefusedError("refused")),
            pytest.raises(ConnectionRefusedError, match="refused"),
        ):
            manager.create_session(script="demo.py", breakpoint_lines=[], runner=[])

        assert popen.call_count == 1
        child.terminate.assert_called_once_with()

    def test_child_and_dap_connection_are_closed_when_dap_setup_fails(self) -> None:
        child = _child_without_pipes()
        dap = MagicMock()
        dap.initialize.side_effect = RuntimeError("DAP initialize failed")
        manager = SessionManager()
        with (
            patch.object(LaunchConfig, "start", return_value=child),
            patch("py_debug_mcp.server.session_manager.DAPClient", return_value=dap),
            pytest.raises(RuntimeError, match="DAP initialize failed"),
        ):
            manager.create_session(script="demo.py", breakpoint_lines=[], runner=[])

        dap.disconnect.assert_called_once()
        child.terminate.assert_called_once_with()

    def test_failed_session_is_not_registered(self) -> None:
        child = _child_without_pipes()
        manager = SessionManager()
        with (
            patch.object(LaunchConfig, "start", return_value=child),
            patch.object(DebugSession, "_connect_dap", side_effect=ConnectionRefusedError("refused")),
            pytest.raises(ConnectionRefusedError),
        ):
            manager.create_session(script="demo.py", breakpoint_lines=[], runner=[])

        # Nothing is left for shutdown to clean up, and the child was not signalled twice.
        manager.terminate_all()
        child.terminate.assert_called_once_with()


class TestConnectTimeout:
    def test_gives_up_at_the_connect_timeout_and_says_how_to_extend_it(self) -> None:
        child = _child_without_pipes()
        dap = MagicMock()
        dap.connect.side_effect = ConnectionRefusedError(111, "Connection refused")
        manager = SessionManager()
        started = time.monotonic()
        with (
            patch.object(LaunchConfig, "start", return_value=child),
            patch("py_debug_mcp.server.session_manager.DAPClient", return_value=dap),
            pytest.raises(TimeoutError, match=r"within 0\.3 s.*still running.*`connect_timeout`") as raised,
        ):
            manager.create_session(script="demo.py", breakpoint_lines=[], runner=[], connect_timeout=0.3)

        assert 0.3 <= time.monotonic() - started < 5
        assert isinstance(raised.value.__cause__, ConnectionRefusedError)
        assert dap.connect.call_count >= 2
        child.terminate.assert_called_once_with()

    def test_keeps_trying_until_debugpy_listens(self) -> None:
        child = _child_without_pipes()
        dap = MagicMock()
        dap.connect.side_effect = [ConnectionRefusedError(), ConnectionRefusedError(), None]
        manager = SessionManager()
        with (
            patch.object(LaunchConfig, "start", return_value=child),
            patch("py_debug_mcp.server.session_manager.DAPClient", return_value=dap),
        ):
            session = manager.create_session(script="demo.py", breakpoint_lines=[], runner=[], connect_timeout=5)

        assert dap.connect.call_count == 3
        assert manager.get_session(session.session_id) is session
        assert dap.startup_cancel is None

    def test_default_allows_for_a_slow_runner(self) -> None:
        assert DEFAULT_CONNECT_TIMEOUT >= 30

    def test_stops_at_once_when_the_process_exits_before_listening(self) -> None:
        child = _child_without_pipes()
        child.poll.return_value = 2
        child.returncode = 2
        dap = MagicMock()
        manager = SessionManager()
        started = time.monotonic()
        with (
            patch.object(LaunchConfig, "start", return_value=child),
            patch("py_debug_mcp.server.session_manager.DAPClient", return_value=dap),
            pytest.raises(RuntimeError, match="exited with code 2 before debugpy accepted a connection"),
        ):
            manager.create_session(script="demo.py", breakpoint_lines=[], runner=[], connect_timeout=30)

        assert time.monotonic() - started < 5
        dap.connect.assert_not_called()

    @pytest.mark.parametrize("bad", [0, -1.5])
    def test_rejects_a_connect_timeout_that_is_not_positive(self, bad: float) -> None:
        manager = SessionManager()
        with (
            patch.object(LaunchConfig, "start") as popen,
            pytest.raises(ValueError, match="`connect_timeout` must be greater than 0"),
        ):
            manager.create_session(script="demo.py", breakpoint_lines=[], runner=[], connect_timeout=bad)

        popen.assert_not_called()


class TestFailureAfterConnecting:
    """Whatever accepted the connection does not have to be a debugger that answers."""

    def test_stops_at_once_when_the_process_exits_during_setup(self) -> None:
        child = _child_without_pipes()
        child.stderr = MagicMock()
        manager = SessionManager()
        with (
            socket.create_server(("127.0.0.1", 0)) as listener,
            patch("py_debug_mcp.server.session_manager._find_free_port", return_value=listener.getsockname()[1]),
            patch("py_debug_mcp.server.session_manager.start_pipe_drain", return_value=_printed(b"RuntimeError: cannot listen\n")),
            patch.object(LaunchConfig, "start", return_value=child),
            ThreadPoolExecutor() as pool,
        ):
            listener.settimeout(5)
            launch = pool.submit(manager.create_session, script="demo.py", breakpoint_lines=[], runner=[])
            with listener.accept()[0] as peer:
                peer.settimeout(5)
                assert peer.recv(4096)  # The session waits for an answer that does not come.
                child.returncode = 1
                child.poll.return_value = 1
                # The wait for the answer itself is 30 s.
                with pytest.raises(RuntimeError, match=r"exited with code 1 before the debug session was ready\.\nRuntimeError: cannot listen$"):
                    launch.result(timeout=5)
        child.terminate.assert_called_once_with()

    @pytest.mark.parametrize("failure", [TimeoutError("Timed out waiting for response to seq 1"), ConnectionError("DAP connection closed")])
    def test_a_failed_exchange_says_that_the_process_runs_and_what_it_printed(self, failure: OSError) -> None:
        child = _child_without_pipes()
        child.stderr = MagicMock()
        child.wait.side_effect = subprocess.TimeoutExpired("demo.py", 0.25)
        dap = MagicMock()
        dap.initialize.side_effect = failure
        manager = SessionManager()
        with (
            patch("py_debug_mcp.server.session_manager._find_free_port", return_value=50123),
            patch("py_debug_mcp.server.session_manager.start_pipe_drain", return_value=_printed(b"a warning\n")),
            patch.object(LaunchConfig, "start", return_value=child),
            patch("py_debug_mcp.server.session_manager.DAPClient", return_value=dap),
            pytest.raises(type(failure)) as raised,
        ):
            manager.create_session(script="demo.py", breakpoint_lines=[], runner=[])

        assert str(raised.value) == (
            f"The debug session did not start: {failure}. The server had connected to 127.0.0.1:50123, "
            "and the launched process is still running.\na warning"
        )
        assert raised.value.__cause__ is failure
        assert dap.startup_check is None
        child.terminate.assert_called_once_with()

    def test_a_connection_that_closes_because_the_process_exited_reports_the_exit(self) -> None:
        child = _child_without_pipes()
        child.stderr = MagicMock()

        def exited(timeout: float) -> int:
            assert timeout > 0
            child.returncode = 3
            child.poll.return_value = 3
            return 3

        # The exit is not visible yet when the connection closes.
        child.wait.side_effect = exited
        dap = MagicMock()
        dap.initialize.side_effect = ConnectionError("DAP connection closed")
        manager = SessionManager()
        with (
            patch("py_debug_mcp.server.session_manager.start_pipe_drain", return_value=_printed(b"Traceback of the program\n")),
            patch.object(LaunchConfig, "start", return_value=child),
            patch("py_debug_mcp.server.session_manager.DAPClient", return_value=dap),
            pytest.raises(RuntimeError, match=r"exited with code 3 before the debug session was ready\.\nTraceback of the program$"),
        ):
            manager.create_session(script="demo.py", breakpoint_lines=[], runner=[])

    def test_the_exit_of_a_short_program_does_not_fail_its_launch(self) -> None:
        """The program runs from configurationDone on and can end before the reply is read."""
        dap = MagicMock()
        checks = []
        dap.initialize.side_effect = lambda: checks.append(dap.startup_check)
        dap.configuration_done.side_effect = lambda: checks.append(dap.startup_check)
        manager = SessionManager()
        with (
            patch.object(LaunchConfig, "start", return_value=_child_without_pipes()),
            patch("py_debug_mcp.server.session_manager.DAPClient", return_value=dap),
        ):
            manager.create_session(script="demo.py", breakpoint_lines=[], runner=[])

        assert checks[0] is not None
        assert checks[1] is None

    def test_a_port_that_another_listener_holds_fails_the_launch_in_debugpy_s_own_words(self, tmp_path: Path) -> None:
        """The server reaches the other listener, and the real debugpy exits because it cannot listen there."""
        (tmp_path / "app.py").write_text("pass\n")
        manager = SessionManager()
        started = time.monotonic()
        with (
            socket.create_server(("127.0.0.1", 0)) as other,
            patch("py_debug_mcp.server.session_manager._find_free_port", return_value=other.getsockname()[1]),
            pytest.raises(RuntimeError, match="exited with code 1 before the debug session was ready") as raised,
        ):
            manager.create_session(cwd=str(tmp_path), script="app.py", python_executable=sys.executable, breakpoint_lines=[])

        assert "Can't listen for client connections" in str(raised.value)
        # A wait for the answer of the other listener would take 30 s.
        assert time.monotonic() - started < 25
