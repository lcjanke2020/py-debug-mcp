"""Tests that stopping the server ends the programs under debug.

These start the real server as a subprocess, open a debug session through
an MCP client, ask the server to stop and check that the debuggee is
gone.  The other server tests call the tool handlers in process and never
see the signal handling of the web server.

The stop is a signal on POSIX and a console event on Windows.  On Windows
a debuggee that is gone proves little: the system ends it when its server
dies in any way, and a program in the console of an event gets the event
itself.  The tests there also require the server's own account of its
cleanup, in its exit status and its log, and a debuggee that would have
recorded an event that reached it.
"""

import asyncio
import ctypes as ct
import json
import logging
import os
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from typing import Any, TYPE_CHECKING

import pytest
from mcp import ClientSession
from mcp.client.sse import sse_client

from py_debug_mcp.launch_environment import cleanup_after_error
from py_debug_mcp.server import session_manager
from py_debug_mcp.server.mcp_app import terminate_sessions_on_signal, terminate_sessions_undisturbed
from py_debug_mcp.server.session_manager import SessionManager
from tests.server_process import (
    FAILED_PROCESS_CLEANUP,
    FAILED_STOP,
    running_server,
    send_stop,
    SERVICE_STOP,
    STOP_SIGNALS,
    stopped_status,
    UNFINISHED_WORK,
    wait_until,
)


if TYPE_CHECKING:
    from pathlib import Path

if sys.platform == "win32":
    from py_debug_mcp import windows_process as win

    _SYNCHRONIZE_AND_TERMINATE = 0x100001
    _end_process = ct.WinDLL("kernel32", use_last_error=True).TerminateProcess
    _end_process.argtypes = (ct.c_void_p, ct.c_uint)

# Three tests slow the cleanup down with a shell runner that ignores SIGTERM;
# test_second_console_event_does_not_cut_cleanup_short does that on Windows.
# The fourth is about the signal settings that a POSIX program inherits.
requires_posix_runner = pytest.mark.skipif(os.name != "posix", reason="a POSIX shell runner that traps SIGTERM")
requires_uv = pytest.mark.skipif(shutil.which("uv") is None, reason="requires uv")
each_stop_signal = pytest.mark.parametrize("signum", STOP_SIGNALS, ids=[signum.name for signum in STOP_SIGNALS])

# On Windows a program that gets a console event itself records it and
# runs on.  If such a program is gone and has recorded nothing, its server
# ended it.
DEBUGGEE = """\
import os
import pathlib
import signal
import sys
import time


def record(signum, _frame):
    pathlib.Path(sys.argv[1] + ".event").write_text(signal.Signals(signum).name, encoding="utf-8")


if os.name == "nt":
    import ctypes

    # A process can inherit the setting to ignore Ctrl+C.
    ctypes.windll.kernel32.SetConsoleCtrlHandler(None, False)
    signal.signal(signal.SIGINT, record)
    signal.signal(signal.SIGBREAK, record)
pathlib.Path(sys.argv[1]).write_text(str(os.getpid()), encoding="utf-8")
# Python runs the handler of Ctrl+Break only between two sleeps.
end = time.monotonic() + 120
while time.monotonic() < end:
    time.sleep(0.1)
"""


class _Started:
    """A process that the server started, found through the PID file it wrote."""

    def __init__(self, pid: int) -> None:
        self.pid = pid
        self.handle = 0
        if sys.platform == "win32":
            # Windows can give the PID to another process as soon as this
            # one ends.  A handle keeps the later answers about this one.
            self.handle = win._open(_SYNCHRONIZE_AND_TERMINATE, 0, pid)  # noqa: SLF001
            if not self.handle:
                raise ct.WinError(ct.get_last_error())


def _is_running(process: _Started) -> bool:
    """Tell whether *process* is live; a zombie counts as gone."""
    if sys.platform == "win32":
        return not win._signaled(process.handle, 0)  # noqa: SLF001
    try:
        os.kill(process.pid, 0)
    except ProcessLookupError:
        return False
    with suppress(OSError):
        os.waitpid(process.pid, os.WNOHANG)
    result = subprocess.run(["ps", "-o", "stat=", "-p", str(process.pid)], capture_output=True, text=True, check=False)
    state = result.stdout.strip()
    return bool(state) and not state.startswith("Z")


async def _create_session(port: int, script: Path, pid_file: Path, runner: list[str] | None = None) -> None:
    async with sse_client(f"http://127.0.0.1:{port}/sse") as (read, write), ClientSession(read, write) as client:
        await client.initialize()
        result = await client.call_tool(
            "create_session",
            {
                "script": str(script),
                "args": [str(pid_file)],
                "breakpoint_lines": [],
                "runner": runner or [],
                "python_executable": sys.executable,
                "cwd": str(script.parent),
            },
        )
        text = getattr(result.content[0], "text", "")
        assert not result.isError, text
        assert json.loads(text)["ok"] is True, text


def _read_pid(pid_file: Path, what: str, timeout: float = 30) -> _Started:
    def written() -> bool:
        # Windows can refuse to open a file that is being written.
        with suppress(OSError):
            return pid_file.read_text(encoding="utf-8").strip() != ""
        return False

    assert wait_until(written, timeout=timeout), f"{what} did not start"
    return _Started(int(pid_file.read_text(encoding="utf-8")))


def _kill_leftover(process: _Started) -> None:
    """End *process* if a failed test left it running.  Call this once, after the last check."""
    if sys.platform == "win32":
        if _is_running(process):
            _end_process(process.handle, 1)
        win._close(process.handle)  # noqa: SLF001
    elif _is_running(process):
        os.kill(process.pid, signal.SIGKILL)


def _own_uv_cache(directory: Path) -> dict[str, str]:
    """Keep what a stopped uv leaves behind out of the user's cache.

    Windows ends uv at once, before it can remove its temporary environment.
    """
    return {"UV_CACHE_DIR": str(directory / "uv-cache")} if sys.platform == "win32" else {}


def _event_that_reached(pid_file: Path) -> str:
    """Return the console event that the debuggee of *pid_file* recorded, or an empty string."""
    record = pid_file.with_name(pid_file.name + ".event")
    return record.read_text(encoding="utf-8") if record.exists() else ""


def _assert_no_cleanup_failure(directory: Path) -> str:
    """Require a server log without a cleanup that failed or was left unfinished; return the log."""
    # The server writes paths in the code page of the system, so the log need not be UTF-8.
    log = (directory / "server.log").read_text(encoding="utf-8", errors="replace")
    for failure in (FAILED_STOP, UNFINISHED_WORK, FAILED_PROCESS_CLEANUP):
        assert failure not in log, log
    return log


def _assert_cleanup_finished(directory: Path, work: str) -> None:
    """Require the server's own account that its cleanup took on *work* and finished it.

    Windows ends the programs of a server that dies in any way, so their
    end shows nothing there.  Together with the exit status of
    `stopped_status`, which the server gives only when its cleanup has
    returned, the log shows that the cleanup found the work and stopped it.
    """
    log = _assert_no_cleanup_failure(directory)
    assert f"Shutting down: {work}" in log, log


_ONE_SESSION = "1 open session(s), 0 launch, termination or check operation(s) in progress"
_ONE_OPERATION = "0 open session(s), 1 launch, termination or check operation(s) in progress"


def test_the_server_of_a_test_ends_the_program_of_a_session_that_is_left_open(tmp_path: Path) -> None:
    """A test that fails does not terminate its session; the end of its server has to."""
    script = tmp_path / "sleeper.py"
    script.write_text(DEBUGGEE, encoding="utf-8")
    pid_file = tmp_path / "debuggee.pid"

    with running_server(tmp_path) as (proc, port):
        asyncio.run(_create_session(port, script, pid_file))
        debuggee = _read_pid(pid_file, "the debuggee")
        assert _is_running(debuggee)

    try:
        # The server was asked to end and was not killed, and it ended the program before it went.
        assert proc.returncode == stopped_status(SERVICE_STOP)
        assert not _is_running(debuggee), f"the debuggee (pid {debuggee.pid}) is still running after its server has ended"
        if sys.platform == "win32":
            _assert_cleanup_finished(tmp_path, _ONE_SESSION)
            assert not _event_that_reached(pid_file)
    finally:
        _kill_leftover(debuggee)


@requires_uv
@pytest.mark.asyncio
@each_stop_signal
async def test_signal_stops_environment_probe(server: tuple[subprocess.Popen[bytes], int], tmp_path: Path, signum: signal.Signals) -> None:
    """A long check must not keep running when its server is restarted."""
    proc, port = server
    pid_file = tmp_path / "probe.pid"
    (tmp_path / "sitecustomize.py").write_text(
        "import os, pathlib, time\npathlib.Path('probe.pid').write_text(str(os.getpid()))\ntime.sleep(30)\n",
    )
    env = {"PYTHONPATH": str(tmp_path), "UV_OFFLINE": "1", "UV_PYTHON": sys.executable, **_own_uv_cache(tmp_path)}
    options = {"cwd": str(tmp_path), "env": env, "connect_timeout": 60}
    async with sse_client(f"http://127.0.0.1:{port}/sse") as streams, ClientSession(*streams) as client:
        await client.initialize()
        call = asyncio.create_task(client.call_tool("check_environment", options))
        pid = await asyncio.to_thread(_read_pid, pid_file, "the environment probe")
        try:
            send_stop(proc, signum)
            async with asyncio.timeout(10):
                await asyncio.gather(call, return_exceptions=True)
            proc.wait(timeout=5)
            assert proc.returncode == stopped_status(signum)
            assert not _is_running(pid), "the environment probe outlived its server"
            if sys.platform == "win32":
                # The connection that closes cancels the check as well.  The check can be
                # over before the cleanup counts its work, so the log need not name it.
                _assert_no_cleanup_failure(tmp_path)
        finally:
            _kill_leftover(pid)


def test_no_environment_checks_during_shutdown() -> None:
    manager = SessionManager()
    manager.terminate_all()
    with pytest.raises(RuntimeError, match="check_environment: the server is shutting down"):
        manager.check_environment()


@each_stop_signal
def test_signal_ends_the_program_under_debug(
    server: tuple[subprocess.Popen[bytes], int],
    tmp_path: Path,
    signum: signal.Signals,
) -> None:
    proc, port = server
    script = tmp_path / "sleeper.py"
    script.write_text(DEBUGGEE, encoding="utf-8")
    pid_file = tmp_path / "debuggee.pid"

    asyncio.run(_create_session(port, script, pid_file))
    debuggee = _read_pid(pid_file, "the debuggee")
    assert _is_running(debuggee)

    try:
        send_stop(proc, signum)
        proc.wait(timeout=30)

        assert wait_until(lambda: not _is_running(debuggee), timeout=15), f"the debuggee (pid {debuggee.pid}) still runs after the server got {signum.name}"
        if signum == signal.SIGTERM:
            # The exit status must still show the signal: service managers
            # treat death by SIGTERM as a clean stop.
            assert proc.returncode == -signal.SIGTERM
        if sys.platform == "win32":
            assert proc.returncode == stopped_status(signum)
            _assert_cleanup_finished(tmp_path, _ONE_SESSION)
            assert not _event_that_reached(pid_file)
    finally:
        _kill_leftover(debuggee)


@pytest.mark.asyncio
@each_stop_signal
@pytest.mark.parametrize("mode", ["slow-runner", pytest.param("uv", marks=requires_uv)])
async def test_signal_while_a_session_is_starting(
    server: tuple[subprocess.Popen[bytes], int],
    tmp_path: Path,
    signum: signal.Signals,
    mode: str,
) -> None:
    """The server must stop the launch before the old 45-second wait expires."""
    proc, port = server
    script = tmp_path / "sleeper.py"
    script.write_text(DEBUGGEE, encoding="utf-8")
    marker = tmp_path / "debuggee.pid"
    options = {"script": str(script), "args": [str(marker)], "cwd": str(tmp_path), "breakpoint_lines": [], "connect_timeout": 120}
    delay = "import os, pathlib, sys, time\npathlib.Path('launched.pid').write_text(str(os.getpid()))\ntime.sleep(50)\n"
    if mode == "slow-runner":
        options.update(runner=[sys.executable, "-c", delay + "os.execvp(sys.argv[1], sys.argv[1:])"], python_executable=sys.executable)
    else:
        # Delay Python itself so that the default uv runner already has a child.
        (tmp_path / "sitecustomize.py").write_text(delay)
        options.update(env={"PYTHONPATH": str(tmp_path), "UV_OFFLINE": "1", "UV_PYTHON": sys.executable, **_own_uv_cache(tmp_path)})

    async with sse_client(f"http://127.0.0.1:{port}/sse") as streams, ClientSession(*streams) as client:
        await client.initialize()
        call = asyncio.create_task(client.call_tool("create_session", options))
        launched = await asyncio.to_thread(_read_pid, tmp_path / "launched.pid", "the launched process")
        try:
            send_stop(proc, signum)
            assert await asyncio.to_thread(proc.wait, timeout=15) == stopped_status(signum)
            assert not _is_running(launched)
            assert not marker.exists()
            if sys.platform == "win32":
                _assert_cleanup_finished(tmp_path, _ONE_OPERATION)
        finally:
            _kill_leftover(launched)
            call.cancel()
            await asyncio.gather(call, return_exceptions=True)


def test_shutdown_releases_the_adapter_before_the_first_connection(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Hold Python just before it connects back to the detached adapter.
    (tmp_path / "sitecustomize.py").write_text("""\
import sys, time
from pathlib import Path
def pause_connect(event, args):
    if event == "socket.connect":
        Path("connecting").touch()
        time.sleep(30)
if "--listen" in sys.argv:
    sys.addaudithook(pause_connect)
""")
    endpoints = tmp_path / "endpoints.json"
    env = {"DEBUGPY_ADAPTER_ENDPOINTS": str(endpoints), "PYTHONPATH": str(tmp_path)}
    (tmp_path / "app.py").write_text("pass")
    manager = SessionManager()
    # Keep the worker between connection attempts until shutdown wakes it.
    monkeypatch.setattr(session_manager, "_CONNECT_RETRY_INTERVAL", 15)
    with ThreadPoolExecutor() as pool:
        call = pool.submit(manager.create_session, cwd=str(tmp_path), script="app.py", python_executable=sys.executable, env=env, breakpoint_lines=[])
        try:
            assert wait_until(lambda: (tmp_path / "connecting").exists() and endpoints.exists() and endpoints.stat().st_size > 0, timeout=30)
            port = json.loads(endpoints.read_text())["client"]["port"]
        finally:
            manager.terminate_all()
        with pytest.raises(RuntimeError, match="shutting down"):
            call.result(timeout=5)

    if sys.platform == "win32":
        # The adapter is not detached there. It ends with the Job Object of
        # the launch, at once, and can leave its file behind. It must have
        # stopped listening; a connection would also release a stranded one.
        with socket.socket() as sock:
            sock.settimeout(1)
            assert sock.connect_ex(("127.0.0.1", port)) != 0, "the adapter outlived the cancelled launch"
        return

    # debugpy removes this file when its listeners close. Release the
    # adapter ourselves on failure so a regression can't strand it.
    if not wait_until(lambda: not endpoints.exists(), timeout=5):
        with suppress(OSError):
            socket.create_connection(("127.0.0.1", port), timeout=1).close()
        pytest.fail("the detached adapter outlived the cancelled launch")


@requires_posix_runner
def test_second_sigterm_does_not_cut_cleanup_short(
    server: tuple[subprocess.Popen[bytes], int],
    tmp_path: Path,
) -> None:
    """A second SIGTERM during a slow cleanup must not end the server before the cleanup is done."""
    proc, port = server
    script = tmp_path / "sleeper.py"
    script.write_text(DEBUGGEE, encoding="utf-8")
    launched_file = tmp_path / "launched.pid"
    # This runner ignores SIGTERM and outlives the program, so terminating
    # the session takes the full wait before the server kills the runner.
    runner = ["/bin/sh", "-c", f'trap "" TERM; echo $$ > "{launched_file}"; "$@"; exec sleep 300', "runner"]

    asyncio.run(_create_session(port, script, tmp_path / "debuggee.pid", runner))
    launched = _read_pid(launched_file, "the launched process")

    try:
        proc.send_signal(signal.SIGTERM)
        time.sleep(2)
        assert proc.poll() is None, "the cleanup was expected to still be running"
        proc.send_signal(signal.SIGTERM)
        proc.wait(timeout=30)

        assert wait_until(lambda: not _is_running(launched), timeout=5), f"the launched process (pid {launched.pid}) is still running after the server exited"
        assert proc.returncode == -signal.SIGTERM
    finally:
        _kill_leftover(launched)


@requires_posix_runner
@pytest.mark.parametrize("second", [signal.SIGTERM, signal.SIGINT], ids=["SIGTERM", "SIGINT"])
def test_signal_after_ctrl_c_does_not_cut_cleanup_short(
    server: tuple[subprocess.Popen[bytes], int],
    tmp_path: Path,
    second: signal.Signals,
) -> None:
    """After Ctrl+C a further signal must not end the server before cleanup finishes."""
    proc, port = server
    script = tmp_path / "sleeper.py"
    script.write_text(DEBUGGEE, encoding="utf-8")
    launched_file = tmp_path / "launched.pid"
    # As in test_second_sigterm_does_not_cut_cleanup_short: terminating this session takes the full wait.
    runner = ["/bin/sh", "-c", f'trap "" TERM; echo $$ > "{launched_file}"; "$@"; exec sleep 300', "runner"]

    asyncio.run(_create_session(port, script, tmp_path / "debuggee.pid", runner))
    launched = _read_pid(launched_file, "the launched process")

    try:
        proc.send_signal(signal.SIGINT)
        time.sleep(2)
        assert proc.poll() is None, "the cleanup was expected to still be running"
        proc.send_signal(second)
        proc.wait(timeout=30)

        assert wait_until(lambda: not _is_running(launched), timeout=5), f"the launched process (pid {launched.pid}) is still running after the server exited"
        assert proc.returncode == -signal.SIGINT
    finally:
        _kill_leftover(launched)


if sys.platform == "win32":
    # Windows ends the processes of a session at once, so no runner can make
    # the cleanup slow.  This server holds the end of a session until the
    # test lets it go on, and it reports the session ended only when the
    # real work has returned.  Then it stays until the test lets it leave,
    # so that the test can find the program gone while its server still runs.
    _SLOW_END = """\
import time
from pathlib import Path

from py_debug_mcp.server.session_manager import DebugSession


def wait_for(name):
    # Python runs the handler of a console event between two sleeps.
    end = time.monotonic() + 30
    while not Path(name).exists() and time.monotonic() < end:
        time.sleep(0.1)


def slow_terminate(session, terminate=DebugSession.terminate):
    Path("ending").touch()
    wait_for("go-on")
    terminate(session)
    Path("ended").touch()
    wait_for("leave")


DebugSession.terminate = slow_terminate
"""

    @pytest.mark.parametrize(
        ("first", "second"),
        [(signal.SIGBREAK, signal.SIGBREAK), (signal.SIGINT, signal.SIGBREAK), (signal.SIGINT, signal.SIGINT)],
        ids=["SIGBREAK-SIGBREAK", "SIGINT-SIGBREAK", "SIGINT-SIGINT"],
    )
    def test_second_console_event_does_not_cut_cleanup_short(tmp_path: Path, first: signal.Signals, second: signal.Signals) -> None:
        """A further Ctrl+C or Ctrl+Break during the cleanup must not end the server before the cleanup is done."""
        script = tmp_path / "sleeper.py"
        script.write_text(DEBUGGEE, encoding="utf-8")
        pid_file = tmp_path / "debuggee.pid"

        with running_server(tmp_path, setup=_SLOW_END) as (proc, port):
            debuggee = None
            try:
                asyncio.run(_create_session(port, script, pid_file))
                debuggee = _read_pid(pid_file, "the debuggee")
                send_stop(proc, first)
                assert wait_until((tmp_path / "ending").exists, timeout=15), "the cleanup did not start"
                send_stop(proc, second)
                time.sleep(1)
                assert proc.poll() is None, "the second event ended the server during the cleanup"
                assert _is_running(debuggee)

                (tmp_path / "go-on").touch()
                assert wait_until((tmp_path / "ended").exists, timeout=30), "the cleanup did not end the session"
                # The server still runs, so its cleanup ended the program, and not the end of the server.
                assert wait_until(lambda: not _is_running(debuggee), timeout=5), "the session was ended and its program still runs"
                assert proc.poll() is None, "the server exited before the test let it leave"

                (tmp_path / "leave").touch()
                assert proc.wait(timeout=30) == stopped_status(first)
                assert not _event_that_reached(pid_file)
            finally:
                # After a failure above the server may still hold the session.  Let it go on,
                # or the end of `running_server` waits until it has to kill the server.
                (tmp_path / "go-on").touch()
                (tmp_path / "leave").touch()
                if debuggee is not None:
                    _kill_leftover(debuggee)

    @each_stop_signal
    def test_a_program_in_the_console_of_an_event_records_it(tmp_path: Path, signum: signal.Signals) -> None:
        """The other tests conclude from a missing record that no event reached the debuggee."""
        script = tmp_path / "sleeper.py"
        script.write_text(DEBUGGEE, encoding="utf-8")
        pid_file = tmp_path / "program.pid"

        with subprocess.Popen([sys.executable, str(script), str(pid_file)], creationflags=subprocess.CREATE_NO_WINDOW) as program:
            try:
                assert wait_until(pid_file.exists, timeout=15), "the program did not start"
                send_stop(program, signum)

                def recorded() -> bool:
                    # Windows can refuse to open a file that is being written.
                    with suppress(OSError):
                        return _event_that_reached(pid_file) == signum.name
                    return False

                assert wait_until(recorded, timeout=10)
                assert program.poll() is None
            finally:
                program.kill()


class TestWithoutAServerProcess:
    """The parts of the shutdown handling that can be tested in process."""

    @requires_posix_runner
    def test_a_runner_started_during_cleanup_can_trap_sigterm(self) -> None:
        saved = {sig: signal.getsignal(sig) for sig in (signal.SIGTERM, signal.SIGINT)}
        try:
            terminate_sessions_undisturbed(SessionManager())
            runner = subprocess.run(["/bin/sh", "-c", "trap 'exit 42' TERM; kill -TERM $$; exit 1"], check=False, timeout=5)
            assert runner.returncode == 42
        finally:
            for sig, handler in saved.items():
                signal.signal(sig, handler)

    def test_handler_setup_is_skipped_off_the_main_thread(self) -> None:
        errors: list[BaseException] = []
        before = signal.getsignal(signal.SIGTERM)

        def install() -> None:
            try:
                terminate_sessions_on_signal(SessionManager())
            except BaseException as exc:  # noqa: BLE001 — reported to the test thread
                errors.append(exc)

        thread = threading.Thread(target=install)
        thread.start()
        thread.join()

        assert errors == []
        assert signal.getsignal(signal.SIGTERM) is before

    def test_terminate_all_waits_for_a_session_that_is_starting(self, monkeypatch: pytest.MonkeyPatch) -> None:
        constructing = threading.Event()
        finish = threading.Event()
        terminated: list[str] = []

        class SlowSession:
            session_id = "slow"

            def __init__(self, **_kwargs: object) -> None:
                constructing.set()
                finish.wait(timeout=10)

            def abort_startup(self, error: BaseException) -> None:
                assert "shutting down" in str(error)
                terminated.append(self.session_id)

        monkeypatch.setattr(session_manager, "DebugSession", SlowSession)
        manager = SessionManager()
        with ThreadPoolExecutor() as pool:
            creator = pool.submit(manager.create_session, script="program.py", breakpoint_lines=[], runner=[])
            assert constructing.wait(timeout=5)
            stopper = pool.submit(manager.terminate_all)
            assert manager._shutting_down.wait(timeout=5)  # noqa: SLF001
            assert not stopper.done()
            finish.set()
            stopper.result(timeout=5)
            with pytest.raises(RuntimeError, match="shutting down"):
                creator.result(timeout=5)
        assert manager.get_session("slow") is None
        assert terminated == ["slow"]

    def test_terminate_all_does_not_wait_after_a_failed_start(self, monkeypatch: pytest.MonkeyPatch) -> None:
        class FailingSession:
            def __init__(self, **_kwargs: object) -> None:
                msg = "launch failed"
                raise RuntimeError(msg)

        monkeypatch.setattr(session_manager, "DebugSession", FailingSession)
        manager = SessionManager()
        with pytest.raises(RuntimeError, match="launch failed"):
            manager.create_session(script="program.py", breakpoint_lines=[], runner=[])

        stopper = threading.Thread(target=manager.terminate_all)
        stopper.start()
        stopper.join(timeout=5)
        assert not stopper.is_alive()

    def test_terminate_all_waits_for_a_session_that_is_being_terminated(self) -> None:
        terminating = threading.Event()
        finish = threading.Event()

        class SlowToEnd:
            def terminate(self) -> None:
                terminating.set()
                finish.wait(timeout=10)

        manager = SessionManager()
        manager._sessions["slow"] = SlowToEnd()  # noqa: SLF001  # pyright: ignore[reportArgumentType]
        client = threading.Thread(target=lambda: manager.terminate_session("slow"))
        client.start()
        assert terminating.wait(timeout=5)

        stopper = threading.Thread(target=manager.terminate_all)
        stopper.start()
        stopper.join(timeout=0.5)
        assert stopper.is_alive(), "terminate_all returned while a session was still being terminated"

        finish.set()
        stopper.join(timeout=5)
        client.join(timeout=5)
        assert not stopper.is_alive()

    def test_terminate_all_ends_a_running_environment_check(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """A real server ends the check as well when its connection closes.  Here only the cleanup can.

        The check is held at its end, where the manager still counts it.
        The cleanup must still wait then, and the probe must be gone.
        """
        (tmp_path / "sitecustomize.py").write_text(
            "import os, pathlib, time\npathlib.Path('probe.pid').write_text(str(os.getpid()))\ntime.sleep(30)\n",
        )
        # A cleanup that does not wake the check gives up after this time, and the test then fails soon.
        monkeypatch.setattr(session_manager, "SHUTDOWN_WAIT", 5)
        ended, release = threading.Event(), threading.Event()
        real_check = session_manager.check_environment

        def held(**options: Any) -> dict[str, str | bool]:
            try:
                return real_check(**options)
            finally:
                ended.set()
                release.wait(timeout=10)

        monkeypatch.setattr(session_manager, "check_environment", held)
        manager = SessionManager()
        with ThreadPoolExecutor() as pool:
            check = pool.submit(manager.check_environment, cwd=str(tmp_path), python_executable=sys.executable, env={"PYTHONPATH": str(tmp_path)})
            probe = None
            try:
                probe = _read_pid(tmp_path / "probe.pid", "the environment probe")
                cleanup = pool.submit(manager.terminate_all)
                assert ended.wait(timeout=5), "the cleanup did not end the check"
                assert not cleanup.done(), "the cleanup returned while the check was still in progress"
                assert not _is_running(probe), "the check ended and its probe still runs"
                release.set()
                cleanup.result(timeout=5)
                with pytest.raises(RuntimeError, match="the check was cancelled"):
                    check.result(timeout=5)
            finally:
                release.set()
                if probe is None:
                    # Without a PID to stop the probe by, end the check here.  The pool would wait for the probe's sleep.
                    manager.terminate_all()
                else:
                    _kill_leftover(probe)

    def test_terminate_all_reports_work_that_does_not_end(self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
        """`_assert_no_cleanup_failure` knows this warning by its words."""
        terminating = threading.Event()
        finish = threading.Event()

        class SlowToEnd:
            def terminate(self) -> None:
                terminating.set()
                finish.wait(timeout=10)

        monkeypatch.setattr(session_manager, "SHUTDOWN_WAIT", 0.2)
        manager = SessionManager()
        manager._sessions["slow"] = SlowToEnd()  # noqa: SLF001  # pyright: ignore[reportArgumentType]
        client = threading.Thread(target=lambda: manager.terminate_session("slow"))
        client.start()
        try:
            assert terminating.wait(timeout=5)
            with caplog.at_level(logging.WARNING):
                manager.terminate_all()
            assert UNFINISHED_WORK in caplog.text
        finally:
            finish.set()
            client.join(timeout=5)

    def test_a_process_cleanup_that_fails_is_logged(self, caplog: pytest.LogCaptureFixture) -> None:
        """`_assert_no_cleanup_failure` knows this warning by its words."""

        def fail() -> None:
            msg = "injected cleanup failure"
            raise OSError(msg)

        with caplog.at_level(logging.WARNING):
            cleanup_after_error(RuntimeError("the first failure"), fail)
        assert FAILED_PROCESS_CLEANUP in caplog.text

    def test_no_session_is_created_after_shutdown_has_begun(self, monkeypatch: pytest.MonkeyPatch) -> None:
        created: list[object] = []

        class Recorded:
            session_id = "late"

            def __init__(self, **_kwargs: object) -> None:
                created.append(self)

        monkeypatch.setattr(session_manager, "DebugSession", Recorded)
        manager = SessionManager()
        manager.terminate_all()

        with pytest.raises(RuntimeError, match="shutting down"):
            manager.create_session(script="program.py", breakpoint_lines=[], runner=[])
        assert created == []


@pytest.mark.asyncio
@each_stop_signal
async def test_shutdown_finishes_the_sse_response_once(server: tuple[subprocess.Popen[bytes], int], tmp_path: Path, signum: signal.Signals) -> None:
    proc, port = server
    # Entering sse_client waits for the endpoint event on the open GET.
    # MCP initialization would also start a POST that can race shutdown.
    async with sse_client(f"http://127.0.0.1:{port}/sse"):
        send_stop(proc, signum)
        assert await asyncio.to_thread(proc.wait, timeout=10) == stopped_status(signum)
    log = (tmp_path / "server.log").read_text(encoding="utf-8")
    assert "Unexpected ASGI message" not in log, log
    assert "Exception in ASGI application" not in log, log
