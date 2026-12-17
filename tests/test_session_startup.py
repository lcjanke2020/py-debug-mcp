"""Unit tests for DebugSession startup: the connect timeout and failure cleanup.

The subprocess is mocked. A loopback socket or a mock stands in for
debugpy so these tests exercise only the startup path.
"""

import socket
import time
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import MagicMock, patch

import pytest

from py_debug_mcp.launch_config import LaunchConfig
from py_debug_mcp.server.session_manager import DEFAULT_CONNECT_TIMEOUT, DebugSession, SessionManager


def _child_without_pipes() -> MagicMock:
    child = MagicMock()
    child.stdout = None
    child.stderr = None
    child.poll.return_value = None  # still running
    return child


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
