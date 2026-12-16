"""First sessions in projects that do not depend on the debugger."""

import os
import shutil
import signal
import subprocess
import sys
import time
import venv
from contextlib import suppress
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import Mock

import debugpy  # noqa: T100 - compare the launched debugger with the installed package
import pytest

from py_debug_mcp import launch_environment
from py_debug_mcp.server.session_manager import SessionManager, check_environment


if TYPE_CHECKING:
    from collections.abc import Iterator


@pytest.fixture
def manager() -> Iterator[SessionManager]:
    sessions = SessionManager()
    try:
        yield sessions
    finally:
        sessions.terminate_all()


@pytest.fixture
def project(tmp_path: Path) -> Path:
    """An offline project with one module available only in the target environment."""
    root = tmp_path / "target project"
    root.mkdir()
    (root / "pyproject.toml").write_text('[project]\nname = "target"\nversion = "1.0"\n')
    env = root / ".venv"
    venv.EnvBuilder(symlinks=os.name != "nt").create(env)
    python = env / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    site = subprocess.check_output([str(python), "-c", "import sysconfig; print(sysconfig.get_path('purelib'))"], text=True)
    (Path(site.strip()) / "target_only.py").write_text("value = 42\n")
    return python


def _run(manager: SessionManager, cwd: Path, **options) -> None:
    session = manager.create_session(script="app.py", cwd=str(cwd), breakpoint_lines=[2], **options)
    stop = session.wait_for_stopped(timeout=10)
    assert stop["status"] == "stopped", session.get_status()
    assert stop["line"] == 2
    assert session.evaluate("debugpy.__version__", stop["frame_id"]) == repr(debugpy.__version__)
    session.continue_execution(stop["thread_id"])
    assert session.wait_for_stopped(timeout=10) == {"status": "exited", "return_code": 0}, session.get_status()


def test_existing_environment_keeps_its_interpreter_and_dependencies(manager: SessionManager, project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = project.parents[2]
    cwd = root / "src"
    cwd.mkdir()
    (cwd / "app.py").write_text(
        "import debugpy, importlib.util, os, sys, target_only\n"
        "assert target_only.value == 42\n"
        f"assert sys.executable == {str(project)!r}\n"
        "assert os.environ['VIRTUAL_ENV'] == sys.prefix\n"
        "assert os.environ['PATH'] == os.path.dirname(sys.executable)\n"
        "assert importlib.util.find_spec('py_debug_mcp') is None\n",
    )
    monkeypatch.delenv("PYTHONPATH", raising=False)
    monkeypatch.setenv("VIRTUAL_ENV", sys.prefix)
    monkeypatch.setenv("PATH", "")
    (root / "uv.lock").write_text("leave this alone")
    assert check_environment(cwd=str(cwd))["python_executable"] == str(project)
    _run(manager, cwd)
    assert (root / "uv.lock").read_text() == "leave this alone"
    subprocess.run([str(project), "-c", "import importlib.util; assert importlib.util.find_spec('debugpy') is None"], check=True)


@pytest.mark.parametrize("is_project", [True, False], ids=["fresh-uv-project", "plain-directory"])
def test_uv_first_session_without_python_on_path(manager: SessionManager, tmp_path: Path, is_project: bool) -> None:
    uv = shutil.which("uv")
    if not uv or os.name == "nt":
        pytest.skip("requires uv and POSIX executable symlinks")
    tools = tmp_path / "tools"
    tools.mkdir()
    (tools / "uv").symlink_to(uv)
    (tools / "python3").symlink_to(sys.executable)
    cwd = tmp_path / "target"
    cwd.mkdir()
    if is_project:
        (cwd / "pyproject.toml").write_text('[project]\nname = "target"\nversion = "1.0"\n')
    (cwd / "app.py").write_text("import debugpy, sys\nassert sys.prefix != sys.base_prefix\n")
    before = {path.name: path.read_bytes() for path in cwd.iterdir()}
    # Require discovery through PATH. Excluding managed interpreters would
    # also reject the python3 symlink when uv installed the test interpreter.
    env = {"PATH": str(tools), "UV_OFFLINE": "1", "UV_PYTHON_INSTALL_DIR": str(tmp_path / "empty-installs")}
    checked = check_environment(cwd=str(cwd), env=env)
    assert checked["temporary"] is True
    assert checked["debugpy_version"] == debugpy.__version__
    _run(manager, cwd, env=env)
    assert {path.name: path.read_bytes() for path in cwd.iterdir()} == before


def _keep_python3(python: Path) -> Path:
    # venv may make python3 a symlink to python. Keep the original interpreter.
    base = python.resolve()
    python3 = python.with_name("python3")
    python3.unlink(missing_ok=True)
    python3.symlink_to(base)
    python.unlink()
    return python3


@pytest.mark.skipif(os.name == "nt", reason="POSIX executable symlinks")
def test_direct_launch_prefers_earlier_python3_over_later_python(manager: SessionManager, tmp_path: Path, project: Path) -> None:
    first = tmp_path / "first"
    venv.EnvBuilder(symlinks=True).create(first)
    python3 = _keep_python3(first / "bin/python")
    (tmp_path / "app.py").write_text(f"import debugpy, sys\nassert sys.prefix == {str(first)!r}\n")
    (tmp_path / "settings.env").write_text(f"PATH={python3.parent}{os.pathsep}{project.parent}\n")
    checked = check_environment(cwd=str(tmp_path), env_file="settings.env", runner=[])
    executable = checked["python_executable"]
    assert isinstance(executable, str)
    assert Path(executable).parent == python3.parent
    _run(manager, tmp_path, env_file="settings.env", runner=[])


@pytest.mark.parametrize("runner", [None, []], ids=["default", "direct"])
def test_explicit_interpreter_without_debugpy(
    manager: SessionManager,
    tmp_path: Path,
    project: Path,
    monkeypatch: pytest.MonkeyPatch,
    runner: list[str] | None,
) -> None:
    monkeypatch.setenv("VIRTUAL_ENV", sys.prefix)
    monkeypatch.setenv("UV_PROJECT_ENVIRONMENT", sys.prefix)
    (tmp_path / "app.py").write_text(
        "import debugpy, os, sys\n"
        f"assert sys.executable == {str(project)!r}\n"
        "assert os.environ['VIRTUAL_ENV'] == sys.prefix\n"
        "assert 'UV_PROJECT_ENVIRONMENT' not in os.environ\n"
        "assert os.environ['PATH'].split(os.pathsep)[0] == os.path.dirname(sys.executable)\n",
    )
    _run(manager, tmp_path, python_executable=str(project), runner=runner)


@pytest.mark.parametrize("module", ["json", "signal"])
def test_local_probe_does_not_import_project_modules(tmp_path: Path, module: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PYTHONPATH", raising=False)
    (tmp_path / f"{module}.py").write_text('open("imported", "w").close()\nprint("project output")\n')
    checked = check_environment(cwd=str(tmp_path), python_executable=sys.executable)
    assert not (tmp_path / "imported").exists()
    assert checked["debugpy_version"] == debugpy.__version__


def test_custom_probe_rejects_output_from_shadowed_debugpy(tmp_path: Path) -> None:
    # A custom runner uses -m debugpy, which can find a project module first.
    (tmp_path / "debugpy.py").write_text('print("project output")\n')
    runner = [sys.executable, "-c", "import os, sys; os.execv(sys.argv[1], sys.argv[1:])"]
    with pytest.raises(RuntimeError, match="Cannot load debugpy"):
        check_environment(cwd=str(tmp_path), runner=runner, python_executable=sys.executable)


@pytest.mark.parametrize("invalid", ["cwd", "python_executable"])
def test_invalid_paths_have_the_same_diagnostics_for_checks_and_sessions(manager: SessionManager, tmp_path: Path, invalid: str) -> None:
    file = tmp_path / "file"
    file.touch()
    cwd = str(file if invalid == "cwd" else tmp_path)
    python = sys.executable if invalid == "cwd" else str(tmp_path)
    with pytest.raises(RuntimeError, match=r"Cannot start.*python_executable") as check_error:
        check_environment(cwd=cwd, python_executable=python)
    with pytest.raises(RuntimeError, match=r"Cannot start.*python_executable") as launch_error:
        manager.create_session(script="app.py", cwd=cwd, python_executable=python, breakpoint_lines=[])
    assert str(check_error.value) == str(launch_error.value)


def test_relative_executable_paths_are_anchored_to_target_cwd(project: Path) -> None:
    cwd = project.parents[2]
    relative = str(project.relative_to(cwd))
    direct = launch_environment.LaunchEnvironment(cwd=str(cwd), python_executable=relative)
    command, env = direct.prepare(direct.python_argv())
    assert command == [str(project)]
    assert env["VIRTUAL_ENV"] == str(project.parent.parent)
    wrapped = launch_environment.LaunchEnvironment(cwd=str(cwd), runner=["./wrapper"], python_executable=relative)
    assert wrapped.prepare(wrapped.python_argv())[0] == [str(cwd / "wrapper"), relative]


def test_noisy_wrapper_cannot_displace_probe_record() -> None:
    wrapper = """\
import subprocess, sys
for _ in range(256):
    sys.stdout.buffer.write(b'x' * 4096)
    sys.stderr.buffer.write(b'y' * 4096)
sys.stdout.flush()
sys.stderr.flush()
subprocess.run(sys.argv[1:], check=True)
print('z' * 100000)
"""
    result = check_environment(runner=[sys.executable, "-c", wrapper], python_executable=sys.executable)
    assert result["debugpy_version"] == debugpy.__version__


@pytest.mark.parametrize("warning", ["", "startup warning"])
def test_wrapper_failure_after_probe_preserves_stdout(warning: str) -> None:
    wrapper = """\
import subprocess, sys
subprocess.run(sys.argv[2:], check=True, stderr=subprocess.DEVNULL)
print(sys.argv[1], file=sys.stderr)
print("wrapper cleanup failed")
sys.exit(42)
"""
    with pytest.raises(RuntimeError, match=r"(?s)exited with code 42.*wrapper cleanup failed") as error:
        check_environment(runner=[sys.executable, "-c", wrapper, warning], python_executable=sys.executable)
    assert "PY_DEBUG_MCP_PROBE=" not in str(error.value)


def test_check_and_session_report_wrapper_stdout_on_failure(manager: SessionManager) -> None:
    runner = [sys.executable, "-c", "print('wrapper failed'); raise SystemExit(2)"]
    with pytest.raises(RuntimeError, match=r"exit code 2\).*wrapper failed"):
        check_environment(runner=runner)
    with pytest.raises(RuntimeError, match=r"(?s)exited with code 2.*wrapper failed"):
        manager.create_session(script="app.py", runner=runner, breakpoint_lines=[])


def test_custom_runner_missing_debugpy_names_interpreter_and_fix(manager: SessionManager, tmp_path: Path, project: Path) -> None:
    wrapper = tmp_path / "wrapper.py"
    wrapper.write_text("import os, sys\nos.execv(sys.argv[1], sys.argv[1:])\n")
    runner = [sys.executable, str(wrapper)]
    with pytest.raises(RuntimeError, match="uv pip install --python") as error:
        manager.create_session(script="app.py", breakpoint_lines=[], runner=runner, python_executable=str(project))
    assert str(project) in str(error.value)
    with pytest.raises(RuntimeError, match="debugpy") as check_error:
        check_environment(runner=runner, python_executable=str(project))
    assert str(project) in str(check_error.value)


def test_missing_server_debugpy_names_interpreter_and_fix(manager: SessionManager, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(launch_environment, "find_spec", lambda name: None)
    with pytest.raises(RuntimeError, match="uv tool install --reinstall") as error:
        manager.create_session(script="app.py", breakpoint_lines=[], runner=[], python_executable=sys.executable)
    assert sys.executable in str(error.value)


@pytest.mark.skipif(os.name == "nt", reason="POSIX executable symlinks")
@pytest.mark.parametrize("path", ["", "missing:", ":missing", "missing::other"])
def test_missing_direct_interpreter(tmp_path: Path, path: str) -> None:
    (tmp_path / "python").symlink_to(sys.executable)
    with pytest.raises(RuntimeError, match="No python or python3 on PATH"):
        check_environment(cwd=str(tmp_path), runner=[], env={"PATH": path})


@pytest.mark.skipif(os.name != "posix", reason="POSIX process groups")
def test_child_gets_time_to_flush_after_leader_exits(tmp_path: Path) -> None:
    child = """\
import signal, sys, time
from pathlib import Path
def finish(*args):
    time.sleep(0.25)
    Path("flushed").touch()
    sys.exit(0)
signal.signal(signal.SIGTERM, finish)
Path("ready").touch()
time.sleep(30)
"""
    leader = f"import subprocess, sys, time; subprocess.Popen([sys.executable, '-c', {child!r}]); time.sleep(30)"
    proc = launch_environment.LaunchEnvironment(cwd=str(tmp_path)).start([sys.executable, "-c", leader])
    try:
        deadline = time.monotonic() + 5
        while not (tmp_path / "ready").exists():
            assert time.monotonic() < deadline
            time.sleep(0.02)
        launch_environment.stop_process_group(proc, grace=2)
        assert (tmp_path / "flushed").exists()
    finally:
        if proc.returncode is None:
            with suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
        proc.wait(timeout=5)


@pytest.mark.skipif(os.name != "posix", reason="POSIX process groups")
@pytest.mark.parametrize("returncode", [None, 0])
def test_first_signal_permission_error_requires_an_exited_leader(monkeypatch: pytest.MonkeyPatch, returncode: int | None) -> None:
    process = Mock(spec=subprocess.Popen, pid=123, returncode=None)

    def finish_wait(timeout: float) -> int:
        if returncode is None:
            raise subprocess.TimeoutExpired("probe", timeout)
        process.returncode = returncode
        return returncode

    process.wait.side_effect = finish_wait
    killpg = Mock(side_effect=PermissionError)
    monkeypatch.setattr(os, "killpg", killpg)
    if returncode is None:
        with pytest.raises(PermissionError):
            launch_environment.stop_process_group(process)
    else:
        launch_environment.stop_process_group(process)
    killpg.assert_called_once_with(process.pid, signal.SIGTERM)
    process.wait.assert_called_once_with(timeout=1)


@pytest.mark.skipif(os.name != "posix", reason="POSIX process groups")
def test_probe_permission_error_does_not_wait_for_live_runner(monkeypatch: pytest.MonkeyPatch) -> None:
    process = launch_environment.LaunchEnvironment().start([sys.executable, "-c", "import time; time.sleep(8)"], probe=True)
    try:
        monkeypatch.setattr(launch_environment.LaunchEnvironment, "start", Mock(return_value=process))
        monkeypatch.setattr(os, "killpg", Mock(side_effect=PermissionError("signal denied")))
        with pytest.raises(PermissionError, match="signal denied"):
            check_environment(runner=[], python_executable=sys.executable, connect_timeout=0.1)
        assert process.poll() is None, "check_environment waited until the runner exited"
        for pipe in (process.stdout, process.stderr):
            assert pipe is not None
            assert pipe.closed
    finally:
        process.kill()
        process.wait(timeout=5)


@pytest.mark.skipif(os.name != "posix", reason="POSIX process groups")
def test_exited_wrapper_with_detached_pipe_holder_preserves_timeout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    killpg = os.killpg
    rejected = []

    def record_native_signal(pid: int, signum: int) -> None:
        try:
            killpg(pid, signum)
        except PermissionError:
            rejected.append(signum)
            raise

    monkeypatch.setattr(os, "killpg", record_native_signal)
    child_pid = tmp_path / "child.pid"
    wrapper = (
        "import subprocess, sys\n"
        "from pathlib import Path\n"
        "child = subprocess.Popen([sys.executable, '-S', '-c', 'import time; time.sleep(30)'], start_new_session=True)\n"
        f"Path({str(child_pid)!r}).write_text(str(child.pid))\n"
    )
    # Exit without running the probe: this tests pipe cleanup independently
    # of debugpy startup time, including on a busy macOS CI runner.
    start = time.monotonic()
    try:
        with pytest.raises(TimeoutError, match="connect_timeout"):
            check_environment(runner=[sys.executable, "-c", wrapper], python_executable=sys.executable, connect_timeout=2)
        assert time.monotonic() - start < 5, "timeout waited for the detached pipe holder"
        if sys.platform == "darwin":
            assert rejected == [signal.SIGTERM], "the native first-signal rejection was not exercised"
    finally:
        if child_pid.exists():
            with suppress(ProcessLookupError):
                os.kill(int(child_pid.read_text()), signal.SIGKILL)


@pytest.mark.skipif(os.name != "posix", reason="POSIX process groups")
def test_final_signal_rejected_after_exit_preserves_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    killpg = os.killpg
    attempted = []

    def reject_final_signal(pid: int, signum: int) -> None:
        attempted.append(signum)
        if signum == signal.SIGKILL:
            raise PermissionError
        killpg(pid, signum)

    monkeypatch.setattr(os, "killpg", reject_final_signal)
    with pytest.raises(TimeoutError, match="connect_timeout"):
        check_environment(runner=[sys.executable, "-c", "import time; time.sleep(5)"], connect_timeout=0.5)
    assert attempted == [signal.SIGTERM, signal.SIGKILL]


@pytest.mark.parametrize("mode", ["uv", "wrapper", "capturing-wrapper"])
def test_probe_timeout_stops_python_child(tmp_path: Path, mode: str) -> None:
    fcntl = pytest.importorskip("fcntl")
    custom = mode != "uv"
    if not custom and not shutil.which("uv"):
        pytest.skip("requires uv")
    # Hold a lock while the interpreter lives. This also works when a dead
    # child is still visible as a zombie waiting to be reaped.
    (tmp_path / "sitecustomize.py").write_text("""\
import fcntl, os, signal, sys, time
if os.environ.get("IGNORE_TERM"):
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
with open("probe.lock", "w") as lock:
    fcntl.flock(lock, fcntl.LOCK_EX)
    lock.write(sys.prefix)
    lock.flush()
    time.sleep(10)
""")
    env = {"PYTHONPATH": str(tmp_path), "UV_OFFLINE": "1", "UV_PYTHON": sys.executable}
    runner = None
    if custom:
        env["IGNORE_TERM"] = "1"
        capture = mode == "capturing-wrapper"
        script = f"import subprocess, sys; sys.exit(subprocess.run(sys.argv[1:], capture_output={capture}).returncode)"
        runner = [sys.executable, "-S", "-c", script]
    with pytest.raises(TimeoutError, match="connect_timeout"):
        check_environment(cwd=str(tmp_path), env=env, runner=runner, python_executable=sys.executable if custom else None, connect_timeout=1)
    with (tmp_path / "probe.lock").open() as lock:
        deadline = time.monotonic() + 2
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    pytest.fail("probe child still running after timeout")
                time.sleep(0.02)
        if not custom:
            assert not Path(lock.read()).exists(), "uv left the temporary environment behind"


def test_no_outer_venv_for_a_fresh_nested_project(project: Path) -> None:
    child = project.parents[2] / "child"
    child.mkdir()
    (child / "pyproject.toml").touch()
    assert launch_environment.LaunchEnvironment(cwd=str(child)).python_argv() == ["uv", "run", "--isolated", "--", "python"]


@pytest.mark.parametrize("activated", [True, False], ids=["activated-project", "no-activation"])
def test_direct_discovery_skips_the_service_venv_unless_explicit(project: Path, monkeypatch: pytest.MonkeyPatch, activated: bool) -> None:
    service_bin = Path(sys.executable).parent
    monkeypatch.delenv("VIRTUAL_ENV", raising=False)
    monkeypatch.delenv("UV_PROJECT_ENVIRONMENT", raising=False)
    if activated:
        monkeypatch.setenv("VIRTUAL_ENV", str(project.parent.parent))
    monkeypatch.setenv("PATH", os.pathsep.join(map(str, (service_bin, project.parent))))
    assert check_environment(runner=[])["python_executable"] == str(project)
    if os.name == "posix":
        assert check_environment(python_executable="python")["python_executable"] == str(project)
    explicit = check_environment(runner=[], env={"PATH": str(service_bin)})["python_executable"]
    assert isinstance(explicit, str)
    assert Path(explicit).parent == service_bin


def test_local_launch_removes_only_inherited_service_paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    service = tmp_path / "service"
    other = tmp_path / "uv"
    tools = tmp_path / "service-tools" / "bin"
    path = os.pathsep.join(map(str, (service / "bin", tools, other / "bin", service / "extras")))
    monkeypatch.setattr(sys, "prefix", str(service))
    monkeypatch.setenv("VIRTUAL_ENV", str(other))
    monkeypatch.setenv("UV_PROJECT_ENVIRONMENT", str(other))
    monkeypatch.setenv("PATH", path)
    command = [str(tools / "python")]
    for runner in (None, []):
        launch = launch_environment.LaunchEnvironment(runner=runner)
        assert launch.prepare(command)[1]["PATH"] == os.pathsep.join((str(tools), str(other / "bin")))
        launch.env["PATH"] = path
        assert launch.prepare(command)[1]["PATH"] == path
    wrapped = launch_environment.LaunchEnvironment(runner=[sys.executable])
    assert wrapped.prepare([sys.executable, "python"])[1]["PATH"] == path
    monkeypatch.setenv("PY_DEBUG_MCP_KEEP_SERVER_PATH", "1")
    assert launch_environment.LaunchEnvironment().prepare(command)[1]["PATH"] == path


@pytest.mark.skipif(os.name == "nt", reason="POSIX directory symlinks")
def test_service_venv_alias_on_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    alias = tmp_path / "alias"
    alias.symlink_to(sys.prefix, target_is_directory=True)
    monkeypatch.setenv("PATH", str(alias / "bin"))
    with pytest.raises(RuntimeError, match="No python or python3 on PATH"):
        check_environment(runner=[])


@pytest.mark.skipif(os.name == "nt", reason="POSIX executable names")
def test_venv_with_only_python3(manager: SessionManager, project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = project.parents[2]
    other = _keep_python3(project)
    monkeypatch.setenv("VIRTUAL_ENV", sys.prefix)
    monkeypatch.setenv("PATH", str(Path(sys.executable).parent))
    (root / "app.py").write_text(
        "import debugpy, shutil, sys, target_only\n"
        "assert target_only.value == 42\n"
        "assert shutil.which('python3') == sys.executable\n"
        "assert shutil.which('python') is None\n",
    )
    assert check_environment(cwd=str(root))["python_executable"] == str(other)
    _run(manager, root)
