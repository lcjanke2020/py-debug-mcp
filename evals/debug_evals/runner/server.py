"""The server of one sample: start it, and stop it with everything that it started."""

import contextlib
import http.client
import os
import signal
import socket
import subprocess
import threading
import time
from typing import TYPE_CHECKING

from debug_evals.runner.processes import MARKER_VARIABLE, Leftover, kill_leftovers, wait_until_gone


if TYPE_CHECKING:
    from pathlib import Path

START_TIMEOUT = 30.0
PROBE_TIMEOUT = 2.0
# On SIGTERM the server ends the programs under debug before it exits.
TERMINATE_WAIT = 15.0
KILL_WAIT = 5.0
# After the kill, processes that detached from the server's process group
# (the adapter of debugpy) end by themselves, a moment later.
EXIT_GRACE = 5.0

LOG_TAIL = 2000

SERVER_CODE = "from py_debug_mcp.entry import main_server; main_server()"

# The server runs code that a model chose.  It gets the runner's
# environment without what looks like a credential.  This is a precaution
# and not a sandbox: see the README.
CREDENTIAL_PREFIXES = ("OPENAI_", "ANTHROPIC_", "AWS_", "AZURE_", "GOOGLE_", "GEMINI_", "HF_", "GH_", "GITHUB_")
CREDENTIAL_WORDS = ("TOKEN", "SECRET", "PASSWORD", "CREDENTIAL", "API_KEY")
CREDENTIAL_NAMES = ("SSH_AUTH_SOCK",)
# Variables that point Python tools at the runner's own environment, and
# variables that force colour codes into output that is not a terminal:
# the agent reads the output of the program under debug.
RUNNER_ONLY = ("VIRTUAL_ENV", "UV_PROJECT_ENVIRONMENT", "FORCE_COLOR", "CLICOLOR_FORCE", "PY_COLORS")
# Settings of the interpreter, of pytest and of the debugger: `PYTHONPATH`,
# `PYTHONWARNINGS`, `PYTEST_ADDOPTS` and the like.  In the shell that
# starts a run they are meant for the work of that shell.  The server
# would hand them on to the program under debug, and a run must not depend
# on them: with `PYTHONOPTIMIZE=2` the server offers its tools without
# their descriptions, and with `PYTHONVERBOSE` the program does not start.
SETTINGS_PREFIXES = ("PYTHON", "PYTEST_", "PYDEVD_", "DEBUGPY_")

# A port is free from the moment the runner releases it until the server
# binds it.  One sample at a time goes through that window, so that two
# samples of one run cannot be given the same port.
_port_window = threading.Lock()


# How the message of a `ServerEndedError` starts.  The report finds the
# tries in which a server ended by this text.
SERVER_ENDED = "the server ended during the run"


class ServerEndedError(Exception):
    """The server ended while the agent was at work.  Such a run says nothing about the model."""


class ServerStartError(Exception):
    """The server of a sample did not come up."""


def is_credential(name: str) -> bool:
    upper = name.upper()
    return upper.startswith(CREDENTIAL_PREFIXES) or upper in CREDENTIAL_NAMES or any(word in upper for word in CREDENTIAL_WORDS)


def is_for_the_runner_only(name: str) -> bool:
    return name in RUNNER_ONLY or name.startswith(SETTINGS_PREFIXES)


def server_environment(python: str, marker: str) -> dict[str, str]:
    """Return the environment for the server: no credentials, no Python settings of the shell, the marker, and its own Python first on the path.

    Scenarios use runner=[] and need the dependencies installed alongside
    the chosen server Python. Keep its directory first without putting the
    checkout path in the prompt.
    """
    environment = {name: value for name, value in os.environ.items() if not is_credential(name) and not is_for_the_runner_only(name)}
    environment[MARKER_VARIABLE] = marker
    environment["PY_DEBUG_MCP_KEEP_SERVER_PATH"] = "1"
    # An interpreter that is given without a directory is on the path
    # already.  An empty entry would stand for the working directory.
    directory = os.path.dirname(python)
    environment["PATH"] = os.pathsep.join([*([directory] if directory else []), environment.get("PATH", os.defpath)])
    return environment


class ServerProcess:
    """One `py-debug-mcp` process, in a process group of its own.

    `stop` may always be called, also when `start` failed or was never
    called.  It returns the processes that survived the cleanup.
    """

    def __init__(self, python: str, directory: Path, log: Path, marker: str) -> None:
        self.python = python
        self.directory = directory
        self.log = log
        self.marker = marker
        self.port = 0
        self._process: subprocess.Popen[bytes] | None = None

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}/sse"

    def start(self, timeout: float = START_TIMEOUT) -> None:
        """Start the server and wait until its endpoint answers."""
        with _port_window:
            self.port = _free_port()
            with self.log.open("wb") as output:
                try:
                    self._process = subprocess.Popen(
                        [self.python, "-c", SERVER_CODE, "--port", str(self.port)],
                        cwd=self.directory,
                        env=server_environment(self.python, self.marker),
                        stdin=subprocess.DEVNULL,
                        stdout=output,
                        stderr=subprocess.STDOUT,
                        start_new_session=True,
                    )
                except OSError as error:
                    raise ServerStartError(f"the server could not be started with {self.python}: {error}") from error
            self._wait_until_answering(self._process, timeout)

    def _wait_until_answering(self, process: subprocess.Popen[bytes], timeout: float) -> None:
        deadline = time.monotonic() + timeout
        while (status := _exit_status(process.pid)) is None:
            # A listener that is not this server would answer on another
            # path or with another type, and this server would have exited.
            if _endpoint_answers(self.port) and _exit_status(process.pid) is None:
                return
            if time.monotonic() >= deadline:
                raise ServerStartError(f"the server did not answer on port {self.port} within {timeout:.0f} seconds\n{self._log_tail()}")
            time.sleep(0.1)
        raise ServerStartError(f"the server exited with status {status} before it answered\n{self._log_tail()}")

    def ended_by_itself(self) -> str | None:
        """Tell how the server ended, if it ended before `stop` was called; None while it runs.

        Only `stop` ends a server.  One that has ended before that died
        during the run, whatever the agent did to it.
        """
        if self._process is None or (status := _exit_status(self._process.pid)) is None:
            return None
        return f"{SERVER_ENDED}, with status {status}\n{self._log_tail()}"

    def _log_tail(self) -> str:
        try:
            text = self.log.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return "(no server log)"
        return f"--- end of the server log ---\n{text[-LOG_TAIL:]}"

    def stop(self) -> list[Leftover]:
        """Stop the server, kill its process group, and report every process of the sample that is still there."""
        process, self._process = self._process, None
        if process is not None:
            # Until `wait` below, the server is running or is a zombie.  Its
            # process id, which is also the id of its process group, can
            # therefore not have been given to anything else.  `Popen.poll`
            # and `Popen.terminate` would reap it, so they are not used.
            if _exit_status(process.pid) is None:
                os.kill(process.pid, signal.SIGTERM)
                _wait_for_exit(process.pid, TERMINATE_WAIT)
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(process.pid, signal.SIGKILL)
            with contextlib.suppress(subprocess.TimeoutExpired):
                process.wait(timeout=KILL_WAIT)
        return kill_leftovers(wait_until_gone(self.marker, EXIT_GRACE))


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def _endpoint_answers(port: int) -> bool:
    """Tell whether the SSE endpoint answers.  The stream has no end, so only the head of the answer is read."""
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=PROBE_TIMEOUT)
    try:
        connection.request("GET", "/sse", headers={"Accept": "text/event-stream"})
        response = connection.getresponse()
        return response.status == http.client.OK and response.headers.get_content_type() == "text/event-stream"
    except OSError, http.client.HTTPException:
        return False
    finally:
        connection.close()


def _exit_status(pid: int) -> int | None:
    """Return the exit status of a child that has exited, without reaping it; None while it runs."""
    try:
        result = os.waitid(os.P_PID, pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
    except ChildProcessError:
        return -1
    return None if result is None else result.si_status


def _wait_for_exit(pid: int, timeout: float) -> None:
    deadline = time.monotonic() + timeout
    while _exit_status(pid) is None and time.monotonic() < deadline:
        time.sleep(0.05)
