"""Walk the ten-station demo in one debug session, through a real server.

Each of the other tests covers one mechanism.  This one follows the
instructions at the top of `src/py_debug_mcp/demo/test_debugger_demo.py`
from the first station to the last: one server process, one MCP client
over the transport that an agent uses, one debug session, and every tool
the server offers.  It shows whether the mechanisms still hold together
over a long session, and it keeps the demo instructions true.  No model
is involved.
"""

import asyncio
import json
import os
import sys
import time
from datetime import timedelta
from pathlib import Path
from typing import Any, TYPE_CHECKING
from unittest.mock import ANY

import pytest
from mcp import ClientSession
from mcp.client.sse import sse_client

from py_debug_mcp.demo import demo_helpers
from tests.bp_markers import resolve_markers
from tests.server_process import running_server


if TYPE_CHECKING:
    import subprocess
    from collections.abc import Iterator

HELPERS_FILE = Path(demo_helpers.__file__).resolve()
TEST_FILE = HELPERS_FILE.with_name("test_debugger_demo.py")
HELPERS = str(HELPERS_FILE)
TEST = str(TEST_FILE)
PROJECT = str(TEST_FILE.parent)
TEST_FUNCTION = "test_debugger_full_exercise"

STATIONS = [f"STATION_{number}" for number in range(1, 11)]

# Limits that only a hang reaches.
WALK_TIMEOUT = 180.0
CALL_TIMEOUT = timedelta(seconds=60)
STOP_TIMEOUT = 30.0
EXIT_STATUS_TIMEOUT = 15.0

# The walk runs pytest inside a pytest run, and the environment of the
# outer run reaches the server and, through it, the program under debug.
# With these values the demo could not be walked: the first deselects its
# test, so that the program ends before the first station, and the second
# makes an error of the warning that Python gives for the jump of station
# 9, which ends the program there.  The server of the walk is started
# with them, and the session of the walk clears them, so that every walk
# shows that the session does not depend on what the outer run was given.
OUTER_ENVIRONMENT = {
    "PYTEST_ADDOPTS": "-k no_test_has_this_name",
    "PYTHONWARNINGS": "error:assigning None:RuntimeWarning",
}

# A breakpoint condition that takes half a second and is never true.  The
# loop of the demo is over in an instant; with this on its line the program
# runs for ten seconds without stopping, which is what `pause` needs.
SLOW_CONDITION = "__import__('time').sleep(0.5)"


def _stop(reason: str, file: str, line: int, function: str) -> tuple[Any, ...]:
    return ("stopped", reason, file, line, function)


def _where(stop: dict[str, Any]) -> tuple[Any, ...]:
    """What a `wait_for_stopped` answer says about the position, in the form of `_stop`."""
    file = stop.get("file")
    return (stop["status"], stop.get("reason"), os.path.realpath(file) if file else None, stop.get("line"), stop.get("function"))


def _function(stop: dict[str, Any]) -> tuple[Any, ...]:
    """`_where` without the line, for a stop whose line the walk does not pin."""
    status, reason, file, _, function = _where(stop)
    return (status, reason, file, function)


def _functions(frames: list[dict[str, Any]], count: int) -> list[tuple[str, str]]:
    """Name and file of the top *count* frames of a stack trace."""
    return [(frame["name"], os.path.realpath(frame["source"]["path"])) for frame in frames[:count]]


def _values(variables: dict[str, dict[str, Any]], *names: str) -> dict[str, str]:
    return {name: variables[name]["value"] for name in names}


class Debugger:
    """An MCP client for one debug session, with the bookkeeping the walk needs."""

    def __init__(self, client: ClientSession) -> None:
        self._client = client
        self.session_id: str | None = None
        self.used: set[str] = set()
        self.stop: dict[str, Any] = {}

    async def _request(self, tool: str, arguments: dict[str, Any]) -> tuple[bool, str]:
        if self.session_id is not None:
            arguments = {"session_id": self.session_id, **arguments}
        self.used.add(tool)
        result = await self._client.call_tool(tool, arguments, read_timeout_seconds=CALL_TIMEOUT)
        return result.isError, getattr(result.content[0], "text", "")

    async def answer(self, tool: str, **arguments: Any) -> dict[str, Any]:
        """Call *tool*, which has to succeed, and return its whole answer."""
        failed, text = await self._request(tool, arguments)
        assert not failed, f"{tool} failed: {text}"
        answer = json.loads(text)
        assert answer["ok"] is True, f"{tool}: {text}"
        return answer

    async def call(self, tool: str, **arguments: Any) -> dict[str, Any]:
        """Call *tool*, which has to succeed, and return the `data` of its answer."""
        return (await self.answer(tool, **arguments))["data"]

    async def error(self, tool: str, **arguments: Any) -> str:
        """Call *tool*, which has to fail, and return the error text."""
        failed, text = await self._request(tool, arguments)
        assert failed, f"{tool} did not fail: {text}"
        return text

    async def wait(self) -> dict[str, Any]:
        self.stop = await self.call("wait_for_stopped", timeout=STOP_TIMEOUT)
        return self.stop

    async def resume(self, tool: str = "continue_execution", **options: Any) -> dict[str, Any]:
        """Set the paused program running with *tool* and return what happens next."""
        assert await self.answer(tool, thread_id=self.stop["thread_id"], **options) == {"ok": True}
        return await self.wait()

    async def evaluate(self, expression: str) -> str:
        """Evaluate *expression* in the frame of the current stop."""
        return (await self.call("evaluate_expression", expression=expression, frame_id=self.stop["frame_id"]))["result"]

    async def variables(self, reference: int) -> dict[str, dict[str, Any]]:
        """Return the variables behind *reference*, by name."""
        listed = await self.call("get_variables", variables_reference=reference)
        return {variable["name"]: variable for variable in listed["body"]["variables"]}

    async def local_variables(self) -> tuple[int, dict[str, dict[str, Any]]]:
        """Return the reference of the Locals scope of the current stop, and its variables by name."""
        scopes = (await self.call("get_scopes", frame_id=self.stop["frame_id"]))["body"]["scopes"]
        reference = next(scope["variablesReference"] for scope in scopes if scope["name"] == "Locals")
        return reference, await self.variables(reference)

    async def frames(self) -> list[dict[str, Any]]:
        return (await self.call("get_stack_trace", thread_id=self.stop["thread_id"]))["body"]["stackFrames"]

    async def status_after_exit(self, last_output: str) -> dict[str, Any]:
        """Return the status once the program has ended and *last_output* is in what it printed.

        The server reads the program's output in a thread of its own, and
        the end of the program does not end that reading.  The status can
        therefore lack the last lines for a moment, while it already has
        the first ones.  After `EXIT_STATUS_TIMEOUT` seconds the status is
        returned as it is.
        """
        deadline = time.monotonic() + EXIT_STATUS_TIMEOUT
        status = await self.call("get_status")
        while time.monotonic() < deadline and (status["alive"] or last_output not in status.get("stdout", "")):
            await asyncio.sleep(0.1)
            status = await self.call("get_status")
        return status


@pytest.fixture
def server(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, isolated_state: None) -> Iterator[tuple[subprocess.Popen[bytes], int]]:
    """A real server, started with `OUTER_ENVIRONMENT`."""
    for name, value in OUTER_ENVIRONMENT.items():
        monkeypatch.setenv(name, value)
    with running_server(tmp_path) as started:
        yield started


@pytest.mark.asyncio
async def test_the_ten_stations_in_one_session(server: tuple[subprocess.Popen[bytes], int], tmp_path: Path) -> None:
    _, port = server
    at = resolve_markers(TEST_FILE, [*STATIONS, "STATION_3_CALL", "COND_LOOP"])
    in_helpers = resolve_markers(HELPERS_FILE, ["STEP_IN_TARGET", "STACK_DEPTH", "RISKY_RAISE"])
    station_lines = [at[label] for label in STATIONS]
    call_line, loop_line = at["STATION_3_CALL"], at["COND_LOOP"]
    step_target, stack_depth = in_helpers["STEP_IN_TARGET"], in_helpers["STACK_DEPTH"]
    # The breakpoints of the test file from station 3 on, apart from the loop line of station 6.
    test_lines = sorted([*station_lines, call_line])

    def verified(file: str, lines: list[int]) -> list[dict[str, Any]]:
        return [{"file": file, "line": line, "verified": True, "bound_line": line, "breakpoint_id": ANY} for line in lines]

    # The answer to each `add_breakpoints` call of station 6.  Each sets the
    # loop line again with another option, and debugpy answers for every line of the file.
    with_loop = sorted([*test_lines, loop_line])
    loop_set = {"breakpoints": {TEST: with_loop, HELPERS: sorted([step_target, stack_depth])}, "results": verified(TEST, with_loop)}

    async with (
        asyncio.timeout(WALK_TIMEOUT),
        sse_client(f"http://127.0.0.1:{port}/sse") as (read, write),
        ClientSession(read, write) as client,
    ):
        await client.initialize()
        tools = {tool.name for tool in (await client.list_tools()).tools}
        debugger = Debugger(client)

        assert await debugger.answer("health_check") == {"ok": True, "status": "running"}

        environment = await debugger.call("check_environment", cwd=PROJECT, runner=[], python_executable=sys.executable)
        assert environment["python_executable"] == sys.executable
        assert environment["debugpy_version"]
        assert environment["temporary"] is False

        # The demo is a pytest file.  pytest rewrites its `assert` statements
        # when it imports the file; the breakpoints are verified all the same.
        # This run is inside the test run of the repository.  It must not
        # write to its pytest cache, and it must not take its options or its
        # settings: the demo file is in the repository, so pytest would read
        # `pyproject.toml` for it, whatever the working directory is.  Its own
        # settings ask for a report file, which shows at the end that pytest
        # read them. Keep the report outside the demo source directory.
        own_settings = tmp_path / "pytest.ini"
        result_file = tmp_path / "result.xml"
        own_settings.write_text(f'[pytest]\naddopts = --junit-xml="{result_file.as_posix()}"\n', encoding="utf-8")
        created = await debugger.answer(
            "create_session",
            module="pytest",
            primary_file=TEST,
            args=[TEST, "-p", "no:cacheprovider", "-c", str(own_settings)],
            env=dict.fromkeys(OUTER_ENVIRONMENT, ""),
            cwd=PROJECT,
            runner=[],
            python_executable=sys.executable,
            breakpoint_lines=station_lines,
        )
        [summary] = (await debugger.call("list_sessions"))["sessions"]
        assert summary["session_id"] == created["session_id"]
        assert summary["module"] == "pytest"
        assert summary["primary_file"] == TEST
        debugger.session_id = summary["session_id"]
        assert created["data"] == {"breakpoints": {TEST: station_lines}, "results": verified(TEST, station_lines)}

        # Station 1: data types, expressions, and a variable changed from outside.
        stop = await debugger.wait()
        if stop["status"] != "stopped":
            # pytest ends its report with a line that says how long the run took.
            pytest.fail(f"the demo did not reach station 1: {stop}\n{(await debugger.status_after_exit(' in ')).get('stdout')}")
        expected = {
            "status": "stopped",
            "reason": "breakpoint",
            "thread_id": stop["thread_id"],
            "frame_id": stop["frame_id"],
            "primary_frame_id": stop["frame_id"],
            "file": stop["file"],
            "line": at["STATION_1"],
            "function": TEST_FUNCTION,
        }
        if "hit_breakpoint_ids" in stop:
            expected["hit_breakpoint_ids"] = [created["data"]["results"][0]["breakpoint_id"]]
        assert stop == expected
        assert _where(stop) == _stop("breakpoint", TEST, at["STATION_1"], TEST_FUNCTION)
        thread_id = stop["thread_id"]
        threads = (await debugger.call("get_threads"))["body"]["threads"]
        assert thread_id in [thread["id"] for thread in threads]
        top = (await debugger.frames())[0]
        assert (top["id"], top["name"], top["line"]) == (stop["frame_id"], TEST_FUNCTION, at["STATION_1"])
        local_scope, variables = await debugger.local_variables()
        assert _values(variables, "user_name", "user_age", "is_active", "balance", "tags") == {
            "user_name": "'Alice'",
            "user_age": "30",
            "is_active": "True",
            "balance": "1500.5",
            "tags": "['python', 'testing', 'debugging']",
        }
        assert await debugger.evaluate("user_age + 5") == "35"
        assert await debugger.evaluate("balance * 2") == "3001.0"
        assert await debugger.evaluate("len(tags)") == "3"
        # An expression that fails is answered with an error text, not with a failed call.
        assert (await debugger.evaluate("no_such_name")).startswith("<error:")
        changed = await debugger.call("set_variable", variables_reference=local_scope, name="user_age", value="25")
        assert changed["body"]["value"] == "25"
        assert await debugger.evaluate("user_age") == "25"
        assert (await debugger.call("get_page_state", frame_id=stop["primary_frame_id"]))["available"] is False

        # Station 2: an object, its attributes, and a call with a side effect.
        assert _where(await debugger.resume()) == _stop("breakpoint", TEST, at["STATION_2"], TEST_FUNCTION)
        _, variables = await debugger.local_variables()
        assert variables["profile"]["type"] == "UserProfile"
        attributes = await debugger.variables(variables["profile"]["variablesReference"])
        # The profile was built from `user_age` after station 1 changed it.
        assert _values(attributes, "name", "age", "role", "scores") == {
            "name": "'Alice'",
            "age": "25",
            "role": "'senior'",
            "scores": "[85, 92, 78, 95, 88]",
        }
        assert attributes["_internal_id"]["value"].isdigit()
        assert await debugger.evaluate("profile.average_score()") == "87.6"
        assert await debugger.evaluate("profile.promote()") == "'lead'"
        assert await debugger.evaluate("profile.role") == "'lead'"

        # Station 3: step into a function of another file and out again,
        # then stop in that file at a breakpoint.
        added = await debugger.call("add_breakpoints", lines=[call_line])
        assert added == {"breakpoints": {TEST: test_lines}, "results": verified(TEST, test_lines)}
        assert _where(await debugger.resume()) == _stop("breakpoint", TEST, call_line, TEST_FUNCTION)
        calls = (await debugger.call("get_step_in_targets", frame_id=debugger.stop["frame_id"]))["body"]["targets"]
        target = next(call for call in calls if call["label"] == "calculate_score(50, 2.5)")
        stop = await debugger.resume("step_in", target_id=target["id"])
        assert _where(stop) == _stop("step", HELPERS, step_target, "calculate_score")
        # `frame_id` is the helper's frame; `primary_frame_id` stays with the test function.
        assert stop["primary_frame_id"] != stop["frame_id"]
        assert [await debugger.evaluate(name) for name in ("base", "multiplier", "bonus")] == ["50", "2.5", "0"]
        assert (await debugger.evaluate("intermediate")).startswith("<error:")
        stop = await debugger.resume("step_over")
        assert _function(stop) == ("stopped", "step", HELPERS, "calculate_score")
        assert stop["line"] > step_target
        assert await debugger.evaluate("intermediate") == "125.0"
        assert _where(await debugger.resume("step_out")) == _stop("step", TEST, call_line, TEST_FUNCTION)

        added = await debugger.call("add_breakpoints", file=HELPERS, lines=[step_target])
        both_files = {TEST: test_lines, HELPERS: [step_target]}
        assert added == {"breakpoints": both_files, "results": verified(HELPERS, [step_target])}
        assert await debugger.call("list_breakpoints") == {"breakpoints": both_files}
        # The first call has returned; this is the second one.
        assert _where(await debugger.resume()) == _stop("breakpoint", HELPERS, step_target, "calculate_score")
        assert await debugger.evaluate("base") == "30"
        assert _where(await debugger.resume()) == _stop("breakpoint", TEST, at["STATION_3"], TEST_FUNCTION)
        assert [await debugger.evaluate(name) for name in ("score_a", "score_b", "combined_score")] == ["125.0", "64.0", "189.0"]

        # Station 4: a stack three frames deep that spans both files.
        functions = await debugger.call("set_function_breakpoints", names=["build_summary"])
        assert functions == await debugger.call("list_function_breakpoints")
        assert functions["results"][0]["verified"]
        assert _function(await debugger.resume()) == ("stopped", "function breakpoint", HELPERS, "build_summary")
        assert await debugger.call("set_function_breakpoints", names=[]) == {"results": []}
        added = await debugger.call("add_breakpoints", file=HELPERS, lines=[stack_depth])
        assert added["results"] == verified(HELPERS, sorted([step_target, stack_depth]))
        stop = await debugger.resume()
        assert _where(stop) == _stop("breakpoint", HELPERS, stack_depth, "_validate_summary")
        frames = await debugger.frames()
        page = await debugger.call("get_stack_trace", thread_id=thread_id, start_frame=1, frame_count=2)
        assert page["body"]["stackFrames"] == frames[1:3]
        assert _functions(frames, 3) == [
            ("_validate_summary", HELPERS),
            ("build_summary", HELPERS),
            (TEST_FUNCTION, TEST),
        ]
        assert stop["primary_frame_id"] == frames[2]["id"]
        assert [await debugger.evaluate(name) for name in ("total", "count")] == ["50", "3"]
        assert float(await debugger.evaluate("average")) == pytest.approx(50 / 3)
        assert _where(await debugger.resume()) == _stop("breakpoint", TEST, at["STATION_4"], TEST_FUNCTION)
        assert await debugger.evaluate("summary['valid']") == "True"

        # Station 5: drill into nested structures.
        assert _where(await debugger.resume()) == _stop("breakpoint", TEST, at["STATION_5"], TEST_FUNCTION)
        _, variables = await debugger.local_variables()
        users = await debugger.variables(variables["users"]["variablesReference"])
        first_user = await debugger.variables(users["0"]["variablesReference"])
        assert first_user["'age'"]["value"] == "25"
        nested_profile = await debugger.variables(first_user["'profile'"]["variablesReference"])
        assert nested_profile["role"]["value"] == "'lead'"
        assert await debugger.evaluate("processed_data['total_balance']") == "1500.5"
        assert await debugger.evaluate("users[0]['tags']") == "['python', 'testing', 'debugging']"

        # Station 6: the loop.  First `pause`, while the program runs.
        loop_key = str(loop_line)
        assert await debugger.call("add_breakpoints", lines=[loop_line], conditions={loop_key: SLOW_CONDITION}) == loop_set
        assert await debugger.answer("continue_execution", thread_id=thread_id) == {"ok": True}
        assert await debugger.call("wait_for_stopped", timeout=0) == {"status": "timeout"}
        assert await debugger.answer("pause", thread_id=thread_id) == {"ok": True}
        stop = await debugger.wait()
        assert _function(stop) == ("stopped", "pause", TEST, TEST_FUNCTION)
        assert 1 <= int(await debugger.evaluate("i")) < 10

        # A condition.  Options given for a line replace the options it had.
        assert await debugger.call("add_breakpoints", lines=[loop_line], conditions={loop_key: "i == 10"}) == loop_set
        assert _where(await debugger.resume()) == _stop("breakpoint", TEST, loop_line, TEST_FUNCTION)
        # The stop is before the marked line has run, so the tenth value is not in the list yet.
        assert [await debugger.evaluate(expression) for expression in ("i", "counter", "len(iteration_results)")] == ["10", "10", "9"]

        # A hit condition.  The count starts when the breakpoint is set, so the fifth hit is the fifteenth pass.
        assert await debugger.call("add_breakpoints", lines=[loop_line], hit_conditions={loop_key: "5"}) == loop_set
        assert _where(await debugger.resume()) == _stop("breakpoint", TEST, loop_line, TEST_FUNCTION)
        assert await debugger.evaluate("i") == "15"

        # A logpoint.  It reports and does not stop, so the next stop is after the loop.
        assert await debugger.call("add_breakpoints", lines=[loop_line], log_messages={loop_key: "iteration i={i} sum={final_sum}"}) == loop_set
        assert _where(await debugger.resume()) == _stop("breakpoint", TEST, at["STATION_6"], TEST_FUNCTION)
        assert [await debugger.evaluate(expression) for expression in ("counter", "len(iteration_results)", "final_sum")] == ["20", "20", "210"]
        status = await debugger.call("get_status")
        assert status["alive"] is True
        logged = [line for line in status["debugger_output"].splitlines() if line.startswith("iteration")]
        assert logged == [f"iteration i={i} sum={sum(range(1, i))}" for i in range(16, 21)]
        removed = await debugger.call("remove_breakpoints", lines=[loop_line])
        assert removed == {"breakpoints": {TEST: test_lines, HELPERS: sorted([step_target, stack_depth])}, "results": verified(TEST, test_lines)}

        # Station 7: exceptions that the caller catches.  The watches are for
        # station 8; until their names exist, each value is an error text.
        assert await debugger.call("add_watch", expression="result") == {"watches": ["result"]}
        assert await debugger.call("add_watch", expression="message") == {"watches": ["result", "message"]}
        assert await debugger.call("list_watches") == {"watches": ["result", "message"]}
        await debugger.call("set_exception_breakpoints", filters=["raised"])
        # An exception stops the program where it is raised, and again in the
        # caller that it reaches.  Zero comes before the negative value.
        stop = await debugger.resume()
        assert _function(stop) == ("stopped", "exception", HELPERS, "risky_operation")
        assert stop["exception_text"].endswith("CustomError")
        assert stop["exception_description"] == "Zero value triggers custom error"
        info = (await debugger.call("get_exception_info", thread_id=stop["thread_id"]))["body"]
        assert info["exceptionId"].endswith("CustomError")
        assert info["breakMode"] == "always"
        assert "risky_operation" in info["details"]["stackTrace"]
        assert await debugger.evaluate("value") == "0"
        # The exception is not among the local variables.  The debugger has it
        # under a name of its own, as type, value and traceback.
        assert await debugger.evaluate("__exception__[1]") == "CustomError('Zero value triggers custom error')"
        assert [watch["expression"] for watch in stop["watches"]] == ["result", "message"]
        assert all(watch["result"].startswith("<error:") and "NameError" in watch["result"] for watch in stop["watches"])
        frames = await debugger.frames()
        assert _functions(frames, 2) == [("risky_operation", HELPERS), (TEST_FUNCTION, TEST)]
        stop = await debugger.resume()
        assert _function(stop) == ("stopped", "exception", TEST, TEST_FUNCTION)
        assert await debugger.evaluate("test_value") == "0"
        assert await debugger.evaluate("__exception__[1]") == "CustomError('Zero value triggers custom error')"
        await debugger.call("set_exception_breakpoints", filters=[], exception_types={"ValueError": "always"})
        stop = await debugger.resume()
        assert _where(stop) == _stop("exception", HELPERS, in_helpers["RISKY_RAISE"], "risky_operation")
        assert (stop["exception_text"], stop["exception_description"]) == ("ValueError", "Negative value not allowed: -3")
        assert await debugger.evaluate("value") == "-3"
        assert await debugger.evaluate("__exception__[1]") == "ValueError('Negative value not allowed: -3')"
        stop = await debugger.resume()
        assert _function(stop) == ("stopped", "exception", TEST, TEST_FUNCTION)
        assert await debugger.evaluate("test_value") == "-3"
        await debugger.call("set_exception_breakpoints", filters=[])
        stop = await debugger.resume()
        assert _where(stop) == _stop("breakpoint", TEST, at["STATION_7"], TEST_FUNCTION)
        assert "exception_text" not in stop
        assert "exception_description" not in stop
        assert await debugger.evaluate("[entry['error'] is not None for entry in error_log]") == "[False, True, True, False]"

        # Station 8: watch values arrive with the stop.
        stop = await debugger.resume()
        assert _where(stop) == _stop("breakpoint", TEST, at["STATION_8"], TEST_FUNCTION)
        watched = [
            {"expression": "result", "result": "150"},
            {"expression": "message", "result": "'Result 150 exceeds threshold of 100'"},
        ]
        assert stop["watches"] == watched
        assert await debugger.call("evaluate_watches", frame_id=stop["frame_id"]) == {"results": watched}
        assert await debugger.call("remove_watch", expression="result") == {"watches": ["message"]}

        # Station 9: the report, then a jump back to run three stations again.
        stop = await debugger.resume()
        assert _where(stop) == _stop("breakpoint", TEST, at["STATION_9"], TEST_FUNCTION)
        assert stop["watches"] == watched[1:]
        assert await debugger.evaluate("final_report['success']") == "True"
        _, variables = await debugger.local_variables()
        report = await debugger.variables(variables["final_report"]["variablesReference"])
        assert _values(report, "'total'", "'iterations'", "'errors_caught'", "'profile_role'") == {
            "'total'": "210",
            "'iterations'": "20",
            "'errors_caught'": "2",
            "'profile_role'": "'lead'",
        }
        targets = (await debugger.call("goto_targets", line=at["STATION_6"]))["body"]["targets"]
        assert [target["line"] for target in targets] == [at["STATION_6"]]
        assert await debugger.answer("goto", thread_id=thread_id, target_id=targets[0]["id"]) == {"ok": True}
        # The thread stays paused at the target.
        assert _where(await debugger.wait()) == _stop("goto", TEST, at["STATION_6"], TEST_FUNCTION)
        # This time only uncaught exceptions are to stop the program, and
        # there are none: the next stop is the breakpoint of station 7.
        await debugger.call("set_exception_breakpoints", filters=["uncaught"])
        assert _where(await debugger.resume()) == _stop("breakpoint", TEST, at["STATION_7"], TEST_FUNCTION)
        assert await debugger.evaluate("len(error_log)") == "4"
        await debugger.call("set_exception_breakpoints", filters=[])
        assert _where(await debugger.resume()) == _stop("breakpoint", TEST, at["STATION_8"], TEST_FUNCTION)
        assert _where(await debugger.resume()) == _stop("breakpoint", TEST, at["STATION_9"], TEST_FUNCTION)

        # Station 10: the breakpoints of both files, which are still set and stop the program once more each.
        both_files = {TEST: test_lines, HELPERS: sorted([step_target, stack_depth])}
        assert await debugger.call("list_breakpoints") == {"breakpoints": both_files}
        assert _where(await debugger.resume()) == _stop("breakpoint", HELPERS, step_target, "calculate_score")
        assert await debugger.evaluate("base") == "2"
        assert _where(await debugger.resume()) == _stop("breakpoint", HELPERS, stack_depth, "_validate_summary")
        assert await debugger.evaluate("count") == "2"
        assert _where(await debugger.resume()) == _stop("breakpoint", TEST, at["STATION_10"], TEST_FUNCTION)
        assert await debugger.evaluate("cross_file_check['score']") == "7.0"
        targets = (await debugger.call("goto_targets", file=HELPERS, line=step_target))["body"]["targets"]
        assert [target["line"] for target in targets] == [step_target]
        assert await debugger.call("save_breakpoint_config", name="demo") == {"breakpoint_config": "demo"}
        removed = await debugger.call("remove_breakpoints", file=HELPERS, lines=[step_target, stack_depth])
        assert removed == {"breakpoints": {TEST: test_lines}, "results": []}
        assert await debugger.answer("deselect_breakpoint_config") == {"ok": True}
        assert await debugger.call("list_breakpoints") == {"breakpoints": {TEST: test_lines}}

        # The end: the demo's own assertions pass, and the session can be closed.
        assert await debugger.resume() == {"status": "exited", "return_code": 0}
        status = await debugger.status_after_exit("1 passed")
        assert (status["alive"], status["return_code"]) == (False, 0)
        assert "1 passed" in status["stdout"]
        # The status has the end of the output only, so what pytest prints at
        # the top is not looked for there.  The report file exists because
        # pytest read the settings of the walk, and it has the result.
        written = result_file.read_text(encoding="utf-8")
        assert all(count in written for count in ('tests="1"', 'failures="0"', 'errors="0"', 'skipped="0"')), written
        assert await debugger.answer("terminate_session") == {"ok": True}
        assert "not found" in await debugger.error("get_status")
        debugger.session_id = None
        assert await debugger.call("list_breakpoint_configs", cwd=PROJECT) == {"names": ["demo"]}
        saved = await debugger.call("get_breakpoint_config", cwd=PROJECT, name="demo")
        assert set(saved["files"]) == {TEST_FILE.name}
        assert sorted(map(int, saved["files"][TEST_FILE.name])) == sorted(test_lines)
        assert await debugger.answer("delete_breakpoint_config", cwd=PROJECT, name="demo") == {"ok": True}
        assert await debugger.call("list_breakpoint_configs", cwd=PROJECT) == {"names": []}

        # A tool that the walk does not use is a tool that the demo does not show.
        assert debugger.used == tools
