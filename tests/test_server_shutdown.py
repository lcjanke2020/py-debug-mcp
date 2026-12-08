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
import socket
import subprocess
import sys
import time
from contextlib import suppress
from typing import TYPE_CHECKING

import pytest
from mcp import ClientSession
from mcp.client.sse import sse_client


if TYPE_CHECKING:
    from collections.abc import Iterator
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


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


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


def _wait_until(condition, timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.1)
    return condition()


def _wait_until_listening(port: int, server: subprocess.Popen[bytes]) -> None:
    def listening() -> bool:
        with socket.socket() as sock:
            return sock.connect_ex(("127.0.0.1", port)) == 0

    if not _wait_until(lambda: listening() or server.poll() is not None, timeout=30) or server.poll() is not None:
        pytest.fail(f"the server did not start listening on port {port}")


async def _create_session(port: int, script: Path, pid_file: Path) -> None:
    async with sse_client(f"http://127.0.0.1:{port}/sse") as (read, write), ClientSession(read, write) as client:
        await client.initialize()
        result = await client.call_tool(
            "create_session",
            {
                "script": str(script),
                "args": [str(pid_file)],
                "breakpoint_lines": [],
                "runner": [],
                "python_executable": sys.executable,
                "cwd": str(script.parent),
            },
        )
        text = getattr(result.content[0], "text", "")
        assert not result.isError, text
        assert json.loads(text)["ok"] is True, text


@pytest.fixture
def server(tmp_path: Path) -> Iterator[tuple[subprocess.Popen[bytes], int]]:
    port = _free_port()
    proc = subprocess.Popen(
        [sys.executable, "-c", "from py_debug_mcp.entry import main_server; main_server()", "--port", str(port)],
        cwd=tmp_path,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        _wait_until_listening(port, proc)
        yield proc, port
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=10)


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
    assert _wait_until(pid_file.exists, timeout=15), "the debuggee did not start"
    assert _wait_until(lambda: pid_file.read_text(encoding="utf-8").strip() != "", timeout=5)
    debuggee = int(pid_file.read_text(encoding="utf-8"))
    assert _is_running(debuggee)

    try:
        proc.send_signal(signum)
        proc.wait(timeout=30)

        assert _wait_until(lambda: not _is_running(debuggee), timeout=15), f"the debuggee (pid {debuggee}) is still running after the server got {signum.name}"
        if signum == signal.SIGTERM:
            # The exit status must still show the signal: service managers
            # treat death by SIGTERM as a clean stop.
            assert proc.returncode == -signal.SIGTERM
    finally:
        if _is_running(debuggee):
            os.kill(debuggee, signal.SIGKILL)
