"""Run the real server as a subprocess.

Most server tests call the tool handlers in process.  The tests that
need the transport, or the signal handling of the web server, start the
server the way a user does and talk to it through an MCP client.
"""

import signal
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


# How long a server may take to end after it is asked to stop.  It ends
# its debug sessions first; on POSIX a session's program gets ten seconds
# to end and is killed after that.
SHUTDOWN_TIMEOUT = 30.0

# What the server logs when its cleanup failed or was left unfinished.  The
# shutdown tests read a log without these words as a clean end.  So that a
# rewording cannot pass unseen, a test provokes each warning and requires
# its words: test_windows_process.py for the first, and
# test_server_shutdown.py for the other two.
FAILED_STOP = "Failed to stop a session"
UNFINISHED_WORK = "still in progress after"
FAILED_PROCESS_CLEANUP = "Process cleanup also failed"

_SERVER = "from py_debug_mcp.entry import main_server; main_server()"

# The logs of the servers that the running test has started.  A hook in
# conftest.py shows them in the report of a test that fails, and empties
# the list when the test is over.
server_logs: list[Path] = []

if sys.platform == "win32":
    # Windows delivers no SIGTERM from another process.  A server there is
    # asked to stop with a console event: Ctrl+C or Ctrl+Break.
    STOP_SIGNALS = [signal.SIGINT, signal.SIGBREAK]
    # The stop that a script sends, as a service manager sends SIGTERM.
    SERVICE_STOP = signal.SIGBREAK
    _EVENTS = {signal.SIGINT: signal.CTRL_C_EVENT, signal.SIGBREAK: signal.CTRL_BREAK_EVENT}
    # A console of its own, without a window.  An event for the server is
    # generated there, so none enters the console of the test run.
    _OWN_CONSOLE = subprocess.CREATE_NO_WINDOW
    # A process can inherit the setting to ignore Ctrl+C.  A server that a
    # user starts in a terminal takes Ctrl+C, so this one must too.
    _SERVER = "import ctypes; ctypes.windll.kernel32.SetConsoleCtrlHandler(None, False); " + _SERVER
    # Join the console of the process in argv[1] and generate the event in
    # argv[2] for every process there.  That includes this one, which
    # therefore handles the event.  Joining a console resets the handlers,
    # so the handler is set afterwards.
    _SEND_EVENT = """\
import ctypes
import sys
import threading
from ctypes import wintypes

kernel = ctypes.WinDLL("kernel32", use_last_error=True)
delivered = threading.Event()


@ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.DWORD)
def survive(_event):
    delivered.set()
    return True


def check(succeeded):
    if not succeeded:
        raise ctypes.WinError(ctypes.get_last_error())


kernel.FreeConsole()
check(kernel.AttachConsole(int(sys.argv[1])))
check(kernel.SetConsoleCtrlHandler(None, False))
check(kernel.SetConsoleCtrlHandler(survive, True))
check(kernel.GenerateConsoleCtrlEvent(int(sys.argv[2]), 0))
sys.exit(0 if delivered.wait(10) else "the console did not deliver the event")
"""
else:
    STOP_SIGNALS = [signal.SIGTERM, signal.SIGINT]
    SERVICE_STOP = signal.SIGTERM
    _OWN_CONSOLE = 0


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


def _signal(process: subprocess.Popen[bytes], signum: signal.Signals) -> str:
    """Deliver *signum* to *process*; return what went wrong, if anything."""
    if sys.platform == "win32":
        command = [sys.executable, "-c", _SEND_EVENT, str(process.pid), str(_EVENTS[signum])]
        sent = subprocess.run(command, creationflags=_OWN_CONSOLE, capture_output=True, text=True, timeout=30, check=False)
        if sent.returncode:
            return sent.stderr.strip() or f"the helper that sends the event exited with status {sent.returncode} and no message"
        return ""
    process.send_signal(signum)
    return ""


def send_stop(process: subprocess.Popen[bytes], signum: signal.Signals) -> None:
    """Ask a process from `running_server` to stop, as its platform delivers *signum*.

    On POSIX this sends the signal to the process.  On Windows it generates
    Ctrl+C for SIGINT or Ctrl+Break for SIGBREAK in the console of the
    process.  Every program in that console gets the event.  A program
    under debug is not in it: the server starts it in a console of its own.
    """
    problem = _signal(process, signum)
    assert not problem, f"could not send {signum.name} to pid {process.pid}:\n{problem}"


def stopped_status(signum: signal.Signals) -> int:
    """Return the exit status of a server that ended its sessions after *signum*.

    On POSIX the server ends by the signal itself.  On Windows it exits
    with 0.  A Windows server that left an event to the default handling
    ends with another status, and without ending its sessions.
    """
    return 0 if sys.platform == "win32" else -signum


@contextmanager
def running_server(directory: Path, setup: str = "") -> Iterator[tuple[subprocess.Popen[bytes], int]]:
    """Start the server in *directory*; yield its process and its port.

    The server's output goes to `server.log` in that directory.  The
    report of a test that fails shows that log.  The server process runs
    the Python source in *setup* before it starts.

    A server that is still running at the end is asked to stop, as by a
    service manager, so that it ends its debug sessions and their
    programs before it goes: with SIGTERM, or with Ctrl+Break on Windows.
    A test that fails leaves its session open, and a server that is
    killed leaves the program of that session to the debugger or, on
    Windows, to the end of the session's Job Object.  The server is
    killed only if it cannot be asked or does not end within
    `SHUTDOWN_TIMEOUT` seconds.
    """
    port = free_port()
    log = directory / "server.log"
    with log.open("wb") as output:
        proc = subprocess.Popen(
            [sys.executable, "-c", f"{setup}\n{_SERVER}", "--port", str(port)],
            cwd=directory,
            stdout=output,
            stderr=subprocess.STDOUT,
            creationflags=_OWN_CONSOLE,
        )
    try:
        _wait_until_listening(port, proc, log)
        # A server that does not start has its output in that failure already.
        server_logs.append(log)
        yield proc, port
    finally:
        if proc.poll() is None:
            try:
                if _signal(proc, SERVICE_STOP):
                    proc.kill()
                proc.wait(timeout=SHUTDOWN_TIMEOUT)
            except subprocess.TimeoutExpired:
                proc.kill()
        proc.wait(timeout=10)
