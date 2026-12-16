"""Select Python and the debugger separately for each launch."""

import json
import os
import select
import shutil
import signal
import subprocess
import sys
import time
from contextlib import suppress
from importlib.util import find_spec
from pathlib import Path
from threading import Thread
from typing import Self, TYPE_CHECKING

from pydantic import BaseModel, ConfigDict, Field, model_validator

from py_debug_mcp.process_output import OUTPUT_TAIL_BYTES, OutputTail, start_pipe_drain


if TYPE_CHECKING:
    from threading import Event


def _project_python(cwd: str | None) -> str | None:
    """Find an existing venv without following its Python symlink out of the venv."""
    directory = Path(os.path.abspath(cwd or os.curdir))
    for root in (directory, *directory.parents):
        venv = root / ".venv"
        if (venv / "pyvenv.cfg").is_file():
            for path in ("Scripts/python.exe",) if os.name == "nt" else ("bin/python", "bin/python3"):
                python = venv / path
                if python.is_file():
                    return str(python)
            raise RuntimeError(f"Missing interpreter in {venv}. Repair the project environment or set python_executable.")
        # A fresh checkout must not pick up an unrelated outer project's venv.
        if (root / "pyproject.toml").is_file():
            break
    return None


def _path_python(env: dict[str, str], cwd: str | None) -> str:
    """Prefer a python3-only bin directory over an unrelated python farther down PATH."""
    for directory in os.get_exec_path(env):
        if not directory:
            continue
        search = os.path.abspath(os.path.join(cwd or os.curdir, directory))
        for name in ("python", "python3"):
            if executable := shutil.which(name, path=search):
                return executable
    raise RuntimeError("No python or python3 on PATH. Set python_executable to the target interpreter or omit runner to use uv.")


def _local_environment() -> dict[str, str]:
    """Keep subprocesses in the target from finding tools in the service venv."""
    env = dict(os.environ)
    # Shell activation can refer to the target. uvx may set neither variable.
    env.pop("VIRTUAL_ENV", None)
    env.pop("UV_PROJECT_ENVIRONMENT", None)
    keep_path = env.pop("PY_DEBUG_MCP_KEEP_SERVER_PATH", None) == "1"
    if not keep_path and sys.prefix != sys.base_prefix and "PATH" in env:
        prefix = Path(sys.prefix).resolve()
        env["PATH"] = os.pathsep.join(entry for entry in os.get_exec_path(env) if entry and not Path(entry).resolve().is_relative_to(prefix))
    return env


def _debugpy_directory() -> str:
    """Python can run the debugpy package directory as a script, even in a different venv."""
    spec = find_spec("debugpy")
    if spec and spec.origin:
        directory = Path(spec.origin).parent
        if (directory / "__main__.py").is_file():
            return str(directory)
    raise RuntimeError(
        f"Server Python {sys.executable} is missing debugpy. Reinstall the server with 'uv tool install --reinstall py-debug-mcp' and restart it.",
    )


def process_exited(process: subprocess.Popen[bytes]) -> bool:
    """Check for exit without releasing a POSIX process group leader's PID."""
    if process.returncode is None and os.name == "posix":
        if hasattr(os, "waitid") and hasattr(os, "WNOWAIT"):
            return os.waitid(os.P_PID, process.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT) is not None
        if sys.platform == "darwin":
            # On macOS builds without waitid, watch for exit without waitpid.
            event = select.kevent(process.pid, filter=select.KQ_FILTER_PROC, flags=select.KQ_EV_ADD, fflags=select.KQ_NOTE_EXIT)
            with select.kqueue() as queue:
                try:
                    return bool(queue.control([event], 1, 0))
                except ProcessLookupError:
                    return True
    return process.poll() is not None


def _group_is_idle(group: int, timeout: float) -> bool:
    """killpg(group, 0) can succeed for the zombie leader alone."""
    listing = subprocess.run(
        ["ps", "-A", "-o", "pgid=,stat="],
        env={"PATH": os.defpath, "LC_ALL": "C"},
        capture_output=True,
        timeout=timeout,
        check=True,
    )
    group_id = str(group).encode()
    for row in listing.stdout.splitlines():
        fields = row.split()
        if len(fields) == 2 and fields[0] == group_id and not fields[1].startswith(b"Z"):
            return False
    return True


def _wait_for_group(process: subprocess.Popen[bytes], grace: float) -> None:
    """Allow descendants to finish even if their leader exits first."""
    deadline = time.monotonic() + grace
    if (hasattr(os, "waitid") and hasattr(os, "WNOWAIT")) or sys.platform == "darwin":
        while (remaining := deadline - time.monotonic()) > 0:
            if not process_exited(process):
                time.sleep(min(0.02, remaining))
                continue
            try:
                if _group_is_idle(process.pid, remaining):
                    return
            except OSError, subprocess.SubprocessError:
                break
            time.sleep(max(0, min(0.1, deadline - time.monotonic())))
    # Without a reliable liveness check, allow the whole grace period.
    time.sleep(max(0, deadline - time.monotonic()))


def stop_process_group(process: subprocess.Popen[bytes], *, grace: float = 1) -> None:
    """Stop an unreaped probe or launch, including the runner's children."""
    if os.name == "posix":
        # Give uv time to remove its temporary environment. Keep the leader
        # unreaped so its group ID cannot be reused before the final signal.
        # Descendants may have their own pipes, so EOF cannot prove exit.
        with suppress(ProcessLookupError):
            try:
                os.killpg(process.pid, signal.SIGTERM)
            except PermissionError:
                # Darwin can reject the signal once a leader begins exiting,
                # even before it becomes waitable. Bound the wait so real
                # permission failures still surface. Once reaped, do not signal
                # its group again: the ID could be reused.
                with suppress(subprocess.TimeoutExpired):
                    process.wait(timeout=1)
                if process.returncode is None:
                    raise
                return
            _wait_for_group(process, grace)
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except PermissionError:
                # A group with only a zombie leader may reject the final
                # signal. Preserve the timeout if the leader has exited.
                if process.poll() is None:
                    raise
        return
    if os.name == "nt":
        with suppress(OSError, subprocess.TimeoutExpired):
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(process.pid)], capture_output=True, check=False, timeout=5)
    process.kill()


class _ProbeOutput(OutputTail):
    """Save the tagged result even when later output displaces it from the tail."""

    def __init__(self) -> None:
        super().__init__()
        self.record: bytes | None = None
        self._partial = b""

    def append(self, chunk: bytes) -> None:
        super().append(chunk)
        lines = (self._partial + chunk).split(b"\n")
        # A wrapper can write an arbitrarily long line without a newline.
        self._partial = lines.pop()[:OUTPUT_TAIL_BYTES]
        for line in lines:
            if line.startswith(b"PY_DEBUG_MCP_PROBE="):
                self.record = line.removeprefix(b"PY_DEBUG_MCP_PROBE=")

    def wrapper_output(self) -> str:
        """Return diagnostics after the version record, excluding probe metadata."""
        _, marker, tail = self.text().rpartition("PY_DEBUG_MCP_PROBE=")
        return (tail.partition("\n")[2] if marker else tail).strip()


def _wait_for_probe(process: subprocess.Popen[bytes], stdout: OutputTail, stderr: OutputTail, timeout: float, cancel: Event | None) -> None:
    """Give the probe worker sole ownership of signaling and reaping its group."""
    deadline = time.monotonic() + timeout
    while True:
        if cancel is not None and cancel.is_set():
            stop_process_group(process)
            raise RuntimeError("check_environment: the check was cancelled")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            stop_process_group(process)
            raise TimeoutError(f"Environment check exceeded {timeout:g} s. Allow more time for setup with connect_timeout.")
        interval = min(remaining, 0.1) if cancel is not None else remaining
        # Don't reap the leader while a descendant may still hold a pipe.
        if not stdout.drained.is_set():
            stdout.drained.wait(interval)
        elif not stderr.drained.is_set():
            stderr.drained.wait(interval)
        else:
            with suppress(subprocess.TimeoutExpired):
                process.wait(timeout=interval)
                return


class LaunchEnvironment(BaseModel):
    """Options shared by check_environment and create_session.

    Only an explicitly supplied, nonempty runner uses the target's
    debugpy. A wrapper may run Python in another filesystem.
    """

    model_config = ConfigDict(extra="forbid")

    cwd: str | None = None
    runner: list[str] | None = None
    python_executable: str | None = None
    env: dict[str, str] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _validate_environment(self) -> Self:
        for name in ("cwd", "python_executable"):
            value = getattr(self, name)
            if value is not None and not value.strip():
                raise ValueError(f"`{name}` must not be empty or blank")
        return self

    def python_argv(self) -> list[str]:
        """Return the runner and interpreter in launch order."""
        if self.runner:
            return [*self.runner, self.python_executable or "python"]
        if self.python_executable:
            return [self.python_executable]
        if self.runner == []:
            return [_path_python({**_local_environment(), **self.env}, self.cwd)]
        python = _project_python(self.cwd)
        if python:
            return [python]
        # Let uv handle Python discovery, workspace metadata and dependencies.
        # An isolated run builds outside the checkout, even on a first run.
        return ["uv", "run", "--isolated", "--", "python"]

    def debugger_argv(self) -> list[str]:
        return ["-m", "debugpy"] if self.runner else [_debugpy_directory()]

    def prepare(self, command: list[str]) -> tuple[list[str], dict[str, str]]:
        """Anchor executable paths to cwd and find bare runner names on the service PATH."""
        env = dict(os.environ) if self.runner else _local_environment()
        uses_uv = self.runner is None and self.python_executable is None and command[0] == "uv"
        if os.path.dirname(command[0]):
            executable = os.path.abspath(os.path.join(self.cwd or os.curdir, command[0]))
            command = [executable, *command[1:]]
        elif self.runner or uses_uv:
            resolved = shutil.which(command[0])
            if resolved is None:
                raise RuntimeError(f"{command[0]!r} not found on the server PATH. Check runner or specify a local python_executable.")
            command = [os.path.abspath(resolved), *command[1:]]
        if not self.runner and not uses_uv and os.path.isabs(command[0]):
            bin_dir = Path(command[0]).parent
            venv = bin_dir.parent
            if (venv / "pyvenv.cfg").is_file():
                env["VIRTUAL_ENV"] = str(venv)
                env["PATH"] = os.pathsep.join([str(bin_dir), *filter(None, os.get_exec_path(env))])
        return command, {**env, **self.env}

    def startup_error(self, stderr: str) -> str:
        """Explain an import failure without running a custom wrapper a second time."""
        if self.runner and ("No module named debugpy" in stderr or "No module named 'debugpy'" in stderr):
            return (
                f"{stderr[-1500:]}\nThe custom runner needs debugpy in its Python environment. "
                "Omit runner to use the server's debugpy, or run 'uv pip install --python <interpreter> debugpy' "
                "with the interpreter shown above."
            )
        return stderr[-2000:]

    def start(self, command: list[str], *, probe: bool = False) -> subprocess.Popen[bytes]:
        """Start a probe or session with the same environment and path diagnostics."""
        command, env = self.prepare(command)
        try:
            return subprocess.Popen(
                command,
                cwd=self.cwd,
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                # Allow timeout cleanup to close a probe pipe even if a reader
                # is blocked on a handle inherited by a detached child.
                bufsize=0 if probe else -1,
                # During startup the runner may already have children,
                # but there is no DAP connection to terminate them through.
                start_new_session=os.name == "posix",
            )
        except (FileNotFoundError, PermissionError, NotADirectoryError) as exc:
            raise RuntimeError(f"Cannot start {command[0]!r}: {exc}. Check cwd, PATH and permissions or set python_executable.") from exc

    def check(self, timeout: float, cancel: Event | None = None) -> dict[str, str | bool]:
        """Run the chosen debugpy entry point with --version, without launching a program."""
        python = self.python_argv()
        if cancel is not None and cancel.is_set():
            raise RuntimeError("check_environment: the check was cancelled")
        process = self.start([*python, "-c", _PROBE, *self.debugger_argv(), "--version"], probe=True)
        try:
            stdout = _ProbeOutput()
            start_pipe_drain(process.stdout, stdout)
            stderr = start_pipe_drain(process.stderr)
            _wait_for_probe(process, stdout, stderr, timeout, cancel)
        finally:
            # Popen.__exit__ waits forever if the OS denied the stop signal.
            # Close our pipes and let a background waiter reap a surviving runner.
            for pipe in (process.stdout, process.stderr):
                if pipe is not None:
                    pipe.close()
            if process.returncode is None:
                try:
                    process.wait(timeout=1)
                except subprocess.TimeoutExpired:
                    Thread(target=process.wait, daemon=True).start()
        if stdout.record is None:
            detail = self.startup_error(stderr.text().strip() or stdout.text().strip())
            raise RuntimeError(f"Could not identify Python (exit code {process.returncode}). {detail}".rstrip())
        executable, version, debugger = json.loads(stdout.record)
        if not isinstance(debugger, str) or not debugger:
            detail = self.startup_error(stderr.text().strip() or stdout.wrapper_output())
            raise RuntimeError(f"Cannot load debugpy with {executable} (Python {version}). {detail}")
        if process.returncode:
            # debugpy may emit a startup warning on stderr even when the
            # only explanation of the wrapper's failure is on stdout.
            detail = "\n".join(filter(None, (stderr.text().strip()[-1000:], stdout.wrapper_output()[-1000:])))
            raise RuntimeError(f"Environment check for {executable} exited with code {process.returncode}.\n{detail}".rstrip())
        return {
            "python_executable": executable,
            "python_version": version,
            "debugpy_version": debugger,
            "temporary": self.runner is None and len(python) > 1,
        }


# Identify the interpreter *inside* the runner, including when debugpy fails to load.
_PROBE = r"""
import sys
# Only -m launches search the working directory. run_path adds the package
# directory itself, so remove the implicit -c entry before any other imports.
if sys.argv[1] != "-m" and sys.path[:1] == [""]:
    sys.path.pop(0)
import json, runpy
sys.argv = sys.argv[1:]
try:
    if sys.argv[0] == "-m":
        sys.argv.pop(0)
        runpy.run_module("debugpy", run_name="__main__", alter_sys=True)
    else:
        runpy.run_path(sys.argv[0], run_name="__main__")
finally:
    version = getattr(sys.modules.get("debugpy"), "__version__", None)
    print("\nPY_DEBUG_MCP_PROBE=" + json.dumps([sys.executable, sys.version.split()[0], version]), flush=True)
"""
