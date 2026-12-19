"""The server of a sample: its environment, its start, and the proof that nothing is left of it."""

import os
import subprocess
import sys
import time
import uuid
from unittest.mock import Mock

import psutil
import pytest

from debug_evals.runner.processes import MARKER_VARIABLE, kill_leftovers, marked_processes, wait_until_gone
from debug_evals.runner.server import ServerProcess, ServerStartError, is_credential, is_for_the_runner_only, server_environment


SLEEPER = "import time; time.sleep(600)"


def new_marker() -> str:
    return f"test-{uuid.uuid4().hex}"


def wait_for(condition, timeout: float = 10.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.05)
    return False


class TestEnvironment:
    @pytest.mark.parametrize(
        "name",
        [
            "OPENAI_API_KEY",
            "OPENAI_BASE_URL",
            "ANTHROPIC_API_KEY",
            "AWS_PROFILE",
            "GH_TOKEN",
            "GITHUB_TOKEN",
            "MY_SECRET",
            "DB_PASSWORD",
            "npm_token",
            "SSH_AUTH_SOCK",
        ],
    )
    def test_what_looks_like_a_credential_is_one(self, name):
        assert is_credential(name)

    @pytest.mark.parametrize("name", ["PATH", "HOME", "LANG", "TMPDIR", "OPENAIISH", "EDITOR"])
    def test_other_names_are_not(self, name):
        assert not is_credential(name)

    @pytest.mark.parametrize(
        "name",
        [
            "VIRTUAL_ENV",
            "FORCE_COLOR",
            "PYTHONPATH",
            "PYTHONHOME",
            "PYTHONWARNINGS",
            "PYTHONOPTIMIZE",
            "PYTHON_COLORS",
            "PYTEST_ADDOPTS",
            "PYDEVD_DISABLE_FILE_VALIDATION",
            "DEBUGPY_LOG_DIR",
        ],
    )
    def test_python_settings_of_the_shell_are_for_the_runner_only(self, name):
        assert is_for_the_runner_only(name)

    @pytest.mark.parametrize("name", ["PATH", "HOME", "LANG", "TMPDIR", "PY_DEBUG_MCP_PYTHON", "PYENV_ROOT", MARKER_VARIABLE])
    def test_other_names_are_for_the_server_too(self, name):
        assert not is_for_the_runner_only(name)

    def test_the_server_gets_no_credentials_and_its_own_python_first(self, monkeypatch):
        monkeypatch.setenv("OPENAI_API_KEY", "sk-not-a-real-key")
        monkeypatch.setenv("SOME_SERVICE_TOKEN", "not-a-real-token")
        monkeypatch.setenv("VIRTUAL_ENV", "/runner/venv")
        monkeypatch.setenv("FORCE_COLOR", "1")
        monkeypatch.setenv("PYTHONWARNINGS", "error")
        monkeypatch.setenv("PYTEST_ADDOPTS", "-k nothing")
        monkeypatch.setenv("PATH", "/runner/venv/bin:/usr/bin")
        monkeypatch.setenv("KEPT", "yes")
        environment = server_environment("/server/venv/bin/python", "the-marker")
        assert "OPENAI_API_KEY" not in environment
        assert "SOME_SERVICE_TOKEN" not in environment
        assert "VIRTUAL_ENV" not in environment
        assert "FORCE_COLOR" not in environment
        assert "PYTHONWARNINGS" not in environment
        assert "PYTEST_ADDOPTS" not in environment
        assert environment["KEPT"] == "yes"
        assert environment[MARKER_VARIABLE] == "the-marker"
        assert environment["PY_DEBUG_MCP_KEEP_SERVER_PATH"] == "1"
        assert environment["PATH"] == "/server/venv/bin:/runner/venv/bin:/usr/bin"
        # An interpreter without a directory adds none.  An empty entry would stand for the working directory.
        assert server_environment("python3", "the-marker")["PATH"] == "/runner/venv/bin:/usr/bin"
        assert "sk-not-a-real-key" not in environment.values()


def failing_once(answer):
    """Fail the first read as psutil does on macOS when the process exits during it, then raise or return the answer."""
    return Mock(side_effect=[SystemError("<built-in function proc_environ> returned a result with an exception set"), answer])


class TestProcessCheck:
    def test_a_process_with_the_marker_is_found_in_a_session_of_its_own_and_killed(self):
        marker = new_marker()
        sleeper = subprocess.Popen([sys.executable, "-c", SLEEPER], env={**os.environ, MARKER_VARIABLE: marker}, start_new_session=True)
        try:
            assert wait_for(lambda: [process.pid for process in marked_processes(marker)] == [sleeper.pid])
            assert marked_processes(new_marker()) == []
            assert [process.pid for process in marked_processes(marker[:12], prefix=True)] == [sleeper.pid]
            assert marked_processes(marker[:12]) == []

            remaining = wait_until_gone(marker, 0.3)
            assert [process.pid for process in remaining] == [sleeper.pid]

            (leftover,) = kill_leftovers(remaining)
            assert (leftover.pid, leftover.marker, leftover.killed) == (sleeper.pid, marker, True)
            assert "time.sleep(600)" in leftover.command
            assert "killed by the runner" in str(leftover)
        finally:
            sleeper.kill()
            sleeper.wait()
        assert marked_processes(marker) == []

    def test_nothing_left_is_an_empty_list(self):
        assert wait_until_gone(new_marker(), 0) == []
        assert kill_leftovers([]) == []

    def test_a_process_that_exits_during_a_read_is_not_left(self, monkeypatch):
        exiting = Mock(environ=failing_once(psutil.NoSuchProcess(1)))
        monkeypatch.setattr(psutil, "process_iter", lambda: [exiting])
        assert marked_processes("run/", prefix=True) == []
        for process in (
            Mock(environ=failing_once(psutil.NoSuchProcess(1))),
            Mock(environ=Mock(return_value={}), cmdline=failing_once(psutil.NoSuchProcess(1))),
        ):
            assert kill_leftovers([process]) == []

        # For a long process name psutil may read the command line again.
        no_command = Mock(environ=Mock(return_value={}), cmdline=Mock(return_value=[]))
        no_command.name = failing_once(psutil.NoSuchProcess(1))
        assert kill_leftovers([no_command]) == []

    def test_a_second_read_failure_is_not_an_empty_scan(self, monkeypatch):
        process = Mock(environ=failing_once(SystemError("second failure")))
        monkeypatch.setattr(psutil, "process_iter", lambda: [process])
        with pytest.raises(SystemError, match="second failure"):
            marked_processes("run/", prefix=True)

    def test_a_process_that_is_still_there_after_a_failed_read_is_found_and_killed(self, monkeypatch):
        marker = new_marker()
        sleeper = subprocess.Popen([sys.executable, "-c", SLEEPER], env={**os.environ, MARKER_VARIABLE: marker}, start_new_session=True)
        try:
            assert wait_for(lambda: marked_processes(marker))
            process = psutil.Process(sleeper.pid)
            environment, command = process.environ(), process.cmdline()
            monkeypatch.setattr(psutil, "process_iter", lambda: [process])
            monkeypatch.setattr(process, "environ", failing_once(environment))
            assert marked_processes(marker) == [process]
            monkeypatch.setattr(process, "environ", failing_once(environment))
            monkeypatch.setattr(process, "cmdline", failing_once(command))
            (leftover,) = kill_leftovers([process])
            assert (leftover.pid, leftover.marker, leftover.killed) == (sleeper.pid, marker, True)
            assert "time.sleep(600)" in leftover.command
        finally:
            sleeper.kill()
            sleeper.wait()


class TestServerProcess:
    def test_it_answers_after_start_and_is_gone_after_stop(self, server_python, tmp_path):
        marker = new_marker()
        server = ServerProcess(server_python, tmp_path, tmp_path / "server.log", marker)
        try:
            server.start()
            (process,) = marked_processes(marker)
            assert process.cwd() == str(tmp_path)
            assert os.getpgid(process.pid) == process.pid
            assert os.getpgid(process.pid) != os.getpgid(0)
            assert server.url == f"http://127.0.0.1:{server.port}/sse"
            assert f"port {server.port}" in (tmp_path / "server.log").read_text() or str(server.port) in (tmp_path / "server.log").read_text()
        finally:
            leftovers = server.stop()
        assert leftovers == []
        assert not process.is_running()
        assert marked_processes(marker) == []
        assert server.stop() == []

    def test_a_python_without_the_server_fails_to_start_and_leaves_nothing(self, tmp_path):
        """The eval environment has no `py-debug-mcp`, so its own Python cannot run the server."""
        marker = new_marker()
        server = ServerProcess(sys.executable, tmp_path, tmp_path / "server.log", marker)
        with pytest.raises(ServerStartError, match=r"exited with status 1 before it answered[\s\S]*No module named 'py_debug_mcp'"):
            server.start()
        assert server.stop() == []
        assert marked_processes(marker) == []

    def test_a_python_that_does_not_exist_fails_to_start(self, tmp_path):
        server = ServerProcess(str(tmp_path / "no-python"), tmp_path, tmp_path / "server.log", new_marker())
        with pytest.raises(ServerStartError, match="could not be started"):
            server.start()
        assert server.stop() == []

    def test_a_process_that_escaped_the_process_group_is_reported_and_killed(self, tmp_path):
        """A stand-in for the server starts a child in a session of its own, and never answers.

        Killing the process group does not reach that child.  The marker
        in its environment does.
        """
        stand_in = tmp_path / "stand-in"
        stand_in.write_text(
            f"#!{sys.executable}\n"
            "import subprocess, sys, time\n"
            f"subprocess.Popen([sys.executable, '-c', {SLEEPER!r}], start_new_session=True)\n"
            "time.sleep(600)\n",
        )
        stand_in.chmod(0o755)
        marker = new_marker()
        server = ServerProcess(str(stand_in), tmp_path, tmp_path / "server.log", marker)
        with pytest.raises(ServerStartError, match="did not answer on port"):
            server.start(timeout=2.0)
        escaped = [
            process for process in marked_processes(marker) if "time.sleep(600)" in " ".join(process.cmdline()) and str(stand_in) not in process.cmdline()
        ]
        assert len(escaped) == 1

        leftovers = server.stop()

        assert [(leftover.pid, leftover.killed) for leftover in leftovers] == [(escaped[0].pid, True)]
        assert leftovers[0].marker == marker
        assert not escaped[0].is_running()
        assert marked_processes(marker) == []

    def test_a_server_that_ignores_the_request_to_stop_is_killed(self, tmp_path, monkeypatch):
        stand_in = tmp_path / "stubborn"
        stand_in.write_text(
            f"#!{sys.executable}\nimport signal, time\nsignal.signal(signal.SIGTERM, signal.SIG_IGN)\nprint('ready', flush=True)\ntime.sleep(600)\n"
        )
        stand_in.chmod(0o755)
        monkeypatch.setattr("debug_evals.runner.server.TERMINATE_WAIT", 1.0)
        marker = new_marker()
        server = ServerProcess(str(stand_in), tmp_path, tmp_path / "server.log", marker)
        with pytest.raises(ServerStartError, match="did not answer"):
            server.start(timeout=1.5)
        (process,) = marked_processes(marker)
        assert "ready" in (tmp_path / "server.log").read_text()

        assert server.stop() == []
        assert not psutil.pid_exists(process.pid) or not process.is_running()
