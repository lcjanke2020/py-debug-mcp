"""Tests that stopping the server ends the programs under debug.

These start the real server as a subprocess, open a debug session through
an MCP client, send the server a signal and check that the debuggee is
gone.  The other server tests call the tool handlers in process and never
see the signal handling of the web server.
"""

import asyncio
import json
import os
import signal
import subprocess
import sys
import threading
import time
from contextlib import suppress
from typing import TYPE_CHECKING

import pytest
from mcp import ClientSession
from mcp.client.sse import sse_client

from py_debug_mcp.server import session_manager
from py_debug_mcp.server.mcp_app import terminate_sessions_on_signal
from py_debug_mcp.server.session_manager import SessionManager
from tests.server_process import running_server, wait_until


if TYPE_CHECKING:
    from pathlib import Path

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")

DEBUGGEE = """\
import os
import pathlib
import sys
import time

pathlib.Path(sys.argv[1]).write_text(str(os.getpid()), encoding="utf-8")
time.sleep(120)
"""


def _is_running(pid: int) -> bool:
    """Tell whether *pid* is a live process; a zombie counts as gone."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    with suppress(OSError):
        os.waitpid(pid, os.WNOHANG)
    result = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True, check=False)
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


def _read_pid(pid_file: Path, what: str, timeout: float = 15) -> int:
    def written() -> bool:
        return pid_file.exists() and pid_file.read_text(encoding="utf-8").strip() != ""

    assert wait_until(written, timeout=timeout), f"{what} did not start"
    return int(pid_file.read_text(encoding="utf-8"))


def _kill_leftover(pid: int) -> None:
    if _is_running(pid):
        os.kill(pid, signal.SIGKILL)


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
        assert proc.returncode == -signal.SIGTERM
        assert not _is_running(debuggee), f"the debuggee (pid {debuggee}) is still running after its server has ended"
    finally:
        _kill_leftover(debuggee)


@pytest.mark.asyncio
@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGINT], ids=["SIGTERM", "SIGINT"])
async def test_signal_stops_environment_probe(server: tuple[subprocess.Popen[bytes], int], tmp_path: Path, signum: signal.Signals) -> None:
    """A long check must not keep running when its server is restarted."""
    proc, port = server
    pid_file = tmp_path / "probe.pid"
    (tmp_path / "sitecustomize.py").write_text(
        "import os, pathlib, time\npathlib.Path('probe.pid').write_text(str(os.getpid()))\ntime.sleep(30)\n",
    )
    options = {"cwd": str(tmp_path), "env": {"PYTHONPATH": str(tmp_path), "UV_OFFLINE": "1"}, "connect_timeout": 60}
    async with sse_client(f"http://127.0.0.1:{port}/sse") as streams, ClientSession(*streams) as client:
        await client.initialize()
        call = asyncio.create_task(client.call_tool("check_environment", options))
        pid = await asyncio.to_thread(_read_pid, pid_file, "the environment probe")
        try:
            proc.send_signal(signum)
            async with asyncio.timeout(10):
                await asyncio.gather(call, return_exceptions=True)
            proc.wait(timeout=5)
            assert proc.returncode == -signum
            assert not _is_running(pid), "the environment probe outlived its server"
        finally:
            _kill_leftover(pid)


def test_no_environment_checks_during_shutdown() -> None:
    manager = SessionManager()
    manager.terminate_all()
    with pytest.raises(RuntimeError, match="check_environment: the server is shutting down"):
        manager.check_environment()


@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGINT], ids=["SIGTERM", "SIGINT"])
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
        proc.send_signal(signum)
        proc.wait(timeout=30)

        assert wait_until(lambda: not _is_running(debuggee), timeout=15), f"the debuggee (pid {debuggee}) is still running after the server got {signum.name}"
        if signum == signal.SIGTERM:
            # The exit status must still show the signal: service managers
            # treat death by SIGTERM as a clean stop.
            assert proc.returncode == -signal.SIGTERM
    finally:
        _kill_leftover(debuggee)


def test_sigterm_while_a_session_is_starting(
    server: tuple[subprocess.Popen[bytes], int],
    tmp_path: Path,
) -> None:
    """A program that is launched but not yet a registered session must not be left behind."""
    proc, port = server
    script = tmp_path / "sleeper.py"
    script.write_text(DEBUGGEE, encoding="utf-8")
    launched_file = tmp_path / "launched.pid"
    # The runner records its pid and waits before it becomes the program, so
    # `create_session` is still in flight when the signal arrives.
    runner = ["/bin/sh", "-c", f'echo $$ > "{launched_file}"; sleep 3; exec "$@"', "runner"]

    def create() -> None:
        # The server goes away during the call; how the client sees that is not under test.
        with suppress(BaseException):
            asyncio.run(_create_session(port, script, tmp_path / "debuggee.pid", runner))

    client = threading.Thread(target=create, daemon=True)
    client.start()
    launched = _read_pid(launched_file, "the launched process")

    try:
        proc.send_signal(signal.SIGTERM)
        proc.wait(timeout=30)

        assert wait_until(lambda: not _is_running(launched), timeout=15), f"the launched process (pid {launched}) is still running after the server got SIGTERM"
        assert proc.returncode == -signal.SIGTERM
    finally:
        _kill_leftover(launched)
        client.join(timeout=10)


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

        assert wait_until(lambda: not _is_running(launched), timeout=5), f"the launched process (pid {launched}) is still running after the server exited"
        assert proc.returncode == -signal.SIGTERM
    finally:
        _kill_leftover(launched)


@pytest.mark.parametrize("second", [signal.SIGTERM, signal.SIGINT], ids=["SIGTERM", "SIGINT"])
def test_signal_after_ctrl_c_does_not_cut_cleanup_short(
    server: tuple[subprocess.Popen[bytes], int],
    tmp_path: Path,
    second: signal.Signals,
) -> None:
    """After Ctrl+C a further signal must not end the server before cleanup is done."""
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

        assert wait_until(lambda: not _is_running(launched), timeout=5), f"the launched process (pid {launched}) is still running after the server exited"
        assert proc.returncode == -signal.SIGINT
    finally:
        _kill_leftover(launched)


class TestWithoutAServerProcess:
    """The parts of the shutdown handling that can be tested in process."""

    @pytest.mark.skipif(os.name != "posix", reason="POSIX signals")
    def test_handler_preserves_an_ignored_hangup(self, monkeypatch: pytest.MonkeyPatch) -> None:
        installed: dict[int, object] = {}
        monkeypatch.setattr(signal, "getsignal", lambda _sig: signal.SIG_IGN)
        monkeypatch.setattr(signal, "signal", installed.__setitem__)
        terminate_sessions_on_signal(SessionManager())
        assert signal.SIGHUP not in installed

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

            def terminate(self, *, starting: bool) -> None:
                assert starting
                terminated.append(self.session_id)

        monkeypatch.setattr(session_manager, "DebugSession", SlowSession)
        manager = SessionManager()
        results: list[str] = []

        def create() -> None:
            try:
                results.append(manager.create_session(script="program.py", breakpoint_lines=[], runner=[]).session_id)
            except RuntimeError as exc:
                results.append(str(exc))

        creator = threading.Thread(target=create)
        creator.start()
        assert constructing.wait(timeout=5)

        stopper = threading.Thread(target=manager.terminate_all)
        stopper.start()
        stopper.join(timeout=0.5)
        assert stopper.is_alive(), "terminate_all returned while a session was still starting"

        finish.set()
        stopper.join(timeout=5)
        creator.join(timeout=5)
        assert not stopper.is_alive()
        assert terminated == ["slow"]
        assert results == ["create_session: the server is shutting down"]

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


@pytest.mark.skipif(os.name != "posix", reason="POSIX signals")
@pytest.mark.asyncio
@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGINT], ids=["SIGTERM", "SIGINT"])
async def test_shutdown_finishes_the_sse_response_once(server: tuple[subprocess.Popen[bytes], int], tmp_path: Path, signum: signal.Signals) -> None:
    proc, port = server
    async with sse_client(f"http://127.0.0.1:{port}/sse") as streams, ClientSession(*streams) as client:
        await client.initialize()
        proc.send_signal(signum)
        assert await asyncio.to_thread(proc.wait, timeout=10) == -signum
    log = (tmp_path / "server.log").read_text(encoding="utf-8")
    assert "Unexpected ASGI message" not in log, log
    assert "Exception in ASGI application" not in log, log


@pytest.mark.skipif(os.name != "posix", reason="POSIX signals")
@pytest.mark.asyncio
@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGINT], ids=["SIGTERM", "SIGINT"])
async def test_signal_cancels_a_slow_runner_and_its_child(server: tuple[subprocess.Popen[bytes], int], tmp_path: Path, signum: signal.Signals) -> None:
    """Neither process should need to finish startup for the server to exit."""
    proc, port = server
    script = tmp_path / "sleeper.py"
    script.write_text(DEBUGGEE, encoding="utf-8")
    options = {
        "script": str(script),
        "cwd": str(tmp_path),
        "runner": ["/bin/sh", "-c", 'echo $$ > launched.pid; sleep 60 & echo $! > child.pid; wait; exec "$@"', "runner"],
        "python_executable": sys.executable,
        "breakpoint_lines": [],
        "connect_timeout": 120,
    }
    async with sse_client(f"http://127.0.0.1:{port}/sse") as streams, ClientSession(*streams) as client:
        await client.initialize()
        call = asyncio.create_task(client.call_tool("create_session", options))
        runner = await asyncio.to_thread(_read_pid, tmp_path / "launched.pid", "the runner")
        try:
            child = await asyncio.to_thread(_read_pid, tmp_path / "child.pid", "the runner's child")
            try:
                proc.send_signal(signum)
                assert await asyncio.to_thread(proc.wait, timeout=15) == -signum
                assert not _is_running(runner), "the runner outlived its server"
                assert wait_until(lambda: not _is_running(child), timeout=5), "the runner's child outlived its server"
            finally:
                _kill_leftover(child)
        finally:
            _kill_leftover(runner)
            call.cancel()
            await asyncio.gather(call, return_exceptions=True)


@pytest.mark.skipif(os.name != "posix", reason="POSIX signals")
@pytest.mark.parametrize("signame", ["SIGINT", "SIGHUP"])
def test_foreground_signal_ends_connected_session_and_child(tmp_path: Path, signame: str) -> None:
    signum = getattr(signal, signame)
    script = tmp_path / "sleeper.py"
    script.write_text(
        "import os, pathlib, subprocess, time\n"
        "pathlib.Path('debuggee.pid').write_text(str(os.getpid()))\n"
        "child = subprocess.Popen(['sleep', '60'])\n"
        "pathlib.Path('child.pid').write_text(str(child.pid))\n"
        "time.sleep(60)\n",
        encoding="utf-8",
    )
    pid_file = tmp_path / "debuggee.pid"
    with running_server(tmp_path, start_new_session=True) as (proc, port):
        asyncio.run(_create_session(port, script, pid_file))
        debuggee = _read_pid(pid_file, "the debuggee")
        try:
            child = _read_pid(tmp_path / "child.pid", "the child")
            try:
                os.killpg(proc.pid, signum)
                assert proc.wait(timeout=30) == -signum
                assert wait_until(lambda: not _is_running(debuggee), timeout=3), "the debuggee outlived its server"
                assert wait_until(lambda: not _is_running(child), timeout=3), "the child outlived its server"
            finally:
                _kill_leftover(child)
        finally:
            _kill_leftover(debuggee)


@pytest.mark.skipif(os.name != "posix", reason="POSIX signals")
def test_exited_runner_leaves_no_child_holding_the_pipes(tmp_path: Path) -> None:
    manager = SessionManager()
    runner = ["/bin/sh", "-c", "sleep 60 & echo $! > child.pid; echo failure >&2; exit 7", "runner"]
    try:
        with pytest.raises(RuntimeError, match=r"(?s)exited with code 7.*failure"):
            manager.create_session(script="app.py", cwd=str(tmp_path), breakpoint_lines=[], runner=runner)
        child = _read_pid(tmp_path / "child.pid", "the runner's child")
        assert wait_until(lambda: not _is_running(child), timeout=3), "the child outlived its failed runner"
    finally:
        manager.terminate_all()
        if (tmp_path / "child.pid").exists():
            _kill_leftover(_read_pid(tmp_path / "child.pid", "the runner's child"))


@pytest.mark.skipif(os.name != "posix", reason="POSIX process groups")
@pytest.mark.parametrize("observe", ["wait", "status"])
def test_normal_exit_cleans_up_children_before_reaping(tmp_path: Path, observe: str) -> None:
    (tmp_path / "app.py").write_text(
        "import pathlib, subprocess\n"
        "child = subprocess.Popen(['sleep', '60'])\n"
        "pathlib.Path('child.pid').write_text(str(child.pid))\n",
        encoding="utf-8",
    )
    manager = SessionManager()
    session = manager.create_session(script="app.py", cwd=str(tmp_path), breakpoint_lines=[], runner=[], python_executable=sys.executable)
    child = _read_pid(tmp_path / "child.pid", "the child")
    try:
        if observe == "wait":
            assert session.wait_for_stopped(timeout=15) == {"status": "exited", "return_code": 0}
        else:
            assert wait_until(lambda: session.get_status().get("return_code") == 0, timeout=15)
        manager.terminate_session(session.session_id)
        assert wait_until(lambda: not _is_running(child), timeout=2), "the child outlived its session"
    finally:
        manager.terminate_all()
        _kill_leftover(child)
