"""Run the real server as a subprocess.

Most server tests call the tool handlers in process.  The tests that
need the transport, or the signal handling of the web server, start the
server the way a user does and talk to it through an MCP client.
"""

import socket
import subprocess
import sys
import time
from contextlib import contextmanager
from typing import TYPE_CHECKING

import pytest


if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from pathlib import Path


# How long a server may take to end after SIGTERM.  It ends its debug
# sessions first; a session's program gets ten seconds to end and is
# killed after that.
SHUTDOWN_TIMEOUT = 30.0


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def wait_until(condition: Callable[[], bool], timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.1)
    return condition()


def _wait_until_listening(port: int, server: subprocess.Popen[bytes], log: Path) -> None:
    def listening() -> bool:
        with socket.socket() as sock:
            return sock.connect_ex(("127.0.0.1", port)) == 0

    if not wait_until(lambda: listening() or server.poll() is not None, timeout=30) or server.poll() is not None:
        output = log.read_text(encoding="utf-8", errors="replace")
        pytest.fail(f"the server did not start listening on port {port} (exit status {server.poll()}):\n{output}")


@contextmanager
def running_server(directory: Path, *, start_new_session: bool = False) -> Iterator[tuple[subprocess.Popen[bytes], int]]:
    """Start the server in *directory*; yield its process and its port.

    The server's output goes to `server.log` in that directory.

    A server that is still running at the end gets SIGTERM, as from a
    service manager, so that it ends its debug sessions and their
    programs before it goes.  A test that fails leaves its session open,
    and a server that is killed leaves the program of that session to
    the debugger.  The server is killed only if it does not end within
    `SHUTDOWN_TIMEOUT` seconds.  Windows has no such signal; there the
    server is ended at once.
    """
    port = free_port()
    log = directory / "server.log"
    bootstrap = "from py_debug_mcp.entry import main_server; main_server()"
    if start_new_session and sys.platform != "win32":
        # Simulate a foreground job even when pytest was started by nohup.
        bootstrap = "import signal; signal.signal(signal.SIGHUP, signal.SIG_DFL); " + bootstrap
    with log.open("wb") as output:
        proc = subprocess.Popen(
            [sys.executable, "-c", bootstrap, "--port", str(port)],
            cwd=directory,
            stdout=output,
            stderr=subprocess.STDOUT,
            start_new_session=start_new_session,
        )
    try:
        _wait_until_listening(port, proc, log)
        yield proc, port
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=SHUTDOWN_TIMEOUT)
            except subprocess.TimeoutExpired:
                proc.kill()
        proc.wait(timeout=10)
