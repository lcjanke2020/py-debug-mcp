"""Smoke test that drives a real debugpy session end to end.

The other test modules replace the session manager or the debug session
with mocks.  This one launches the plain demo script under debugpy, using
the interpreter that is running the tests, so the DAP client, the process
handling and the session manager are exercised together.
"""

import os
import sys
import threading
import time
from contextlib import suppress
from pathlib import Path
from typing import Any, TYPE_CHECKING
from unittest.mock import ANY

import pytest

from py_debug_mcp.demo import demo_plain_script
from py_debug_mcp.server.breakpoint_store import BreakpointConfig
from py_debug_mcp.server.session_manager import DebugSession, SessionManager
from tests.bp_markers import resolve_markers


if TYPE_CHECKING:
    from collections.abc import Iterator

SCRIPT = Path(demo_plain_script.__file__).resolve()


def _first_blank_line_after(text: str) -> int:
    """Return the number of the first blank line after the line that contains *text*."""
    lines = SCRIPT.read_text(encoding="utf-8").splitlines()
    start = next(number for number, line in enumerate(lines, start=1) if text in line)
    return next(number for number, line in enumerate(lines, start=1) if number > start and not line.strip())


def _status_after_exit(session: DebugSession, timeout: float = 15.0) -> dict[str, Any]:
    """Wait until the debuggee has exited and its output has been read; return the status."""
    deadline = time.monotonic() + timeout
    status = session.get_status()
    while time.monotonic() < deadline:
        if not status["alive"] and "stdout" in status:
            return status
        time.sleep(0.1)
        status = session.get_status()
    pytest.fail(f"the debuggee did not exit and report its output in time; last status: {status}")


def _wait_until_paused_at(session: DebugSession, thread_id: int, line: int, timeout: float = 15.0) -> None:
    """Wait until the thread is paused at *line*, without collecting the stop with `wait_for_stopped`."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        # The request fails while the thread is still running.
        with suppress(RuntimeError):
            frames = session.get_stack_trace(thread_id)["body"]["stackFrames"]
            if frames and frames[0]["line"] == line:
                return
        time.sleep(0.05)
    pytest.fail(f"the thread did not pause at line {line} in time")


@pytest.fixture
def manager() -> Iterator[SessionManager]:
    session_manager = SessionManager()
    try:
        yield session_manager
    finally:
        session_manager.terminate_all()


def test_plain_script_session_from_breakpoint_to_exit(manager) -> None:
    line = resolve_markers(SCRIPT, ["STATION_2"])["STATION_2"]
    session = manager.create_session(
        script=str(SCRIPT),
        breakpoint_lines=[line],
        runner=[],
        python_executable=sys.executable,
    )

    startup = session.startup_breakpoints()
    assert startup == {
        "breakpoints": {str(SCRIPT): [line]},
        "results": [{"file": str(SCRIPT), "line": line, "verified": True, "bound_line": line, "breakpoint_id": ANY}],
    }

    stopped = session.wait_for_stopped(timeout=30)
    expected = {
        "status": "stopped",
        "reason": "breakpoint",
        "thread_id": stopped["thread_id"],
        "frame_id": stopped["frame_id"],
        "primary_frame_id": stopped["frame_id"],  # stopped in the primary file
        "file": str(SCRIPT),
        "line": line,
        "function": "main",
    }
    # Older adapters can assign an ID without reporting it at a stop.
    if "hitBreakpointIds" in session.dap.current_stop["body"]:
        expected["hit_breakpoint_ids"] = [startup["results"][0]["breakpoint_id"]]
    assert stopped == expected
    frame_id = stopped["frame_id"]
    # First pass through the loop, stopped before `total += i` has run.
    assert session.evaluate("i", frame_id) == "1"
    assert session.evaluate("total", frame_id) == "0"
    assert session.evaluate("label", frame_id) == "'1'"
    assert session.get_page_state(frame_id)["available"] is False

    # Nothing else stops while the debuggee sits at the breakpoint, so a
    # short wait has to come back at its own deadline.
    started = time.monotonic()
    assert session.wait_for_stopped(timeout=1) == {"status": "timeout"}
    assert time.monotonic() - started < 10

    # debugpy moves a breakpoint on a blank line to code nearby, and does
    # not verify one in a file that does not exist.  Both have to show.
    blank = _first_blank_line_after("from __future__ import")
    moved = session.add_breakpoints([blank])["results"]
    assert [(result["line"], result["verified"]) for result in moved] == [(blank, True), (line, True)]
    assert moved[0]["bound_line"] != blank
    assert moved[1]["bound_line"] == line
    missing = session.add_breakpoints([1], file="/no/such/file.py")["results"]
    assert [(result["line"], result["verified"]) for result in missing] == [(1, False)]
    assert missing[0]["message"]
    session.remove_breakpoints([1], file="/no/such/file.py")

    assert session.remove_breakpoints([line, blank]) == {"breakpoints": {}, "results": []}
    session.continue_execution(stopped["thread_id"])
    # The program runs to its end.  The wait says so well before its own
    # timeout, and every later wait says so at once.
    started = time.monotonic()
    assert session.wait_for_stopped(timeout=60) == {"status": "exited", "return_code": 0}
    assert session.wait_for_stopped(timeout=60) == {"status": "exited", "return_code": 0}
    assert time.monotonic() - started < 20

    status = _status_after_exit(session)
    assert status["return_code"] == 0
    assert "total=120" in status["stdout"]


@pytest.mark.skipif(sys.platform == "win32", reason="requires symlinks")
@pytest.mark.parametrize("link", ["cwd", "script", "explicit_primary"])
@pytest.mark.parametrize("deselect", [False, True])
def test_saving_and_restoring_preserve_live_breakpoint_paths(manager, tmp_path, isolated_state, link, deselect) -> None:
    project = tmp_path / "project"
    project.mkdir()
    script = project / "app.py"
    script.write_text("a = 1\nprint(a)\nprint(a + 1)\n", encoding="utf-8")
    alias = tmp_path / "alias"
    alias.symlink_to(project)
    (project / "link.py").symlink_to(script)
    cwd, name = (alias, "app.py") if link == "cwd" else (project, "link.py")
    launch = {"script": name, "cwd": str(cwd), "python_executable": sys.executable}
    if link == "explicit_primary":
        launch["primary_file"] = "app.py"
    original = manager.create_session(**launch, breakpoint_lines=[1, 2])
    stop = original.wait_for_stopped(timeout=15)
    assert stop["line"] == 1
    assert original.startup_breakpoints()["breakpoints"] == {stop["file"]: [1, 2]}
    assert all(result["file"] == stop["file"] for result in original.startup_breakpoints()["results"])
    original.save_breakpoint_config("both")
    assert original.list_breakpoints() == {stop["file"]: [1, 2]}
    original.save_breakpoint_config("edited")
    assert original.remove_breakpoints([1, 2])["breakpoints"] == {}
    original.continue_execution(stop["thread_id"])
    assert original.wait_for_stopped(timeout=15)["status"] == "exited"

    saved = BreakpointConfig(str(cwd), "both").inspect()
    confirmation = saved["confirmation"] if saved["confirmation_required"] else None
    restored = manager.create_session(**launch, breakpoint_lines=[], breakpoint_config="both", breakpoint_confirmation=confirmation)
    stop = restored.wait_for_stopped(timeout=15)
    assert stop["line"] == 1
    assert restored.startup_breakpoints()["breakpoints"] == {stop["file"]: [1, 2]}
    if deselect:
        restored.deselect_breakpoint_config()
    file = None if link == "explicit_primary" else str(script)
    assert restored.remove_breakpoints([2], file=file)["breakpoints"] == {stop["file"]: [1]}
    assert restored.remove_breakpoints([1], file=file)["breakpoints"] == {}
    added = restored.add_breakpoints([3], file=file)
    restored.continue_execution(stop["thread_id"])
    next_stop = restored.wait_for_stopped(timeout=15)
    assert next_stop["line"] == 3
    assert added["breakpoints"] == {next_stop["file"]: [3]}
    assert added["results"][0]["file"] == next_stop["file"]
    restored.continue_execution(next_stop["thread_id"])
    assert restored.wait_for_stopped(timeout=15)["status"] == "exited"


@pytest.mark.skipif(sys.platform == "win32", reason="requires symlinks")
def test_empty_startup_entry_never_splits_edits_between_aliases(manager, tmp_path, isolated_state) -> None:
    project = tmp_path / "project"
    project.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(project)
    script = project / "app.py"
    # Wait until the first edit has reached debugpy, even on a slow runner.
    script.write_text("import os, time\nwhile not os.path.exists('go'): time.sleep(0.01)\nprint(1)\nprint(2)\n", encoding="utf-8")
    session = manager.create_session(cwd=str(alias), script="app.py", breakpoint_lines=[], python_executable=sys.executable)
    session.add_breakpoints([3], file=str(script))
    (project / "go").touch()
    stop = session.wait_for_stopped(timeout=15)
    assert stop["line"] == 3
    session.save_breakpoint_config("example")
    edited = session.add_breakpoints([4], file=str(script))
    assert edited["breakpoints"] == {stop["file"]: [3, 4]}
    assert BreakpointConfig(str(project), "example").inspect()["files"] == {"app.py": {"3": {}, "4": {}}}
    session.continue_execution(stop["thread_id"])
    assert session.wait_for_stopped(timeout=15)["line"] == 4


@pytest.mark.skipif(sys.platform == "win32", reason="requires symlinks")
def test_remove_through_helper_stop_path_after_deselect(manager, tmp_path, isolated_state) -> None:
    project = tmp_path / "project"
    project.mkdir()
    (project / "app.py").write_text("import helper\n", encoding="utf-8")
    (project / "real.py").write_text("x = 1\nprint(x)\n", encoding="utf-8")
    (project / "helper.py").symlink_to(project / "real.py")
    launch = {"script": "app.py", "cwd": str(project), "python_executable": sys.executable}
    original = manager.create_session(**launch, breakpoint_lines=[1])
    assert original.wait_for_stopped(timeout=15)["line"] == 1
    original.add_breakpoints([1, 2], file="helper.py")
    original.remove_breakpoints([1])
    original.save_breakpoint_config("helper")
    manager.terminate_session(original.session_id)

    saved = BreakpointConfig(str(project), "helper").inspect()
    confirmation = saved["confirmation"] if saved["confirmation_required"] else None
    restored = manager.create_session(**launch, breakpoint_lines=[], breakpoint_config="helper", breakpoint_confirmation=confirmation)
    stop = restored.wait_for_stopped(timeout=15)
    assert stop["line"] == 1
    restored.deselect_breakpoint_config()
    edited = restored.remove_breakpoints([2], file=stop["file"])
    assert list(edited["breakpoints"].values()) == [[1]]
    restored.continue_execution(stop["thread_id"])
    assert restored.wait_for_stopped(timeout=15)["status"] == "exited"
    assert BreakpointConfig(str(project), "helper").inspect()["files"] == saved["files"]


def test_stop_in_a_helper_file_and_a_failing_exit(manager, tmp_path) -> None:
    """Execution stops in a file other than the primary one, then the program exits with a code."""
    (tmp_path / "helper.py").write_text("def score(base):\n    bonus = base * 2\n    return bonus\n", encoding="utf-8")
    (tmp_path / "app.py").write_text("import sys\nfrom helper import score\nvalue = score(21)\nprint(value)\nsys.exit(3)\n", encoding="utf-8")
    session = manager.create_session(
        script="app.py",
        cwd=str(tmp_path),
        breakpoint_lines=[3],
        runner=[],
        python_executable=sys.executable,
    )
    first = session.wait_for_stopped(timeout=30)
    assert (first["status"], first["line"], first["function"]) == ("stopped", 3, "<module>")

    # A relative breakpoint file is taken from the session's cwd.
    assert session.add_breakpoints([2], file="helper.py")["results"] == [
        {"file": str(tmp_path / "helper.py"), "line": 2, "verified": True, "bound_line": 2, "breakpoint_id": ANY},
    ]
    session.continue_execution(first["thread_id"])
    inner = session.wait_for_stopped(timeout=30)

    assert (inner["status"], inner["file"], inner["line"], inner["function"]) == ("stopped", str(tmp_path / "helper.py"), 2, "score")
    assert inner["primary_frame_id"] != inner["frame_id"]
    assert session.get_status().items() >= inner.items()
    # `base` is a local of the helper: it exists in the stopped frame only.
    assert session.evaluate("base", inner["frame_id"]) == "21"
    assert session.evaluate("__name__", inner["frame_id"]) == "'helper'"
    assert session.evaluate("__name__", inner["primary_frame_id"]) == "'__main__'"

    session.step_over(inner["thread_id"])
    stepped = session.wait_for_stopped(timeout=30)
    assert (stepped["status"], stepped["reason"], stepped["line"]) == ("stopped", "step", 3)
    assert session.get_status().items() >= stepped.items()

    session.remove_breakpoints([2], file="helper.py")
    session.remove_breakpoints([3])
    session.continue_execution(inner["thread_id"])
    assert session.wait_for_stopped(timeout=60) == {"status": "exited", "return_code": 3}


def test_a_runner_that_is_slow_to_start_needs_a_matching_connect_timeout(manager, tmp_path) -> None:
    """A runner that sleeps before it starts Python stands in for a first `uv run`."""
    (tmp_path / "app.py").write_text("print('started')\n", encoding="utf-8")
    # Run the delay in the process that receives the timeout, bypassing
    # the Windows venv launcher. A refused connection can take two seconds
    # on Windows. Keep the runner asleep until that first attempt returns.
    python = str(Path(sys.base_prefix) / "python.exe") if sys.platform == "win32" else sys.executable
    delay = "4" if sys.platform == "win32" else "1.5"
    slow_runner = [python, "-c", "import subprocess, sys, time; time.sleep(float(sys.argv[1])); sys.exit(subprocess.call(sys.argv[2:]))", delay]
    launch = {"script": "app.py", "cwd": str(tmp_path), "breakpoint_lines": [1], "runner": slow_runner, "python_executable": sys.executable}

    with pytest.raises(TimeoutError, match=r"within 0\.3 s"):
        manager.create_session(**launch, connect_timeout=0.3)

    session = manager.create_session(**launch)
    stop = session.wait_for_stopped(timeout=30)
    assert stop["status"] == "stopped"
    session.continue_execution(stop["thread_id"])
    assert session.wait_for_stopped(timeout=30) == {"status": "exited", "return_code": 0}


def test_polling_logpoints_and_a_stop_that_was_never_collected(manager, tmp_path) -> None:
    (tmp_path / "app.py").write_text("total = 0\nfor i in range(3):\n    total += i\ndone = total\nprint(done)\n", encoding="utf-8")
    session = manager.create_session(
        script="app.py",
        cwd=str(tmp_path),
        breakpoint_lines=[1],
        runner=[],
        python_executable=sys.executable,
    )

    # A client that polls with a zero timeout has to see the stop once it has happened.
    deadline = time.monotonic() + 30
    first = session.wait_for_stopped(timeout=0)
    while first["status"] == "timeout" and time.monotonic() < deadline:
        time.sleep(0.05)
        first = session.wait_for_stopped(timeout=0)
    assert (first["status"], first["line"]) == ("stopped", 1)
    thread_id = first["thread_id"]

    # A logpoint writes a message each time execution passes and does not
    # stop.  debugpy sends the messages to the debug client only, so
    # get_status is where the MCP client can read them.
    session.add_breakpoints([3, 4], options={3: {"logMessage": "i={i} total={total}"}})
    session.continue_execution(thread_id)
    at_done = session.wait_for_stopped(timeout=30)
    assert (at_done["status"], at_done["reason"], at_done["line"]) == ("stopped", "breakpoint", 4)
    status = session.get_status()
    assert status["alive"] is True
    assert status["debugger_output"] == os.linesep.join(["i=0 total=0", "i=1 total=0", "i=2 total=1", ""])

    # Step, look at the stack without calling wait_for_stopped, and
    # continue.  The stop of the step was never collected, and the next
    # wait must not report it as if it had just happened.
    session.step_over(thread_id)
    _wait_until_paused_at(session, thread_id, 5)
    session.continue_execution(thread_id)
    assert session.wait_for_stopped(timeout=60) == {"status": "exited", "return_code": 0}

    status = _status_after_exit(session)
    assert status["stdout"] == f"3{os.linesep}"
    assert status["debugger_output"].endswith(f"i=2 total=1{os.linesep}")


def test_a_debuggee_that_runs_a_python_child_process_finishes(manager, tmp_path) -> None:
    """debugpy must not hold the child back to wait for a debug connection that this client never makes."""
    (tmp_path / "app.py").write_text(
        "import subprocess\n"
        "import sys\n"
        "out = subprocess.run([sys.executable, '-c', 'print(40 + 2)'], capture_output=True, text=True, check=True)\n"
        "print('child said', out.stdout.strip())\n",
        encoding="utf-8",
    )
    session = manager.create_session(
        script="app.py",
        cwd=str(tmp_path),
        breakpoint_lines=[3],
        runner=[],
        python_executable=sys.executable,
    )
    first = session.wait_for_stopped(timeout=30)
    assert (first["status"], first["line"]) == ("stopped", 3)

    session.remove_breakpoints([3])
    session.continue_execution(first["thread_id"])

    assert session.wait_for_stopped(timeout=30) == {"status": "exited", "return_code": 0}
    assert _status_after_exit(session)["stdout"] == f"child said 42{os.linesep}"


def test_status_polling_alone_returns_logpoint_messages(manager, tmp_path) -> None:
    """A client that calls nothing but get_status sends no request that would read the debugger's messages."""
    (tmp_path / "app.py").write_text("import time\nvalue = 41\ntime.sleep(30)\n", encoding="utf-8")
    session = manager.create_session(
        script="app.py",
        cwd=str(tmp_path),
        breakpoint_lines=[1],
        runner=[],
        python_executable=sys.executable,
    )
    first = session.wait_for_stopped(timeout=30)
    session.add_breakpoints([2], options={2: {"logMessage": "value is next"}})
    session.continue_execution(first["thread_id"])

    deadline = time.monotonic() + 15
    status = session.get_status()
    while "debugger_output" not in status and time.monotonic() < deadline:
        time.sleep(0.05)
        status = session.get_status()

    # The program is in its long sleep; the fixture ends it.
    assert status["alive"] is True
    assert status["debugger_output"] == f"value is next{os.linesep}"


def test_a_resume_while_the_program_runs_is_refused_and_the_session_stays_usable(manager, tmp_path, monkeypatch) -> None:
    """debugpy does not answer a `continue` for a running program, nor any request after it."""
    monkeypatch.setattr("py_debug_mcp.server.session_manager.PAUSE_SETTLE_WAIT", 0.1)
    (tmp_path / "app.py").write_text("import time\nn = 0\nwhile n < 60:\n    n += 1\n    time.sleep(0.01)\nprint('done', n)\n", encoding="utf-8")
    session = manager.create_session(
        script="app.py",
        cwd=str(tmp_path),
        breakpoint_lines=[2, 6],
        runner=[],
        python_executable=sys.executable,
    )
    thread_id = session.wait_for_stopped(timeout=30)["thread_id"]
    session.continue_execution(thread_id)

    # The loop takes more than half a second, so the program is running.
    status = session.get_status()
    assert status["status"] == "running"
    assert "frame_id" not in status
    for resume in (session.continue_execution, session.step_over):
        with pytest.raises(RuntimeError, match="The program is not paused"):
            resume(thread_id)

    # The breakpoint after the loop is still reported, and requests are still answered.
    at_print = session.wait_for_stopped(timeout=30)
    assert (at_print["status"], at_print["reason"], at_print["line"]) == ("stopped", "breakpoint", 6)
    assert session.evaluate("n", at_print["frame_id"]) == "60"

    session.continue_execution(thread_id)
    assert session.wait_for_stopped(timeout=30) == {"status": "exited", "return_code": 0}
    # The program has ended, so there is nothing to resume.
    with pytest.raises(RuntimeError, match="The program is not paused"):
        session.continue_execution(thread_id)


@pytest.mark.parametrize("pause_worker", [False, True])
def test_stepping_a_blocked_thread_leaves_the_worker_resumable(manager, tmp_path, pause_worker) -> None:
    (tmp_path / "app.py").write_text(
        "import threading, time\ndef worker():\n    time.sleep(0.3)\n    n = 42\n    print(n)\nt = threading.Thread(target=worker)\nt.start()\nt.join()\n",
        encoding="utf-8",
    )
    session = manager.create_session(script="app.py", cwd=str(tmp_path), breakpoint_lines=[5], python_executable=sys.executable)
    stop = session.wait_for_stopped(timeout=15)
    main_thread = next(t["id"] for t in session.get_threads()["body"]["threads"] if t["name"] == "MainThread")
    assert main_thread != stop["thread_id"]
    scopes = session.get_scopes(stop["frame_id"])["body"]["scopes"]
    local = next(s["variablesReference"] for s in scopes if s["name"] == "Locals")
    # debugpy can acknowledge the request without resuming the worker.
    if pause_worker:
        session.pause(stop["thread_id"])
    session.step_over(main_thread)
    status = session.get_status()
    if pause_worker:
        # The pause notification may have changed the stop reason.
        assert status["frame_id"] == stop["frame_id"]
    else:
        assert status.items() >= stop.items()
    assert session.evaluate("n", status["frame_id"]) == "42"
    session.set_variable(local, "n", "43")
    session.continue_execution(status["thread_id"])
    assert session.wait_for_stopped(timeout=15) == {"status": "exited", "return_code": 0}
    assert _status_after_exit(session)["stdout"].strip() == "43"


def test_a_second_wait_does_not_hide_a_collected_stop(manager, tmp_path, monkeypatch) -> None:
    (tmp_path / "app.py").write_text("answer = 42\nprint(answer)\n", encoding="utf-8")
    session = manager.create_session(script="app.py", cwd=str(tmp_path), breakpoint_lines=[2], python_executable=sys.executable)
    stop = session.wait_for_stopped(timeout=15)
    entered = threading.Event()
    assert session.dap is not None
    original = session.dap.wait_for_any_event

    def wait(*args, **kwargs):
        entered.set()
        return original(*args, **kwargs)

    monkeypatch.setattr(session.dap, "wait_for_any_event", wait)
    cancel = threading.Event()
    waiter = threading.Thread(target=session.wait_for_stopped, kwargs={"timeout": 10, "cancel": cancel})
    waiter.start()
    try:
        assert entered.wait(timeout=2)
        deadline = time.monotonic() + 1
        while True:
            [summary] = manager.list_sessions()
            status = session.get_status()
            if "busy" not in (summary["status"], status["status"]) or time.monotonic() >= deadline:
                break
            time.sleep(0.01)
        assert summary["status"] == "stopped"
        assert status.items() >= stop.items()
        assert waiter.is_alive()
    finally:
        cancel.set()
        waiter.join(timeout=2)
    assert not waiter.is_alive()


def test_discover_a_program_that_exited_before_the_first_read(manager, tmp_path) -> None:
    (tmp_path / "app.py").write_text("import os\nprint(os.getpid())\n", encoding="utf-8")
    session = manager.create_session(script="app.py", cwd=str(tmp_path), breakpoint_lines=[], python_executable=sys.executable)
    assert session.proc is not None
    assert session.proc.wait(timeout=15) == 0

    [summary] = manager.list_sessions(include_exited=True)
    assert summary["status"] == "exited"
    assert summary["session_id"] == session.session_id
    assert summary["pid"] == int(_status_after_exit(session)["stdout"])
    assert manager.list_sessions() == []


def test_a_rejected_step_keeps_the_stop_that_is_still_current(manager, tmp_path) -> None:
    (tmp_path / "app.py").write_text("x = 1\nx += 10\nprint(x)\n", encoding="utf-8")
    session = manager.create_session(
        script="app.py",
        cwd=str(tmp_path),
        breakpoint_lines=[2],
        runner=[],
        python_executable=sys.executable,
    )
    # Find the paused thread without collecting the stop.
    deadline = time.monotonic() + 15
    threads = session.get_threads()["body"]["threads"]
    while not threads and time.monotonic() < deadline:
        time.sleep(0.05)
        threads = session.get_threads()["body"]["threads"]
    thread_id = threads[0]["id"]
    _wait_until_paused_at(session, thread_id, 2)

    with pytest.raises(RuntimeError, match="stepOver"):
        session.step_over(thread_id + 999_999)

    # debugpy rejected the step, so the program is where it was.
    assert session.get_status()["line"] == 2
    stop = session.wait_for_stopped(timeout=5)
    assert (stop["status"], stop["reason"], stop["line"]) == ("stopped", "breakpoint", 2)

    session.continue_execution(thread_id)
    assert session.wait_for_stopped(timeout=30) == {"status": "exited", "return_code": 0}


def test_get_scopes_rejects_a_frame_that_has_returned(manager, tmp_path) -> None:
    (tmp_path / "app.py").write_text("def work():\n    return 7\nn = work()\nprint(n)\n", encoding="utf-8")
    session = manager.create_session(script="app.py", cwd=str(tmp_path), breakpoint_lines=[2, 4], python_executable=sys.executable)
    stop = session.wait_for_stopped(timeout=15)
    assert session.get_scopes(stop["frame_id"])["body"]["scopes"]
    session.continue_execution(stop["thread_id"])
    assert session.wait_for_stopped(timeout=15)["line"] == 4
    with pytest.raises(RuntimeError, match="expired frame_id"):
        session.get_scopes(stop["frame_id"])


def test_evaluation_writes_require_a_safe_local_path(manager, tmp_path) -> None:
    (tmp_path / "app.py").write_text(
        "a = [[1], [2]]\nlast_a = a[-1]\n"
        "b = [[1], [2]]\nlast_b = b[-1]\n"
        "c = [[[1]], [[2]]]\nlast_c = c[-1][0]\n"
        "print(a, b, c)\n",
        encoding="utf-8",
    )
    session = manager.create_session(script="app.py", cwd=str(tmp_path), breakpoint_lines=[7], python_executable=sys.executable)
    frame = session.wait_for_stopped(timeout=15)["frame_id"]

    def child(ref, name):
        return next(v["variablesReference"] for v in session.get_variables(ref)["body"]["variables"] if v["name"] == name)

    # Listing Locals before or after a direct evaluation gives a safe target.
    a = session.evaluate_expression("a.pop()", frame)["variables_reference"]
    assert a == child(frame, "last_a")
    session.set_variable(a, "0", "7")
    b = child(frame, "last_b")
    assert b == session.evaluate_expression("b.pop()", frame)["variables_reference"]
    session.set_variable(b, "0", "8")

    # Listing the nested child replaces debugpy's assignment path with c.pop()[0].
    c = child(frame, "last_c")
    assert c == child(session.evaluate_expression("c.pop()", frame)["variables_reference"], "0")
    with pytest.raises(RuntimeError, match="read-only"):
        session.set_variable(c, "0", "9")
    assert session.evaluate("(last_c[0], len(c), c[0][0][0])", frame) == "(2, 1, 1)"
    session.set_variable(child(frame, "last_c"), "0", "9")
    assert session.evaluate("(last_a[0], last_b[0], last_c[0], len(a), len(b), len(c))", frame) == "(7, 8, 9, 1, 1, 1)"


def test_evaluation_makes_an_indexed_path_read_only(manager, tmp_path) -> None:
    (tmp_path / "app.py").write_text("items = [[[1]], [[2]]]\noriginal = items.copy()\nprint(items)\n", encoding="utf-8")
    session = manager.create_session(script="app.py", cwd=str(tmp_path), breakpoint_lines=[3], python_executable=sys.executable)
    frame = session.wait_for_stopped(timeout=15)["frame_id"]

    def child(ref, name):
        return next(v["variablesReference"] for v in session.get_variables(ref)["body"]["variables"] if v["name"] == name)

    # After the pop, items[0] names the element that remains.
    first = child(child(frame, "items"), "0")
    popped = session.evaluate_expression("items.pop(0)", frame)["variables_reference"]
    assert popped == first
    with pytest.raises(RuntimeError, match="read-only"):
        session.set_variable(popped, "0", "[99]")
    with pytest.raises(RuntimeError, match="read-only"):
        session.set_variable(child(popped, "0"), "0", "99")
    assert session.evaluate("(original[0][0][0], original[1][0][0])", frame) == "(1, 2)"
    # A fresh listing gives the removed element a path that still names it.
    session.set_variable(child(child(child(frame, "original"), "0"), "0"), "0", "99")
    assert session.evaluate("(original[0][0][0], original[1][0][0])", frame) == "(99, 2)"


def test_an_assigned_variable_stays_writable_after_evaluating_it(manager, tmp_path) -> None:
    (tmp_path / "app.py").write_text("last = None\nprint(last)\n", encoding="utf-8")
    session = manager.create_session(script="app.py", cwd=str(tmp_path), breakpoint_lines=[2], python_executable=sys.executable)
    frame = session.wait_for_stopped(timeout=15)["frame_id"]
    # debugpy assigns through the name that set_variable gave the new list.
    assigned = session.set_variable(frame, "last", "[[1]]")["body"]["variablesReference"]
    assert session.evaluate_expression("last", frame)["variables_reference"] == assigned
    session.set_variable(assigned, "0", "[7]")
    assert session.evaluate("last", frame) == "[[7]]"


def test_write_through_the_reference_returned_by_a_container_assignment(manager, tmp_path) -> None:
    (tmp_path / "app.py").write_text("items = [[1], [2]]\nprint(items)\n", encoding="utf-8")
    session = manager.create_session(script="app.py", cwd=str(tmp_path), breakpoint_lines=[2], python_executable=sys.executable)
    frame = session.wait_for_stopped(timeout=15)["frame_id"]
    listed = {v["name"]: v for v in session.get_variables(frame)["body"]["variables"]}
    assigned = session.set_variable(listed["items"]["variablesReference"], "0", "[5]")["body"]["variablesReference"]
    session.set_variable(assigned, "0", "9")
    assert session.evaluate("items", frame) == "[[9], [2]]"


def test_assignment_result_keeps_the_path_an_evaluation_gave(manager, tmp_path) -> None:
    (tmp_path / "app.py").write_text("items = [[1, 2], [3, 4]]\nalias = None\nprint(items)\n", encoding="utf-8")
    session = manager.create_session(script="app.py", cwd=str(tmp_path), breakpoint_lines=[3], python_executable=sys.executable)
    frame = session.wait_for_stopped(timeout=15)["frame_id"]
    # debugpy knows [3, 4] as items[-1] and keeps that path after the assignment.
    evaluated = session.evaluate_expression("items[-1]", frame)["variables_reference"]
    assert session.set_variable(frame, "alias", "items.pop()")["body"]["variablesReference"] == evaluated
    with pytest.raises(RuntimeError, match="read-only"):
        session.set_variable(evaluated, "0", "99")
    assert session.evaluate("(items[0][0], alias[0], len(items))", frame) == "(1, 3, 1)"
    # A fresh listing names the list through alias.
    listed = {v["name"]: v for v in session.get_variables(frame)["body"]["variables"]}
    session.set_variable(listed["alias"]["variablesReference"], "0", "99")
    assert session.evaluate("(items[0][0], alias[0], len(items))", frame) == "(1, 99, 1)"


def test_evaluation_makes_an_assigned_element_read_only(manager, tmp_path) -> None:
    (tmp_path / "app.py").write_text("items = [[[1]], [[2]]]\nprint(items)\n", encoding="utf-8")
    session = manager.create_session(script="app.py", cwd=str(tmp_path), breakpoint_lines=[2], python_executable=sys.executable)
    frame = session.wait_for_stopped(timeout=15)["frame_id"]
    listed = {v["name"]: v for v in session.get_variables(frame)["body"]["variables"]}
    # debugpy knows the new list as items[0], which is an index and not a name.
    assigned = session.set_variable(listed["items"]["variablesReference"], "0", "[[5]]")["body"]["variablesReference"]
    assert session.evaluate_expression("items.pop(0)", frame)["variables_reference"] == assigned
    with pytest.raises(RuntimeError, match="read-only"):
        session.set_variable(assigned, "0", "[99]")
    assert session.evaluate("(items[0][0][0], len(items))", frame) == "(2, 1)"


def test_children_of_an_evaluated_value_omit_the_expression(manager, tmp_path) -> None:
    (tmp_path / "app.py").write_text("items = [[1, 2], [3, 4]]\nprint(items)\n", encoding="utf-8")
    session = manager.create_session(script="app.py", cwd=str(tmp_path), breakpoint_lines=[2], python_executable=sys.executable)
    frame = session.wait_for_stopped(timeout=15)["frame_id"]
    popped = session.evaluate_expression("items.pop()", frame)["variables_reference"]
    # debugpy names the first entry items.pop()[0]. Evaluating that would pop again.
    assert not any("evaluateName" in entry for entry in session.get_variables(popped)["body"]["variables"])
    listed = {entry["name"]: entry for entry in session.get_variables(frame)["body"]["variables"]}
    assert listed["items"]["evaluateName"] == "items"
    entries = session.get_variables(listed["items"]["variablesReference"])["body"]["variables"]
    assert next(entry for entry in entries if entry["name"] == "0")["evaluateName"] == "items[0]"
    assert session.evaluate("len(items)", frame) == "1"


def _step_and_leave_the_stop_uncollected(session: DebugSession, thread_id: int) -> None:
    session.step_over(thread_id)
    # The step has finished, but no tool has read the new stop or its frames.
    assert session.dap is not None
    assert session.dap.wait_until_paused(15)


def test_inspect_after_a_step_before_collecting_its_stop(manager, tmp_path) -> None:
    source = "def run():\n    items = [1, 2]\n    n = 1\n    n += 1\n    n += 1\n    n += 1\n    n += 1\n    print(n, items)\nrun()\n"
    (tmp_path / "app.py").write_text(source, encoding="utf-8")
    session = manager.create_session(script="app.py", cwd=str(tmp_path), breakpoint_lines=[4], python_executable=sys.executable)
    stop = session.wait_for_stopped(timeout=15)
    frame, thread = stop["frame_id"], stop["thread_id"]
    local = next(scope["variablesReference"] for scope in session.get_scopes(frame)["body"]["scopes"] if scope["name"] == "Locals")

    def entries(ref):
        return {v["name"]: v for v in session.get_variables(ref)["body"]["variables"]}

    _step_and_leave_the_stop_uncollected(session, thread)
    assert entries(local)["n"]["value"] == "2"
    _step_and_leave_the_stop_uncollected(session, thread)
    assert session.get_scopes(frame)["body"]["scopes"]
    _step_and_leave_the_stop_uncollected(session, thread)
    assert session.get_stack_trace(thread)["body"]["stackFrames"][0]["line"] == 7

    # An evaluation before the stop is collected must not block a later write.
    session.step_over(thread)
    assert session.dap is not None
    assert session.dap.wait_until_paused(15)
    assert session.evaluate_expression("items", frame)["variables_reference"] > 0
    assert session.wait_for_stopped(timeout=15)["line"] == 8
    session.set_variable(entries(frame)["items"]["variablesReference"], "0", "9")
    assert session.evaluate("(n, items)", frame) == "(5, [9, 2])"


DEEP_STACK = """\
def walk(depth, items):
    if depth == 0:
        return len(items)
    return walk(depth - 1, items)
def run():
    items = [1, 2]
    total = 0
    total += walk(25, items)
    print(total)
run()
"""


def test_inspect_a_live_frame_below_the_frames_that_get_stack_trace_returns(manager, tmp_path) -> None:
    (tmp_path / "app.py").write_text(DEEP_STACK, encoding="utf-8")
    session = manager.create_session(script="app.py", cwd=str(tmp_path), breakpoint_lines=[3, 7], python_executable=sys.executable)
    first = session.wait_for_stopped(timeout=15)
    session.continue_execution(first["thread_id"])
    second = session.wait_for_stopped(timeout=15)
    assert (first["line"], second["line"]) == (7, 3)
    # run() is still live, 26 calls below the stop. The tool returns 20 frames.
    outer = first["frame_id"]
    assert outer not in [frame["id"] for frame in session.get_stack_trace(second["thread_id"])["body"]["stackFrames"]]

    def entries(ref):
        return {v["name"]: v for v in session.get_variables(ref)["body"]["variables"]}

    local = next(scope["variablesReference"] for scope in session.get_scopes(outer)["body"]["scopes"] if scope["name"] == "Locals")
    assert entries(local)["total"]["value"] == "0"
    # An evaluation in that frame must not block a write through a listing.
    assert session.evaluate_expression("items", outer)["variables_reference"] > 0
    session.set_variable(entries(second["frame_id"])["items"]["variablesReference"], "0", "9")
    assert session.evaluate("items", second["frame_id"]) == "[9, 2]"


def test_evaluating_another_threads_frame_keeps_its_scopes_available(manager, tmp_path) -> None:
    (tmp_path / "app.py").write_text(
        "import sys, threading\n"
        "main_frame = sys._getframe()\n"
        "def worker():\n"
        "    print('worker')\n"
        "t = threading.Thread(target=worker)\n"
        "t.start()\n"
        "t.join()\n",
        encoding="utf-8",
    )
    session = manager.create_session(script="app.py", cwd=str(tmp_path), breakpoint_lines=[4], python_executable=sys.executable)
    stop = session.wait_for_stopped(timeout=15)
    main = next(t["id"] for t in session.get_threads()["body"]["threads"] if t["name"] == "MainThread")
    assert main != stop["thread_id"]
    frames = session.get_stack_trace(main)["body"]["stackFrames"]
    module = next(frame["id"] for frame in frames if frame["name"] == "<module>")
    # debugpy uses the frame ID as the evaluation result's reference too.
    assert session.evaluate_expression("main_frame", stop["frame_id"])["variables_reference"] == module
    assert any(scope["name"] == "Locals" for scope in session.get_scopes(module)["body"]["scopes"])


def test_get_scopes_for_a_frame_that_a_local_holds(manager, tmp_path) -> None:
    source = "import sys\ndef helper():\n    caller = sys._getframe(1)\n    here = 1\n    return here\ndef run():\n    n = 1\n    helper()\nrun()\n"
    (tmp_path / "app.py").write_text(source, encoding="utf-8")
    session = manager.create_session(script="app.py", cwd=str(tmp_path), breakpoint_lines=[4], python_executable=sys.executable)
    stop = session.wait_for_stopped(timeout=15)
    frames = session.get_stack_trace(stop["thread_id"])["body"]["stackFrames"]
    caller = next(frame["id"] for frame in frames if frame["name"] == "run")
    # debugpy gives the local `caller` the same number as the frame it holds.
    listed = {v["name"]: v for v in session.get_variables(stop["frame_id"])["body"]["variables"]}
    assert listed["caller"]["variablesReference"] == caller
    local = next(scope["variablesReference"] for scope in session.get_scopes(caller)["body"]["scopes"] if scope["name"] == "Locals")
    session.set_variable(local, "n", "5")
    assert session.evaluate("n", caller) == "5"


def test_set_variable_accepts_the_stopped_frame_as_locals(manager, tmp_path) -> None:
    (tmp_path / "app.py").write_text("def run():\n    n = 42\n    print(n)\nrun()\n", encoding="utf-8")
    session = manager.create_session(script="app.py", cwd=str(tmp_path), breakpoint_lines=[3], python_executable=sys.executable)
    stop = session.wait_for_stopped(timeout=15)
    frame = stop["frame_id"]
    assert any(v["name"] == "n" for v in session.get_variables(frame)["body"]["variables"])
    with pytest.raises(RuntimeError, match="no variable"):
        session.set_variable(frame, "typo", "43")
    session.set_variable(frame, "n", "43")
    session.continue_execution(stop["thread_id"])
    assert session.wait_for_stopped(timeout=15) == {"status": "exited", "return_code": 0}
    assert _status_after_exit(session)["stdout"].strip() == "43"


def test_set_variable_checks_the_scope_and_evaluates_once(manager, tmp_path) -> None:
    (tmp_path / "app.py").write_text(
        "rate = 100\n"
        "def price(quantity):\n"
        "    rate = 3\n"
        "    values = [4, 5]\n"
        "    return quantity * rate, values\n"
        "print(price(5), rate)\n",
        encoding="utf-8",
    )
    session = manager.create_session(script="app.py", cwd=str(tmp_path), breakpoint_lines=[5], python_executable=sys.executable)
    stop = session.wait_for_stopped(timeout=15)
    frame = stop["frame_id"]
    scopes = {scope["name"]: scope["variablesReference"] for scope in session.get_scopes(frame)["body"]["scopes"]}
    local = scopes["Locals"]
    for text in ("1 +", "2) + (3", "no_such_name", "1 / 0", ""):
        with pytest.raises(RuntimeError, match="set_variable"):
            session.set_variable(local, "rate", text)
    with pytest.raises(RuntimeError, match="raet"):
        session.set_variable(local, "raet", "values.pop()")
    assert session.evaluate("rate", frame) == "3"
    variables = {v["name"]: v for v in session.get_variables(local)["body"]["variables"]}
    assert "raet" not in variables
    session.set_variable(local, "rate", "lambda: 99")
    assert session.set_variable(local, "rate", "3  # override")["body"]["value"] == "3"
    assert session.set_variable(local, "rate", "values.pop()")["body"]["value"] == "5"
    assert session.evaluate("values", frame) == "[4]"
    with pytest.raises(RuntimeError, match="set_variable"):
        session.set_variable(scopes["Globals"], "rate", "missing_value")
    with pytest.raises(RuntimeError, match="1 / 0") as error:
        session.set_variable(scopes["Globals"], "rate", "1 / 0")
    assert "walk_stack" not in str(error.value)
    assert session.evaluate("globals()['rate']", frame) == "100"
    assert session.set_variable(scopes["Globals"], "rate", "quantity + 1")["body"]["value"] == "6"
    assert session.evaluate("rate", frame) == "5"
    assert session.set_variable(variables["values"]["variablesReference"], "0", "9")["body"]["value"] == "9"
    session.continue_execution(stop["thread_id"])
    assert session.wait_for_stopped(timeout=15) == {"status": "exited", "return_code": 0}
    assert _status_after_exit(session)["stdout"].strip() == "(25, [9]) 6"


@pytest.mark.parametrize("bindings", ["__builtins__ = {}", "__builtins__, globals = {}, None", "__builtins__ = {'__import__': None}", "__builtins__ = 1"])
def test_shadowed_builtins_allow_assignment_and_jump(manager, tmp_path, bindings) -> None:
    (tmp_path / "app.py").write_text(
        f"def run():\n    {bindings}\n    n = 42\n    n += 1\n    print(n)\nrun()\n",
        encoding="utf-8",
    )
    session = manager.create_session(script="app.py", cwd=str(tmp_path), breakpoint_lines=[4], python_executable=sys.executable)
    stop = session.wait_for_stopped(timeout=15)
    scopes = session.get_scopes(stop["frame_id"])["body"]["scopes"]
    local = next(s["variablesReference"] for s in scopes if s["name"] == "Locals")
    assert session.set_variable(local, "n", "abs(-7)")["body"]["value"] == "7"
    target = session.goto_targets(5)["body"]["targets"][0]["id"]
    session.goto(stop["thread_id"], target)
    assert session.wait_for_stopped(timeout=5)["line"] == 5
    session.continue_execution(stop["thread_id"])
    assert session.wait_for_stopped(timeout=15) == {"status": "exited", "return_code": 0}
    assert _status_after_exit(session)["stdout"].strip() == "7"


def test_frame_with_empty_builtins_keeps_its_own_expression_namespace(manager, tmp_path) -> None:
    (tmp_path / "app.py").write_text(
        "from types import FunctionType\n"
        "def run():\n    n = 42\n    n += 1\n    return n\n"
        "print(FunctionType(run.__code__, {'__builtins__': {}})())\n",
        encoding="utf-8",
    )
    session = manager.create_session(script="app.py", cwd=str(tmp_path), breakpoint_lines=[4], python_executable=sys.executable)
    stop = session.wait_for_stopped(timeout=15)
    frame = stop["frame_id"]
    assert session.set_variable(frame, "n", "43")["body"]["value"] == "43"
    with pytest.raises(RuntimeError, match="set_variable"):
        session.set_variable(frame, "n", "abs(-7)")
    target = session.goto_targets(5)["body"]["targets"][0]["id"]
    session.goto(stop["thread_id"], target)
    assert session.wait_for_stopped(timeout=5)["line"] == 5
    session.continue_execution(stop["thread_id"])
    assert session.wait_for_stopped(timeout=15) == {"status": "exited", "return_code": 0}
    assert _status_after_exit(session)["stdout"].strip() == "43"


def test_set_variable_uses_real_bindings_without_rendering_other_variables(manager, tmp_path) -> None:
    (tmp_path / "app.py").write_text(
        "rate = 100\n"
        "def helper(): return 'old'\n"
        "class Report:\n"
        "    def __repr__(self):\n"
        "        print('rendered')\n"
        "        return '<report>'\n"
        "def price(callback):\n"
        "    alternate = {'rate': 1}\n"
        "    globals = lambda: alternate\n"
        "    __import__ = eval = None\n"
        "    report = Report()\n"
        "    rate = 3\n"
        "    class K: pass\n"
        "    return callback, rate, alternate, helper(), K\n"
        "print(price(abs), rate)\n",
        encoding="utf-8",
    )
    session = manager.create_session(script="app.py", cwd=str(tmp_path), breakpoint_lines=[14], python_executable=sys.executable)
    stop = session.wait_for_stopped(timeout=15)
    scopes = {s["name"]: s["variablesReference"] for s in session.get_scopes(stop["frame_id"])["body"]["scopes"]}
    local, module = scopes["Locals"], scopes["Globals"]
    session.set_variable(module, "rate", "rate + 3")
    session.set_variable(local, "callback", "None")
    session.set_variable(local, "K", "42")
    session.set_variable(module, "helper", "lambda: 'new'")
    session.continue_execution(stop["thread_id"])
    assert session.wait_for_stopped(timeout=15) == {"status": "exited", "return_code": 0}
    assert _status_after_exit(session)["stdout"].strip() == "(None, 3, {'rate': 1}, 'new', 42) 6"


def test_assigned_callbacks_see_later_global_changes(manager, tmp_path) -> None:
    (tmp_path / "app.py").write_text("rate = 2\njobs = []\nrate = 5\nprint([job() for job in jobs])\n", encoding="utf-8")
    session = manager.create_session(script="app.py", cwd=str(tmp_path), breakpoint_lines=[3], python_executable=sys.executable)
    stop = session.wait_for_stopped(timeout=15)
    scopes = session.get_scopes(stop["frame_id"])["body"]["scopes"]
    module = next(s["variablesReference"] for s in scopes if s["name"] == "Globals")
    session.set_variable(module, "jobs", "[lambda: rate]")
    session.continue_execution(stop["thread_id"])
    assert session.wait_for_stopped(timeout=15) == {"status": "exited", "return_code": 0}
    assert _status_after_exit(session)["stdout"].strip() == "[5]"


@pytest.mark.parametrize("setup", ["pass", "__builtins__ = {}"])
def test_global_assignment_returns_a_writable_reference(manager, tmp_path, setup) -> None:
    (tmp_path / "app.py").write_text(f"items = [1]\n{setup}\nprint(items)\n", encoding="utf-8")
    session = manager.create_session(script="app.py", cwd=str(tmp_path), breakpoint_lines=[3], python_executable=sys.executable)
    stop = session.wait_for_stopped(timeout=15)
    scopes = session.get_scopes(stop["frame_id"])["body"]["scopes"]
    module = next(s["variablesReference"] for s in scopes if s["name"] == "Globals")
    ref = session.set_variable(module, "items", "[3, 4]")["body"]["variablesReference"]
    session.get_variables(ref)
    assert session.set_variable(ref, "0", "7")["body"]["value"] == "7"
    session.continue_execution(stop["thread_id"])
    assert session.wait_for_stopped(timeout=15) == {"status": "exited", "return_code": 0}
    assert _status_after_exit(session)["stdout"].strip() == "[7, 4]"


def test_set_variable_accepts_a_debugpy_group_reference(manager, tmp_path) -> None:
    (tmp_path / "app.py").write_text("__version__ = 1\nprint(__version__)\n", encoding="utf-8")
    session = manager.create_session(script="app.py", cwd=str(tmp_path), breakpoint_lines=[2], python_executable=sys.executable)
    stop = session.wait_for_stopped(timeout=15)
    scopes = session.get_scopes(stop["frame_id"])["body"]["scopes"]
    module = next(s["variablesReference"] for s in scopes if s["name"] == "Globals")
    groups = session.get_variables(module)["body"]["variables"]
    special = next(v["variablesReference"] for v in groups if v["name"] == "special variables")
    assert session.set_variable(special, "__version__", "2")["body"]["value"] == "2"
    session.continue_execution(stop["thread_id"])
    assert session.wait_for_stopped(timeout=15) == {"status": "exited", "return_code": 0}
    assert _status_after_exit(session)["stdout"].strip() == "2"


@pytest.mark.parametrize(("action", "line", "refuse"), [("error", 6, True), ("error", 8, False), ("default", 6, False)])
def test_goto_preserves_the_pause_when_unbound_locals_would_raise(manager, tmp_path, action, line, refuse) -> None:
    (tmp_path / "app.py").write_text(
        "import warnings\n"
        f"warnings.simplefilter({action!r})\n"
        "original = list(warnings.filters)\n"
        "def total():\n"
        "    first = 1\n"
        "    second = 2\n"
        "    third = 3\n"
        "    return first + second + third\n"
        "print(total())\n"
        "assert original == warnings.filters\n",
        encoding="utf-8",
    )
    session = manager.create_session(script="app.py", cwd=str(tmp_path), breakpoint_lines=[line], python_executable=sys.executable)
    stop = session.wait_for_stopped(timeout=15)
    target = session.goto_targets(5)["body"]["targets"][0]["id"]
    if refuse:
        with pytest.raises(RuntimeError, match=r"RuntimeWarning.*unbound local"):
            session.goto(stop["thread_id"], target)
        assert session.get_status()["line"] == line
        assert session.evaluate("first", stop["frame_id"]) == "1"
    else:
        session.goto(stop["thread_id"], target)
        moved = session.wait_for_stopped(timeout=5)
        assert (moved["reason"], moved["line"]) == ("goto", 5)
    session.remove_breakpoints([line])
    session.continue_execution(stop["thread_id"])
    assert session.wait_for_stopped(timeout=15) == {"status": "exited", "return_code": 0}


@pytest.mark.parametrize(
    ("setup", "line"),
    [
        ("warnings.simplefilter('error')", 7),
        ("__import__ = None", 6),
        ("warnings.filterwarnings('error', category=RuntimeWarning, module='pydevd', lineno=1)", 6),
        ("warnings.simplefilter('error')\nwarnings.filterwarnings('ignore', category=RuntimeWarning, module='pydevd', lineno=assignment)", 6),
    ],
    ids=["same-name-and-line", "shadowed-import", "unrelated-error", "specific-ignore"],
)
def test_goto_allows_a_safe_jump(manager, tmp_path, setup, line) -> None:
    (tmp_path / "app.py").write_text(
        "import warnings, pydevd, inspect\n"
        "lines, start = inspect.getsourcelines(pydevd.PyDB.set_next_statement)\n"
        "assignment = next(i for i, text in enumerate(lines, start) if 'frame.f_lineno = ' in text)\n"
        "def unsafe():\n"
        "    a = 1\n"
        "    b = 2\n"
        "    return a + b\n"
        f"{setup}\n"
        "print(unsafe())\n",
        encoding="utf-8",
    )
    # At line 7 a walk by function name and line could select the probe's
    # own unsafe() frame. Line 6 still has an unassigned local.
    session = manager.create_session(script="app.py", cwd=str(tmp_path), breakpoint_lines=[line], python_executable=sys.executable)
    stop = session.wait_for_stopped(timeout=15)
    target = session.goto_targets(5)["body"]["targets"][0]["id"]
    session.goto(stop["thread_id"], target)
    assert session.wait_for_stopped(timeout=5)["line"] == 5


@pytest.mark.parametrize(
    ("body", "line"),
    [
        ("i = 3\nvalue = 1\nitems = [i for i in range(2)]\n", 5),
        ("class C:\n    i = 3\n    value = 1\n    items = [i for i in range(2)]\n", 6),
    ],
    ids=["module", "class"],
)
def test_goto_checks_hidden_comprehension_slots(manager, tmp_path, body, line) -> None:
    (tmp_path / "app.py").write_text("import warnings\nwarnings.simplefilter('error')\n" + body, encoding="utf-8")
    session = manager.create_session(script="app.py", cwd=str(tmp_path), breakpoint_lines=[line], python_executable=sys.executable)
    stop = session.wait_for_stopped(timeout=15)
    target = session.goto_targets(line - 1)["body"]["targets"][0]["id"]
    with pytest.raises(RuntimeError, match=r"RuntimeWarning.*unbound local"):
        session.goto(stop["thread_id"], target)
    assert session.get_status()["line"] == line
    session.continue_execution(stop["thread_id"])
    assert session.wait_for_stopped(timeout=15) == {"status": "exited", "return_code": 0}


def test_goto_allows_a_deleted_captured_parameter(manager, tmp_path) -> None:
    (tmp_path / "app.py").write_text(
        "import warnings\nwarnings.simplefilter('error')\n"
        "def run(i):\n    def inner(): return i\n    del i\n    value = 1\n    print(value)\nrun(3)\n",
        encoding="utf-8",
    )
    session = manager.create_session(script="app.py", cwd=str(tmp_path), breakpoint_lines=[7], python_executable=sys.executable)
    stop = session.wait_for_stopped(timeout=15)
    target = session.goto_targets(6)["body"]["targets"][0]["id"]
    session.goto(stop["thread_id"], target)
    assert session.wait_for_stopped(timeout=5)["line"] == 6


def test_goto_checks_the_warning_filter_active_inside_pytest(manager, tmp_path) -> None:
    test_file = tmp_path / "test_jump.py"
    test_file.write_text("def test_total():\n    first = 1\n    second = 2\n    assert first + second == 3\n", encoding="utf-8")
    session = manager.create_session(
        test_file=str(test_file),
        cwd=str(tmp_path),
        pytest_args=["-W", "error"],
        env={"PYTHON_CONTEXT_AWARE_WARNINGS": "1", "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1"},
        breakpoint_lines=[3],
        python_executable=sys.executable,
    )
    stop = session.wait_for_stopped(timeout=15)
    target = session.goto_targets(2)["body"]["targets"][0]["id"]
    with pytest.raises(RuntimeError, match="RuntimeWarning"):
        session.goto(stop["thread_id"], target)
    assert session.get_status()["line"] == 3
    session.continue_execution(stop["thread_id"])
    assert session.wait_for_stopped(timeout=15) == {"status": "exited", "return_code": 0}


def test_a_goto_is_reported_once_and_not_again_after_a_resume(manager, tmp_path) -> None:
    (tmp_path / "app.py").write_text("x = 1\nx += 10\nx += 100\nprint(x)\n", encoding="utf-8")
    session = manager.create_session(
        script="app.py",
        cwd=str(tmp_path),
        breakpoint_lines=[2, 4],
        runner=[],
        python_executable=sys.executable,
    )
    thread_id = session.wait_for_stopped(timeout=30)["thread_id"]
    target = session.goto_targets(3)["body"]["targets"][0]["id"]

    # The thread stays paused at the target, and the next wait says so.
    session.goto(thread_id, target)
    status = session.get_status()
    assert (status["status"], status["reason"], status["line"]) == ("stopped", "goto", 3)
    moved = session.wait_for_stopped(timeout=5)
    assert (moved["status"], moved["reason"], moved["line"]) == ("stopped", "goto", 3)

    # A second jump, this time not collected and followed at once by a
    # resume.  The next stop is the breakpoint, reported once.
    session.goto(thread_id, target)
    session.continue_execution(thread_id)
    at_print = session.wait_for_stopped(timeout=30)
    assert (at_print["status"], at_print["reason"], at_print["line"]) == ("stopped", "breakpoint", 4)
    assert session.wait_for_stopped(timeout=0.3) == {"status": "timeout"}
    # Line 2 was skipped.
    assert session.evaluate("x", at_print["frame_id"]) == "101"

    session.continue_execution(thread_id)
    assert session.wait_for_stopped(timeout=30) == {"status": "exited", "return_code": 0}


def _passes_that_stop(session: DebugSession, stop: dict[str, Any]) -> list[int]:
    """Continue until the program ends; return the value of `i` at every stop on the way."""
    passes: list[int] = []
    while True:
        session.continue_execution(stop["thread_id"])
        stop = session.wait_for_stopped(timeout=30)
        if stop["status"] != "stopped":
            assert stop == {"status": "exited", "return_code": 0}
            return passes
        passes.append(int(session.evaluate("i", stop["frame_id"])))


@pytest.mark.parametrize(
    ("hit_condition", "passes"),
    [
        ("3", [3]),
        (">= 10", [10, 11, 12]),
        ("% 4", [4, 8, 12]),
    ],
)
def test_a_hit_condition_selects_stops_by_hit_count(manager, tmp_path, hit_condition: str, passes: list[int]) -> None:
    (tmp_path / "app.py").write_text("total = 0\nfor i in range(1, 13):\n    total += i\nprint(total)\n", encoding="utf-8")
    session = manager.create_session(
        script="app.py",
        cwd=str(tmp_path),
        breakpoint_lines=[1],
        runner=[],
        python_executable=sys.executable,
    )
    stop = session.wait_for_stopped(timeout=30)
    session.add_breakpoints([3], options={3: {"hitCondition": hit_condition}})

    assert _passes_that_stop(session, stop) == passes


def test_a_hit_count_starts_again_when_the_breakpoints_of_the_file_change(manager, tmp_path) -> None:
    (tmp_path / "app.py").write_text("total = 0\nfor i in range(1, 13):\n    half = i / 2\n    total += i\nprint(total)\n", encoding="utf-8")
    session = manager.create_session(
        script="app.py",
        cwd=str(tmp_path),
        breakpoint_lines=[1],
        runner=[],
        python_executable=sys.executable,
    )
    stop = session.wait_for_stopped(timeout=30)
    # Line 3 stops in every pass.  Line 4 is to stop on its fifth hit.
    session.add_breakpoints([3, 4], options={4: {"hitCondition": "5"}})
    for expected_pass in (1, 2):
        session.continue_execution(stop["thread_id"])
        stop = session.wait_for_stopped(timeout=30)
        assert (stop["line"], session.evaluate("i", stop["frame_id"])) == (3, str(expected_pass))

    # Line 4 has been hit once, in the first pass.  Removing line 3 sends
    # the breakpoints of the file to debugpy again, and the count of line 4
    # starts over: its fifth hit from here is in pass 6, not in pass 5.
    session.remove_breakpoints([3])

    assert _passes_that_stop(session, stop) == [6]


@pytest.mark.parametrize("target", [{"script": "app.py"}, {"module": "app", "primary_file": "app.py"}])
def test_restore_raised_skips_debugger_metadata_scan(manager, tmp_path, isolated_state, target) -> None:
    project = tmp_path / "project"
    project.mkdir()
    script = project / "app.py"
    script.write_text("import threading, time\ntry: raise FileNotFoundError('from app')\nexcept FileNotFoundError: pass\n", encoding="utf-8")
    launch = {**target, "cwd": str(project), "python_executable": sys.executable}
    session = manager.create_session(**launch, breakpoint_lines=[2])
    assert session.wait_for_stopped(timeout=15)["line"] == 2
    session.set_exception_breakpoints(["raised"])
    session.save_breakpoint_config("raised")
    manager.terminate_session(session.session_id)

    review = BreakpointConfig(str(project), "raised").inspect()
    restored = manager.create_session(**launch, breakpoint_lines=[], breakpoint_config="raised", breakpoint_confirmation=review["confirmation"])
    stop = restored.wait_for_stopped(timeout=15)
    assert (stop["reason"], stop["file"], stop["line"]) == ("breakpoint", str(script), 2)
    restored.continue_execution(stop["thread_id"])
    stop = restored.wait_for_stopped(timeout=15)
    assert (stop["reason"], stop["exception_text"], stop["exception_description"]) == ("exception", "FileNotFoundError", "from app")


@pytest.mark.parametrize("target", [{"script": "app.py"}, {"module": "app", "primary_file": "app.py"}])
def test_restore_always_catches_first_line_without_line_breakpoints(manager, tmp_path, isolated_state, target) -> None:
    project = tmp_path / "project"
    project.mkdir()
    script = project / "app.py"
    script.write_text("try: raise FileNotFoundError('from app')\nexcept FileNotFoundError: pass\n", encoding="utf-8")
    launch = {**target, "cwd": str(project), "python_executable": sys.executable}
    session = manager.create_session(**launch, breakpoint_lines=[1])
    assert session.wait_for_stopped(timeout=15)["line"] == 1
    session.remove_breakpoints([1])
    session.set_exception_breakpoints([], {"FileNotFoundError": "always"})
    session.save_breakpoint_config("errors")
    manager.terminate_session(session.session_id)

    review = BreakpointConfig(str(project), "errors").inspect()
    restored = manager.create_session(**launch, breakpoint_lines=[], breakpoint_config="errors", breakpoint_confirmation=review["confirmation"])
    stop = restored.wait_for_stopped(timeout=15)
    assert (stop["reason"], stop["file"], stop["line"], stop["exception_description"]) == ("exception", str(script), 1, "from app")


def test_a_raised_exception_stops_in_every_function_it_reaches(manager, tmp_path) -> None:
    (tmp_path / "app.py").write_text(
        "def inner():\n"
        "    raise ValueError('no')\n"
        "\n"
        "\n"
        "def middle():\n"
        "    return inner()\n"
        "\n"
        "\n"
        "def outer():\n"
        "    try:\n"
        "        return middle()\n"
        "    except ValueError:\n"
        "        return 'caught'\n"
        "\n"
        "\n"
        "print(outer())\n",
        encoding="utf-8",
    )
    session = manager.create_session(
        script="app.py",
        cwd=str(tmp_path),
        breakpoint_lines=[16],
        runner=[],
        python_executable=sys.executable,
    )
    stop = session.wait_for_stopped(timeout=30)
    session.set_exception_breakpoints(["raised"])

    stops: list[tuple[str, str, int]] = []
    while True:
        session.continue_execution(stop["thread_id"])
        stop = session.wait_for_stopped(timeout=30)
        if stop["status"] != "stopped":
            break
        stops.append((stop["reason"], stop["function"], stop["line"]))

    # Where it is raised, then at the call in each caller, up to the one that handles it.
    assert stops == [("exception", "inner", 2), ("exception", "middle", 6), ("exception", "outer", 11)]
    assert stop == {"status": "exited", "return_code": 0}


TWO_CALLS = """\
def first(n):
    return n + 1
def second(n):
    return n + 2
n = 4
result = first(n) + second(n)
result = first(n) + second(n)
print(result)
"""


@pytest.mark.parametrize(
    ("name", "exception_types"),
    [("parse", {}), ("read_text", {}), ("describe_once", {"ZeroDivisionError": "always"})],
    ids=["parse", "read_text", "wrapper-name-with-always"],
)
def test_restore_function_breakpoint_skips_debugger_metadata_scan(manager, tmp_path, isolated_state, name, exception_types) -> None:
    project = tmp_path / "project"
    project.mkdir()
    script = project / "app.py"
    script.write_text(f"def {name}():\n    return 42\nprint({name}())\n", encoding="utf-8")
    saved = BreakpointConfig(str(project), "functions")
    saved.save({}, {}, [] if exception_types else None, function_names=[name], exception_types=exception_types)
    restored = manager.create_session(
        script="app.py",
        cwd=str(project),
        python_executable=sys.executable,
        breakpoint_lines=[],
        breakpoint_config="functions",
        breakpoint_confirmation=saved.inspect()["confirmation"],
    )
    stop = restored.wait_for_stopped(timeout=15)
    assert (stop["reason"], stop["file"], stop["function"]) == ("function breakpoint", str(script), name)


def test_function_breakpoints_replace_clear_and_restore(manager, tmp_path, isolated_state) -> None:
    project = tmp_path / "project"
    project.mkdir()
    (project / "app.py").write_text(TWO_CALLS, encoding="utf-8")
    launch = {"script": "app.py", "cwd": str(project), "python_executable": sys.executable}
    session = manager.create_session(**launch, breakpoint_lines=[6, 8])
    thread = session.wait_for_stopped(timeout=15)["thread_id"]
    session.set_function_breakpoints(["first"])
    answer = session.set_function_breakpoints(["second"])
    assert session.list_function_breakpoints() == answer
    assert answer["results"] == [{"name": "second", "verified": True, "breakpoint_id": ANY}]
    session.continue_execution(thread)
    stop = session.wait_for_stopped(timeout=15)
    for view in (stop, session.get_status()):
        assert (view["reason"], view["function"]) == ("function breakpoint", "second")
        if "hit_breakpoint_ids" in view:
            assert view["hit_breakpoint_ids"] == [answer["results"][0]["breakpoint_id"]]
    session.remove_breakpoints([6])
    session.save_breakpoint_config("functions")
    session.deselect_breakpoint_config()
    assert session.set_function_breakpoints([]) == {"results": []}
    session.continue_execution(thread)
    assert session.wait_for_stopped(timeout=15)["line"] == 8

    review = BreakpointConfig(str(project), "functions").inspect()
    assert review["function_names"] == ["second"]
    restored = manager.create_session(**launch, breakpoint_lines=[], breakpoint_config="functions", breakpoint_confirmation=review["confirmation"])
    assert restored.wait_for_stopped(timeout=15)["function"] == "second"
    bindings = restored.list_function_breakpoints()["results"]
    restored.set_function_breakpoints([])
    assert restored.startup_breakpoints()["function_results"] == bindings
    assert BreakpointConfig(str(project), "functions").inspect()["function_names"] == []


def test_step_into_the_second_call(manager, tmp_path) -> None:
    (tmp_path / "app.py").write_text(TWO_CALLS, encoding="utf-8")
    session = manager.create_session(script="app.py", cwd=str(tmp_path), breakpoint_lines=[6], python_executable=sys.executable)
    stop = session.wait_for_stopped(timeout=15)
    thread = stop["thread_id"]
    targets = session.get_step_in_targets(stop["frame_id"])["body"]["targets"]
    second = next(t["id"] for t in targets if t["label"] == "second(n)")
    with pytest.raises(RuntimeError, match="expired target_id"):
        session.step_in(thread, max(t["id"] for t in targets) + 1)
    assert session.get_status()["line"] == 6
    session.step_in(thread, second)
    stepped = session.wait_for_stopped(timeout=15)
    assert (stepped["reason"], stepped["function"]) == ("step", "second")
    with pytest.raises(RuntimeError, match="expired target_id"):
        session.step_in(thread, second)


@pytest.mark.parametrize("parent_import", [False, True])
def test_exception_selection_during_partial_import(manager, tmp_path, parent_import) -> None:
    # A pause here still holds the import lock for errors or its parent.
    module = "errors"
    source = "errors.py"
    definition = "class BadInput(Exception): pass\n"
    if parent_import:
        package = tmp_path / "pkg"
        package.mkdir()
        (package / "errors.py").write_text(definition, encoding="utf-8")
        module = "pkg.errors"
        source = "pkg/__init__.py"
        definition = "from . import errors\n"
    (tmp_path / source).write_text(definition + "print('loading')\n", encoding="utf-8")
    (tmp_path / "app.py").write_text(
        f"import {module}\nprint('loaded')\ntry: raise {module}.BadInput()\nexcept {module}.BadInput: pass\n",
        encoding="utf-8",
    )
    session = manager.create_session(script="app.py", primary_file=source, cwd=str(tmp_path), python_executable=sys.executable, breakpoint_lines=[2])
    first = session.wait_for_stopped(timeout=15)
    session.add_breakpoints([2], file="app.py")
    selection = {f"{module}.BadInput": "always"}
    with pytest.raises(ValueError, match="import"):
        session.set_exception_breakpoints([], selection)
    assert session.get_status()["frame_id"] == first["frame_id"]
    session.continue_execution(first["thread_id"])
    loaded = session.wait_for_stopped(timeout=15)
    assert loaded["line"] == 2
    session.set_exception_breakpoints([], selection)
    session.continue_execution(loaded["thread_id"])
    stop = session.wait_for_stopped(timeout=15)
    assert (stop["reason"], stop["line"]) == ("exception", 3)


def test_select_a_nested_exception_by_its_module_level_alias(manager, tmp_path) -> None:
    (tmp_path / "models.py").write_text(
        "class Model:\n    class DoesNotExist(Exception): pass\nMissing = Model.DoesNotExist\n",
        encoding="utf-8",
    )
    (tmp_path / "app.py").write_text(
        "import models\ntry: raise models.Model.DoesNotExist()\nexcept models.Missing: pass\n",
        encoding="utf-8",
    )
    session = manager.create_session(script="app.py", cwd=str(tmp_path), breakpoint_lines=[2], python_executable=sys.executable)
    first = session.wait_for_stopped(timeout=15)
    with pytest.raises(ValueError, match="module-level alias"):
        session.set_exception_breakpoints([], {"models.Model.DoesNotExist": "always"})
    session.set_exception_breakpoints([], {"models.Missing": "always"})
    session.continue_execution(first["thread_id"])
    stop = session.wait_for_stopped(timeout=15)
    assert (stop["reason"], stop["line"]) == ("exception", 2)


def test_invalid_exception_types_preserve_the_pause_and_previous_selection(manager, tmp_path) -> None:
    package = tmp_path / "pkg"
    package.mkdir()
    (package / "__init__.py").write_text("from . import errors\nerrors = None\n", encoding="utf-8")
    (package / "errors.py").write_text("class LocalError(Exception): pass\n", encoding="utf-8")
    (tmp_path / "app.py").write_text(
        "import json, pkg\n"
        "class SelectedError(Exception): pass\n"
        "n = 1\n"
        "try: raise SelectedError()\n"
        "except SelectedError: pass\n"
        "print(n)\n",
        encoding="utf-8",
    )
    session = manager.create_session(script="app.py", cwd=str(tmp_path), breakpoint_lines=[3, 6], python_executable=sys.executable)
    first = session.wait_for_stopped(timeout=15)
    session.set_exception_breakpoints([], {"__main__.SelectedError": "always"})
    for name in ("__main__.SelectedEror", "json.NoSuchError", "json.dumps", "json.JSONDecoder", "missing_module.Error", "pkg.errors.LocalError"):
        with pytest.raises(ValueError, match="exception"):
            session.set_exception_breakpoints([], {"KeyError": "always", name: "always"})
        assert session.get_status()["line"] == 3
    session.continue_execution(first["thread_id"])
    assert session.wait_for_stopped(timeout=15)["line"] == 4
    session.continue_execution(first["thread_id"])
    assert session.wait_for_stopped(timeout=15)["line"] == 6


def test_exception_types_select_change_clear_and_restore(manager, tmp_path, isolated_state) -> None:
    project = tmp_path / "project"
    project.mkdir()
    (project / "app.py").write_text(
        "class SelectedError(Exception): pass\n"
        "n = 1\n"
        "try: raise ValueError('ignored')\n"
        "except ValueError: pass\n"
        "try: raise KeyError('first')\n"
        "except KeyError: pass\n"
        "try: raise SelectedError('second')\n"
        "except SelectedError: pass\n"
        "try: raise SelectedError('ignored too')\n"
        "except SelectedError: pass\n"
        "print(n)\n",
        encoding="utf-8",
    )
    launch = {"script": "app.py", "cwd": str(project), "python_executable": sys.executable}
    session = manager.create_session(**launch, breakpoint_lines=[2, 11])
    thread = session.wait_for_stopped(timeout=15)["thread_id"]
    session.set_exception_breakpoints([], {"builtins.KeyError": "always"})
    session.remove_breakpoints([2])
    session.save_breakpoint_config("errors")
    session.deselect_breakpoint_config()
    session.continue_execution(thread)
    stop = session.wait_for_stopped(timeout=15)
    assert (stop["line"], stop["exception_text"]) == (5, "KeyError")
    session.set_exception_breakpoints([], {"__main__.SelectedError": "always"})
    session.continue_execution(thread)
    assert session.wait_for_stopped(timeout=15)["line"] == 7
    session.set_exception_breakpoints([])
    session.continue_execution(thread)
    assert session.wait_for_stopped(timeout=15)["line"] == 11

    review = BreakpointConfig(str(project), "errors").inspect()
    assert review["exception_types"] == {"builtins.KeyError": "always"}
    restored = manager.create_session(**launch, breakpoint_lines=[], breakpoint_config="errors", breakpoint_confirmation=review["confirmation"])
    stop = restored.wait_for_stopped(timeout=15)
    assert (stop["line"], stop["exception_text"]) == (5, "KeyError")


def test_stack_pages_reach_older_frames_without_changing_the_stop(manager, tmp_path) -> None:
    (tmp_path / "app.py").write_text(DEEP_STACK.replace("walk(25,", "walk(35,"), encoding="utf-8")
    session = manager.create_session(script="app.py", cwd=str(tmp_path), breakpoint_lines=[3, 9], python_executable=sys.executable)
    stop = session.wait_for_stopped(timeout=15)
    thread = stop["thread_id"]
    first = session.get_stack_trace(thread)["body"]
    last = session.get_stack_trace(thread, start_frame=20)["body"]
    frames = first["stackFrames"] + last["stackFrames"]
    assert len(first["stackFrames"]) == 20
    assert len(frames) == first["totalFrames"] == last["totalFrames"] == 38
    assert len({frame["id"] for frame in frames}) == len(frames)
    assert frames == session.get_stack_trace(thread, frame_count=50)["body"]["stackFrames"]
    assert session.get_stack_trace(thread, start_frame=len(frames))["body"]["stackFrames"] == []
    assert session.get_stack_trace(thread, start_frame=99, frame_count=1)["body"]["stackFrames"] == []
    older = last["stackFrames"][0]["id"]
    scopes = session.get_scopes(older)["body"]["scopes"]
    local = next(scope["variablesReference"] for scope in scopes if scope["name"] == "Locals")
    variables = session.get_variables(local)["body"]["variables"]
    assert next(v["value"] for v in variables if v["name"] == "depth") == "20"
    assert session.evaluate_expression("depth", older)["result"] == "20"
    assert session.get_status()["frame_id"] == stop["frame_id"]
    assert session.evaluate_expression("depth", stop["frame_id"])["result"] == "0"
    session.continue_execution(thread)
    assert session.wait_for_stopped(timeout=15)["line"] == 9
    with pytest.raises(RuntimeError, match="expired frame_id"):
        session.get_scopes(older)
