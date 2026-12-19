"""Native Windows process lifetime tests. Keep handles open across teardown."""

import ctypes as ct
import json
import shutil
import signal
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager, nullcontext
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import Mock

import pytest

from py_debug_mcp.launch_environment import LaunchEnvironment
from py_debug_mcp.server.mcp_app import terminate_sessions_on_signal
from py_debug_mcp.server.session_manager import _resolve_env, DebugSession, SessionManager
from tests.server_process import wait_until


if TYPE_CHECKING:
    from collections.abc import Iterator

if sys.platform != "win32":
    raise pytest.skip.Exception("Windows Job Objects", allow_module_level=True)

from py_debug_mcp import windows_process as win


_CHILD = """\
import os, time
from pathlib import Path
Path('child.tmp').write_text(str(os.getpid()))
Path('child.tmp').rename('child.pid')
time.sleep(60)
"""
_FAMILY = f"""\
import os, sys, subprocess, time
from pathlib import Path
Path('parent.pid').write_text(str(os.getpid()))
subprocess.Popen([sys.executable, '-S', '-c', {_CHILD!r}])
"""


@pytest.fixture(params=["venv", "uv", "wrapper"])
def launch(request, tmp_path: Path, forwarding_runner: list[str]) -> dict:
    if request.param == "uv" and shutil.which("uv") is None:
        pytest.skip("requires uv")
    project = tmp_path / "test project"
    project.mkdir()
    env = {"UV_OFFLINE": "1", "UV_CACHE_DIR": str(tmp_path / "cache"), "UV_PYTHON": sys.executable}
    options = {"cwd": str(project), "env": env}
    if request.param != "uv":
        options["python_executable"] = sys.executable
    if request.param == "wrapper":
        options["runner"] = forwarding_runner
    return options


@pytest.fixture
def manager() -> Iterator[SessionManager]:
    sessions = SessionManager()
    try:
        yield sessions
    finally:
        sessions.terminate_all()


def _read_pid(path: Path, timeout: float = 20) -> int:
    # The renamed file can be visible before Windows lets us open it.
    deadline = time.monotonic() + timeout
    while True:
        try:
            return int(path.read_text())
        except (FileNotFoundError, PermissionError):
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.1)


def test_read_pid_waits_for_read_access() -> None:
    path = Mock(spec=Path)
    path.read_text.side_effect = [FileNotFoundError(), PermissionError(), "123"]
    assert _read_pid(path) == 123


def test_read_pid_reports_persistent_denial_and_invalid_data() -> None:
    path = Mock(spec=Path)
    path.read_text.side_effect = [PermissionError("denied"), "invalid"]
    with pytest.raises(PermissionError, match="denied"):
        _read_pid(path, timeout=0)
    with pytest.raises(ValueError, match="invalid"):
        _read_pid(path)


@contextmanager
def _watch(path: Path) -> Iterator[int]:
    pid = _read_pid(path)
    handle = win._open(0x100000, 0, pid)  # noqa: SLF001 - SYNCHRONIZE
    if not handle:
        raise ct.WinError(ct.get_last_error())
    try:
        assert not _gone(handle)
        yield handle
    finally:
        win._close(handle)  # noqa: SLF001


def _gone(handle: int, timeout: float = 0) -> bool:
    return win._signaled(handle, timeout)  # noqa: SLF001


@pytest.mark.parametrize("finished", [False, True])
def test_session_owns_children_until_removed(manager, launch, finished) -> None:
    project = Path(launch["cwd"])
    (project / "app.py").write_text(_FAMILY + ("print('done')\n" if finished else "time.sleep(60)\n"))
    session = manager.create_session(script="app.py", breakpoint_lines=[], **launch)
    with _watch(project / "child.pid") as child:
        if finished:
            assert session.proc.wait(timeout=15) == 0
            assert manager.list_sessions() == []
            assert manager.list_sessions(include_exited=True)[0]["session_id"] == session.session_id
            assert not _gone(child)
        manager.terminate_session(session.session_id)
        project.rename(project.with_name("moved"))
        assert _gone(child)
        assert manager.get_session(session.session_id) is None
        assert session.stdout_buf.drained.wait(2)


def test_failed_start_ends_children(manager, launch, monkeypatch) -> None:
    project = Path(launch["cwd"])
    (project / "app.py").write_text(_FAMILY + "time.sleep(60)\n")
    with ExitStack() as stack:
        handles = []

        setup = DebugSession._setup_dap  # noqa: SLF001

        def fail_after_launch(session) -> None:
            setup(session)
            handles.append(stack.enter_context(_watch(project / "child.pid")))
            raise RuntimeError("startup failed")

        monkeypatch.setattr("py_debug_mcp.server.session_manager.DebugSession._setup_dap", fail_after_launch)
        with pytest.raises(RuntimeError, match="startup failed"):
            manager.create_session(script="app.py", breakpoint_lines=[], **launch)
        assert _gone(handles[0])
        project.rename(project.with_name("moved"))


@pytest.fixture
def slow_launch(launch) -> dict:
    project = Path(launch["cwd"])
    (project / "sitecustomize.py").write_text(_FAMILY + "time.sleep(60)\n")
    launch["env"]["PYTHONPATH"] = str(project)
    if "runner" in launch:
        # Load sitecustomize in the target interpreter only.
        launch["runner"].insert(1, "-S")
    return launch


@pytest.mark.parametrize("signum", [signal.SIGINT, signal.SIGBREAK])
def test_shutdown_stops_a_pending_launch(manager, slow_launch, signum, monkeypatch) -> None:
    project = Path(slow_launch["cwd"])
    (project / "app.py").write_text("raise AssertionError('late start')\n")
    # Exercise the installed handlers without sending events to the test console.
    handlers = {}
    monkeypatch.setattr(signal, "signal", handlers.__setitem__)
    terminate_sessions_on_signal(manager)
    with ThreadPoolExecutor() as pool:
        pending = pool.submit(manager.create_session, script="app.py", breakpoint_lines=[], connect_timeout=120, **slow_launch)
        with _watch(project / "child.pid") as child, _watch(project / "parent.pid") as parent:
            with pytest.raises(SystemExit) as stopped:
                handlers[signum](signum, None)
            assert stopped.value.code == 0
            with pytest.raises(RuntimeError, match="shutting down"):
                pending.result(timeout=5)
            assert _gone(parent)
            assert _gone(child)
            project.rename(project.with_name("moved"))


@pytest.mark.parametrize("cancel", [False, True])
def test_probe_stops_its_tree(manager, slow_launch, cancel) -> None:
    project = Path(slow_launch["cwd"])
    event = threading.Event()
    with ThreadPoolExecutor() as pool:
        probe = pool.submit(manager.check_environment, **slow_launch, cancel=event, connect_timeout=30 if cancel else 3)
        with _watch(project / "child.pid") as child, _watch(project / "parent.pid") as parent:
            if cancel:
                event.set()
                with pytest.raises(RuntimeError, match="cancelled"):
                    probe.result(timeout=8)
            else:
                with pytest.raises(TimeoutError, match="connect_timeout"):
                    probe.result(timeout=8)
            assert _gone(parent)
            assert _gone(child)
            project.rename(project.with_name("moved"))


def test_server_death_ends_session(launch) -> None:
    project = Path(launch["cwd"])
    (project / "app.py").write_text(_FAMILY + "time.sleep(60)\n")
    # Exit the actual server interpreter, even if sys.executable is a venv
    # launcher. No Python finalizers or shutdown handlers run on os._exit.
    driver = """
import json, os, sys
from py_debug_mcp.server.session_manager import SessionManager
from tests.server_process import wait_until
from pathlib import Path
manager = SessionManager()
manager.create_session(script="app.py", breakpoint_lines=[], **json.loads(sys.argv[1]))
wait_until(Path(sys.argv[2]).exists, timeout=30)
os._exit(42)
"""
    stop = project / "stop"
    with subprocess.Popen([sys.executable, "-c", driver, json.dumps(launch), str(stop)]) as server:
        try:
            with _watch(project / "child.pid") as child, _watch(project / "parent.pid") as parent:
                stop.touch()
                assert server.wait(timeout=10) == 42
                assert _gone(child, 5)
                assert _gone(parent, 5)
        finally:
            stop.touch()


def test_cleanup_failure_preserves_startup_error(manager, tmp_path: Path, monkeypatch, caplog) -> None:
    def fail_connect(_session):
        raise RuntimeError("debugger connection failed")

    def fail_cleanup(_process):
        raise TimeoutError("cleanup timed out")

    monkeypatch.setattr(DebugSession, "_connect_dap", fail_connect)
    monkeypatch.setattr(win.WindowsProcess, "terminate", fail_cleanup)
    with pytest.raises(RuntimeError, match="debugger connection failed") as raised:
        manager.create_session(cwd=str(tmp_path), script="app.py", breakpoint_lines=[], python_executable=sys.executable)
    assert "cleanup timed out" in raised.value.__notes__[0]
    assert "cleanup timed out" in caplog.text
    assert "debugger connection failed" not in caplog.text
    assert manager.list_sessions(include_exited=True) == []


@pytest.mark.parametrize("failure", ["timeout", "cancel", "none"])
def test_probe_reports_cleanup_failure_without_masking_primary_error(monkeypatch, failure, caplog) -> None:
    event = threading.Event()
    start = LaunchEnvironment.start

    def start_probe(*args, **kwargs):
        process = start(*args, **kwargs)
        if failure == "cancel":
            event.set()
        return process

    def fail_cleanup(_process):
        raise PermissionError("cleanup denied")

    monkeypatch.setattr(LaunchEnvironment, "start", start_probe)
    monkeypatch.setattr(win.WindowsProcess, "terminate", fail_cleanup)
    launch = LaunchEnvironment(python_executable=sys.executable)
    if failure == "none":
        with pytest.raises(PermissionError, match="cleanup denied"):
            launch.check(timeout=10)
        return
    expected = TimeoutError if failure == "timeout" else RuntimeError
    with pytest.raises(expected, match="connect_timeout" if failure == "timeout" else "cancelled") as raised:
        launch.check(timeout=0 if failure == "timeout" else 10, cancel=event)
    assert "cleanup denied" in raised.value.__notes__[0]
    assert "cleanup denied" in caplog.text


@pytest.mark.parametrize("busy", [False, True])
def test_stalled_disconnect_does_not_delay_job_stop(manager, tmp_path: Path, busy: bool) -> None:
    project = tmp_path / "session"
    session = _launch_family(manager, project)
    assert session.dap is not None
    assert session.dap.sock is not None
    stalled = Mock()
    stalled.sendall.side_effect = BlockingIOError
    # Keep the real connection open while substituting a stalled socket.
    with session.dap.sock, _watch(project / "child.pid") as child:
        session.dap.sock = stalled
        with session._dap_lock if busy else nullcontext():  # noqa: SLF001
            assert manager.terminate_session(session.session_id)
        if busy:
            stalled.sendall.assert_not_called()
        else:
            stalled.settimeout.assert_called_once_with(0)
            stalled.sendall.assert_called_once()
        stalled.close.assert_called_once()
        assert session.dap.sock is None
        assert _gone(child)


def test_capture_precedes_debugger_disconnect(manager, tmp_path: Path, monkeypatch) -> None:
    project = tmp_path / "session"
    session = _launch_family(manager, project)
    assert session.dap is not None
    child_pid = project / "child.pid"
    with _watch(child_pid) as child:
        pid = _read_pid(child_pid)
        events = []
        original = win._open  # noqa: SLF001
        original_disconnect = session.dap.disconnect

        def record_open(access, inherit, target):
            handle = original(access, inherit, target)
            if target == pid and handle:
                events.append("child handle")
            return handle

        def disconnect(**kwargs):
            # A real disconnect can make a child disappear from the job
            # before its process handle signals.
            events.append("disconnect")
            original_disconnect(**kwargs)

        monkeypatch.setattr(win, "_open", record_open)
        monkeypatch.setattr(session.dap, "disconnect", disconnect)
        assert manager.terminate_session(session.session_id)
        assert events == ["child handle", "disconnect"]
        assert _gone(child)


@pytest.mark.parametrize("failure", ["_limits", "_members"])
def test_failed_snapshot_cannot_be_verified_by_empty_retry(manager, tmp_path: Path, monkeypatch, failure) -> None:
    project = tmp_path / "session"
    session = _launch_family(manager, project)
    assert session.proc is not None

    def deny_snapshot(*_args, **_kwargs):
        raise PermissionError("snapshot denied")

    with _watch(project / "child.pid") as child:
        with monkeypatch.context() as patch:
            patch.setattr(win, failure, deny_snapshot)
            with pytest.raises(PermissionError, match="snapshot denied"):
                manager.terminate_session(session.session_id)
        assert _gone(child, 5)
        session.proc.wait(timeout=5)
        # Even though the test holds the child's handle, the server never
        # had its PID and cannot verify the exit on its own.
        with pytest.raises(OSError, match=r"cannot verify.*restart"):
            manager.terminate_session(session.session_id)
        assert manager.get_session(session.session_id) is session
        assert manager.list_sessions()[0]["status"] == "disconnected"


def test_denied_child_handle_still_stops_job(manager, tmp_path: Path, monkeypatch) -> None:
    (tmp_path / "app.py").write_text(_FAMILY + "time.sleep(60)\n")
    session = manager.create_session(cwd=str(tmp_path), script="app.py", breakpoint_lines=[], python_executable=sys.executable)
    child_pid = tmp_path / "child.pid"
    with _watch(child_pid) as child:
        denied = _read_pid(child_pid)
        original = win._open  # noqa: SLF001

        def open_except_child(access, inherit, pid):
            if pid == denied:
                ct.set_last_error(5)
                return 0
            return original(access, inherit, pid)

        with monkeypatch.context() as patch:
            patch.setattr(win, "_open", open_except_child)
            with pytest.raises(PermissionError):
                manager.terminate_session(session.session_id)
            assert manager.get_session(session.session_id) is session
            assert _gone(child, 3)
            session.proc.wait(timeout=5)
            assert manager.list_sessions()[0]["status"] == "disconnected"
            assert session.get_status()["alive"] is False

            # Even an empty job cannot prove that a child whose handle we
            # missed has signaled. Keep reporting the denial until verified.
            patch.setattr(win, "_members", lambda *_: [])
            with pytest.raises(PermissionError):
                manager.terminate_session(session.session_id)
            assert manager.get_session(session.session_id) is session
        assert manager.terminate_session(session.session_id)
        tmp_path.rename(tmp_path.with_name("released"))


def test_normal_server_exit_cleans_up_before_finalization(tmp_path: Path) -> None:
    # Register cleanup before the first launch, as run_server does. The
    # sleeping target keeps the server's pipe readers blocked until stopped.
    (tmp_path / "app.py").write_text(_FAMILY + "time.sleep(60)\n")
    driver = """
import atexit, sys
from pathlib import Path
from py_debug_mcp.server.mcp_app import terminate_sessions_undisturbed
from py_debug_mcp.server.session_manager import SessionManager
from tests.server_process import wait_until
manager = SessionManager()
atexit.register(terminate_sessions_undisturbed, manager)
manager.create_session(cwd=sys.argv[1], script="app.py", breakpoint_lines=[], python_executable=sys.executable)
assert wait_until(Path(sys.argv[2]).exists, timeout=30)
"""
    stop = tmp_path / "stop"
    server = LaunchEnvironment().start([sys.executable, "-c", driver, str(tmp_path), str(stop)])
    try:
        with _watch(tmp_path / "child.pid") as child, _watch(tmp_path / "parent.pid") as parent:
            stop.touch()
            assert server.wait(timeout=10) == 0
            assert _gone(parent)
            assert _gone(child)
            assert b"Failed to stop" not in server.stderr.read()
    finally:
        server.terminate()


def test_cleanup_failure_is_reported_and_retryable(manager, tmp_path: Path, monkeypatch) -> None:
    (tmp_path / "app.py").write_text(_FAMILY + "time.sleep(60)\n")
    session = manager.create_session(cwd=str(tmp_path), script="app.py", breakpoint_lines=[], python_executable=sys.executable)
    with _watch(tmp_path / "child.pid") as child:
        with monkeypatch.context() as patch:
            stopping = threading.Event()
            release = threading.Event()

            def denied(*_args):
                stopping.set()
                assert release.wait(10)
                ct.set_last_error(5)
                return 0

            # Keep the launcher alive even if DAP would have stopped it.
            patch.setattr(session.dap, "disconnect", lambda **_kwargs: None)
            patch.setattr(win, "_end_job", denied)
            with ThreadPoolExecutor() as pool:
                removal = pool.submit(manager.terminate_session, session.session_id)
                try:
                    assert stopping.wait(5)
                    # A client that already holds the session must not see
                    # an exit while the outcome of termination is unknown.
                    assert session.wait_for_stopped(timeout=0) == {"status": "timeout"}
                    assert session.get_status()["status"] == "busy"
                finally:
                    release.set()
                with pytest.raises(PermissionError):
                    removal.result(timeout=5)
            assert manager.get_session(session.session_id) is session
            [visible] = manager.list_sessions()
            assert visible["session_id"] == session.session_id
            assert visible["status"] == "disconnected"
            status = session.get_status()
            assert status["status"] == "disconnected"
            assert status["alive"] is True
            with pytest.raises(RuntimeError, match="Retry terminate_session"):
                session.wait_for_stopped(timeout=0)
        manager.terminate_session(session.session_id)
        assert _gone(child)
        assert session.wait_for_stopped(timeout=0)["status"] == "exited"


def _launch_family(manager: SessionManager, project: Path) -> DebugSession:
    project.mkdir()
    (project / "app.py").write_text(_FAMILY + "time.sleep(60)\n")
    return manager.create_session(cwd=str(project), script="app.py", breakpoint_lines=[], python_executable=sys.executable)


def test_shutdown_closes_failed_job_and_stops_next_session(manager, tmp_path: Path, monkeypatch, caplog) -> None:
    one, two = tmp_path / "first", tmp_path / "second"
    first = _launch_family(manager, one)
    second = _launch_family(manager, two)

    assert first.proc is not None
    assert second.proc is not None

    def fail_stop():
        raise OSError("injected stop failure")

    with _watch(one / "child.pid") as child, _watch(two / "child.pid") as other:
        monkeypatch.setattr(first.proc, "terminate", fail_stop)
        manager.terminate_all()
        assert "Failed to stop a session during shutdown" in caplog.text
        assert "injected stop failure" in caplog.text
        assert _gone(child, 5)
        assert _gone(other, 5)
        first.proc.wait(timeout=5)
        second.proc.wait(timeout=5)
        assert manager.list_sessions(include_exited=True) == []


def test_parallel_jobs_keep_separate_streams_and_lifetimes(manager, tmp_path: Path) -> None:
    one, two = tmp_path / "first", tmp_path / "second"
    with ThreadPoolExecutor() as pool:
        first, second = pool.map(lambda project: _launch_family(manager, project), [one, two])
    with _watch(one / "child.pid") as child, _watch(two / "child.pid") as other:
        manager.terminate_session(first.session_id)
        assert _gone(child)
        assert first.stdout_buf.drained.wait(2)
        assert not _gone(other)
        manager.terminate_session(second.session_id)
        assert _gone(other)


def test_exited_wrapper_with_inherited_pipes_times_out(tmp_path: Path) -> None:
    runner = [sys.executable, "-c", _FAMILY]
    with ThreadPoolExecutor() as pool:
        probe = pool.submit(LaunchEnvironment(cwd=str(tmp_path), runner=runner).check, 2)
        with _watch(tmp_path / "child.pid") as child:
            with pytest.raises(TimeoutError, match="connect_timeout"):
                probe.result(timeout=8)
            assert _gone(child)


@pytest.mark.parametrize(("file_key", "call_key"), [("Path", "PATH"), ("PATH", "Path")])
def test_unicode_environment_quoting_and_exit_status(tmp_path: Path, file_key: str, call_key: str) -> None:
    project = tmp_path / "project λ"
    project.mkdir()
    arguments = ["", "two words", 'quotes "inside"', "trailing slash\\", "Δ"]
    code = """
import ctypes, json, os, sys
# Native lookup sees the first matching entry in the environment block.
path = ctypes.create_unicode_buffer(32768)
ctypes.windll.kernel32.GetEnvironmentVariableW("PATH", path, len(path))
print(json.dumps([os.getcwd(), os.environ["VALUE"], path.value, *sys.argv[1:]]))
sys.exit(23)
"""
    (project / "config.env").write_text(f"{file_key}=from-file\nVALUE=first\nValue=second\n")
    env = _resolve_env({"VALUE": "雪", call_key: str(project)}, "config.env", str(project))
    assert env is not None
    process = LaunchEnvironment(cwd=str(project), env=env).start([sys.executable, "-c", code, *arguments])
    try:
        assert process.wait(timeout=10) == 23
        assert json.loads(process.stdout.read()) == [str(project), "雪", str(project), *arguments]
    finally:
        process.terminate()


def test_discovery_uses_mixed_case_path_override(tmp_path: Path, monkeypatch) -> None:
    python = tmp_path / "python.exe"
    python.touch()
    monkeypatch.setenv("PATH", "inherited")
    launch = LaunchEnvironment(runner=[], env={"Path": str(tmp_path)})
    [selected] = launch.python_argv()
    assert Path(selected).samefile(python)


def test_empty_environment_name_is_invalid() -> None:
    with pytest.raises(ValueError, match="Invalid environment"):
        LaunchEnvironment(env={"": "value"}).start([sys.executable, "-c", "pass"])


@pytest.mark.parametrize("deny", [False, True])
def test_nested_job_launch(tmp_path: Path, deny: bool) -> None:
    """An outer job can prohibit any more children. Never retry outside a job."""
    ready, go, ran = tmp_path / "ready", tmp_path / "go", tmp_path / "ran"
    driver = """
import sys
from pathlib import Path
from py_debug_mcp.launch_environment import LaunchEnvironment
from tests.server_process import wait_until
Path(sys.argv[1]).touch()
assert wait_until(Path(sys.argv[2]).exists, timeout=10)
command = [sys.executable, '-c', 'import pathlib, sys; pathlib.Path(sys.argv[1]).touch()', sys.argv[3]]
try:
    child = LaunchEnvironment().start(command)
except RuntimeError as error:
    print(error)
    sys.exit(42)
try:
    sys.exit(child.wait(timeout=5))
finally:
    child.terminate()
"""
    server = LaunchEnvironment().start([sys.executable, "-c", driver, str(ready), str(go), str(ran)])
    try:
        assert wait_until(ready.exists, timeout=10)
        if deny:
            win._limits(server._job, stopping=True)  # noqa: SLF001 - enforce a real outer job limit
        go.touch()
        assert server.wait(timeout=15) == (42 if deny else 0), server.stderr.read()
        if deny:
            assert b"Windows job" in server.stdout.read()
        assert ran.exists() is not deny
    finally:
        server.terminate()
