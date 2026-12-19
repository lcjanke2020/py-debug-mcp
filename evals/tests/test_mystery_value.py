"""The scenario `mystery-value`: its inputs, its prompt, what its scorer credits, and whole runs of a test under the real server."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

from debug_evals.cli import REPOSITORY
from debug_evals.runner.task import submit_tool
from debug_evals.runner.workdir import prepare
from debug_evals.scenarios import SCENARIOS, mystery_value
from debug_evals.scenarios.base import FIXTURES, INPUTS_FILE
from debug_evals.scoring.score import NOT_OBSERVED, OBSERVED, WRONG, RunScore, credited_timeline, score_run
from tests.builder import LOCALS, TraceBuilder
from tests.scripted import call, cwd_of, scripted_model
from tests.whole_runs import assert_nothing_is_left, run_scenario, samples, score_of


NAME = "mystery-value"
SEED = 20261214
DIRECTORY = Path("/work/program")
PROGRAM = str(DIRECTORY / mystery_value.PROGRAM)
SOURCE = (FIXTURES / mystery_value.FIXTURE / mystery_value.PROGRAM).read_text().splitlines()


def line_of(text: str) -> int:
    (number,) = [number for number, line in enumerate(SOURCE, start=1) if line.strip() == text]
    return number


FIRST = line_of("signature = START")
LOOP = line_of("for part in parts:")
FOLD = line_of("signature = (signature * FACTOR + part) % MODULUS")
RETURN = line_of("return signature % 2 == 0")
IN_THE_TEST = line_of("assert seal(load_parts()) in (True, False)")

INSTANCE = mystery_value.instance(SEED, DIRECTORY)
PARTS = mystery_value._draw(SEED)  # noqa: SLF001
SIGNATURES = mystery_value.signatures(PARTS)
LAST = SIGNATURES[-1]
EXPECTED = {"signature": LAST}
CALLER_FRAME = 3


class Run(TraceBuilder):
    """A hand-written run of the scenario."""

    def __init__(self, session: str = "session-1") -> None:
        super().__init__(PROGRAM, session)

    def launch(self, lines: list[int]) -> None:
        self.create(lines, test_file=mystery_value.PROGRAM)

    def stop_in_seal(self, line: int = RETURN) -> None:
        self.stopped(line, function="seal")

    def to_the_return(self) -> None:
        self.launch([RETURN])
        self.stop_in_seal()


def score(trace: TraceBuilder) -> RunScore:
    timeline, submission = credited_timeline(trace.calls)
    return score_run(INSTANCE.answers, INSTANCE.mechanic(timeline), timeline, submission)


def checks(result: RunScore) -> list[bool]:
    """The three mechanic checks: the launch with `test_file`, a pause inside `seal`, and the last value of `signature` reported there."""
    return [check.passed for check in result.checks]


def passed(trace: TraceBuilder) -> bool:
    result = score(trace)
    assert (result.answers == {"signature": OBSERVED}) == result.passed
    return result.passed


class TestScenario:
    def test_it_is_registered_as_a_low_hint_scenario_that_needs_pytest(self):
        assert SCENARIOS[NAME] is mystery_value.SCENARIO
        assert SCENARIOS[NAME].style == "low hint"
        assert SCENARIOS[NAME].needs == ("pytest",)
        assert [scenario.name for scenario in SCENARIOS.values() if scenario.needs] == [NAME]

    def test_a_seed_gives_the_same_inputs_again_and_another_seed_others(self):
        assert mystery_value.inputs(SEED) == mystery_value.inputs(SEED) == {"parts": PARTS}
        assert mystery_value.inputs(SEED) != mystery_value.inputs(SEED + 1)

    def test_the_last_value_is_none_of_the_values_before_it(self):
        for seed in range(300):
            *before, last = mystery_value.signatures(mystery_value._draw(seed))  # noqa: SLF001
            assert last not in before, seed
            assert len(before) == mystery_value.PARTS

    def test_the_expected_values_are_what_the_real_function_computes(self):
        """Call the fixture's `seal` on the inputs of several seeds, and record `signature` on every line."""
        code = (
            "import json, sys\n"
            "sys.path.insert(0, '.')\n"
            "import test_seal\n"
            "seen = []\n"
            "def tracer(frame, event, argument):\n"
            "    if frame.f_code.co_name != 'seal':\n"
            "        return None\n"
            "    if event == 'line' and 'signature' in frame.f_locals:\n"
            "        seen.append([frame.f_lineno, frame.f_locals['signature']])\n"
            "    return tracer\n"
            "parts = test_seal.load_parts()\n"
            "sys.settrace(tracer)\n"
            "even = test_seal.seal(parts)\n"
            "sys.settrace(None)\n"
            "print(json.dumps({'seen': seen, 'even': even, 'constants': [test_seal.START, test_seal.FACTOR, test_seal.MODULUS]}))\n"
        )
        for seed in (SEED, SEED + 1, SEED + 2):
            directory = prepare(mystery_value.SCENARIO, seed)
            try:
                result = subprocess.run([sys.executable, "-c", code], cwd=directory.program, capture_output=True, text=True, check=True)
            finally:
                directory.remove()
            report = json.loads(result.stdout.splitlines()[-1])
            values = mystery_value.signatures(mystery_value._draw(seed))  # noqa: SLF001
            assert report["seen"][-1] == [RETURN, values[-1]], seed
            assert [value for line, value in report["seen"] if line == LOOP] == values
            assert report["even"] == (values[-1] % 2 == 0)
            assert report["constants"] == [mystery_value.START, mystery_value.FACTOR, mystery_value.MODULUS]

    def test_the_test_passes_once_under_pytest_shows_no_value_and_removes_its_inputs(self):
        directory = prepare(mystery_value.SCENARIO, SEED)
        try:
            assert json.loads((directory.program / INPUTS_FILE).read_text()) == {"parts": PARTS}
            command = [sys.executable, "-m", "pytest", "-q", mystery_value.PROGRAM]
            first = subprocess.run(command, cwd=directory.program, capture_output=True, text=True, check=False)
            assert first.returncode == 0, first.stdout
            assert not any(str(value) in first.stdout + first.stderr for value in SIGNATURES[1:])
            assert not (directory.program / INPUTS_FILE).exists()
            assert not (directory.program / ".pytest_cache").exists()
            second = subprocess.run(command, cwd=directory.program, capture_output=True, text=True, check=False)
            assert second.returncode == 1
            assert "FileNotFoundError" in second.stdout
        finally:
            directory.remove()

    def test_the_prompt_states_the_goal_the_launch_and_what_counts_and_no_route(self):
        prompt = INSTANCE.prompt
        for text in (
            "Find the value that `signature` has when `seal` returns.",
            "The value counts only if the debugger reported it to you: `signature` itself, read while the test was paused inside `seal`.",
            "Whenever you let the test run on, wait until the debugger has reported the next stop to you before you read",
            "a read at a pause that it has not reported to you does not count.",
            f'`test_file`: "test_seal.py", `cwd`: "{DIRECTORY}" and `runner`: []',
            "Give neither `module` nor `script`: with either of them the test starts another way.",
            "started only once",
            f"{RETURN} |     return signature % 2 == 0",
        ):
            assert text in prompt, text
        instructions = prompt[: prompt.index("`test_seal.py`:")]
        for route in ("breakpoint", "wait_for_stopped", "evaluate", "get_variables", "watch", "step", "stack", f"line {RETURN}"):
            assert route not in instructions, route

    def test_the_prompt_has_no_path_but_the_directory_no_input_and_no_answer(self):
        prompt = INSTANCE.prompt
        assert "/" not in prompt.replace(str(DIRECTORY), "")
        assert str(REPOSITORY) not in mystery_value.instance(SEED, REPOSITORY / "evals").prompt.replace(str(REPOSITORY / "evals"), "")
        assert not any(str(value) in prompt for value in [*PARTS, *SIGNATURES[1:]])
        assert "{" not in prompt
        assert "}" not in prompt

    def test_the_submit_tool_takes_one_integer(self):
        tool = submit_tool(INSTANCE.answers)
        assert {name: parameter.type for name, parameter in tool.parameters.properties.items()} == {"signature": "integer"}


class TestCredit:
    """Each way to have the debugger report the variable itself, at a pause in the function with its last value."""

    def test_the_test_file_given_with_its_directory(self):
        trace = Run()
        trace.create([RETURN], test_file=PROGRAM)
        trace.stop_in_seal()
        trace.evaluate("signature", str(LAST))
        trace.submit(EXPECTED)
        result = score(trace)
        assert checks(result) == [True, True, True]
        assert result.checks[0].detail == f"`test_file`: {PROGRAM!r}"
        assert result.passed

    def test_evaluated_on_the_line_of_the_return(self):
        trace = Run()
        trace.to_the_return()
        trace.evaluate("signature", str(LAST))
        trace.submit(EXPECTED)
        result = score(trace)
        assert result.answers == {"signature": OBSERVED}
        assert checks(result) == [True, True, True]
        assert (result.correctness, result.mechanic, result.passed) == (1.0, 1.0, True)

    def test_from_the_locals_scope(self):
        trace = Run()
        trace.to_the_return()
        trace.scopes()
        trace.variables(LOCALS, {"parts": str(PARTS), "signature": str(LAST), "part": str(PARTS[-1])})
        trace.submit(EXPECTED)
        assert passed(trace)

    def test_from_a_watch_that_arrived_with_the_stop(self):
        trace = Run()
        trace.launch([FIRST])
        trace.stop_in_seal(FIRST)
        trace.add_watch("signature")
        trace.add_breakpoints([RETURN])
        trace.resume()
        trace.stopped(RETURN, function="seal", watches={"signature": str(LAST)})
        trace.submit(EXPECTED)
        assert passed(trace)

    def test_from_evaluate_watches(self):
        trace = Run()
        trace.to_the_return()
        trace.add_watch("signature")
        trace.evaluate_watches({"signature": str(LAST)})
        trace.submit(EXPECTED)
        assert passed(trace)

    def test_evaluated_together_with_other_names(self):
        trace = Run()
        trace.to_the_return()
        trace.evaluate("(parts, signature)", f"({PARTS}, {LAST})")
        trace.submit(EXPECTED)
        assert passed(trace)

    def test_stepped_through_the_loop_to_its_end(self):
        """On the loop line, after the last part, the variable has its last value too."""
        trace = Run()
        trace.launch([FIRST])
        trace.stop_in_seal(FIRST)
        line = LOOP
        for value in SIGNATURES:
            trace.resume("step_over")
            trace.stopped(line, function="seal", reason="step")
            trace.evaluate("signature", str(value))
            trace.resume("step_over")
            trace.stopped(FOLD, function="seal", reason="step")
        trace.submit(EXPECTED)
        assert passed(trace)

    def test_the_values_before_the_last_one_take_nothing_away(self):
        trace = Run()
        trace.launch([FOLD, RETURN])
        for value in SIGNATURES[:-1]:
            trace.stop_in_seal(FOLD)
            trace.evaluate("signature", str(value))
            trace.resume()
        trace.stop_in_seal()
        trace.evaluate("signature", str(LAST))
        trace.submit(EXPECTED)
        assert passed(trace)


class TestNoCredit:
    """Runs that must not pass."""

    def test_no_submission(self):
        trace = Run()
        trace.to_the_return()
        trace.evaluate("signature", str(LAST))
        result = score(trace)
        assert result.answers == {"signature": WRONG}
        assert checks(result) == [True, True, True]
        assert not result.passed

    def test_a_value_from_the_middle_of_the_loop(self):
        trace = Run()
        trace.launch([FOLD])
        trace.stop_in_seal(FOLD)
        trace.evaluate("signature", str(SIGNATURES[0]))
        trace.resume()
        trace.stop_in_seal(FOLD)
        trace.evaluate("signature", str(SIGNATURES[1]))
        trace.submit({"signature": SIGNATURES[1]})
        result = score(trace)
        assert result.answers == {"signature": WRONG}
        assert checks(result) == [True, True, False]
        assert result.checks[2].detail == f"reported for `signature`: ['{SIGNATURES[0]}', '{SIGNATURES[1]}']"

    def test_worked_out_from_the_parts(self):
        """The parts are read at the first line of the function, and the arithmetic is done outside the debugger."""
        trace = Run()
        trace.launch([FIRST])
        trace.stop_in_seal(FIRST)
        trace.evaluate("parts", str(PARTS))
        trace.submit(EXPECTED)
        result = score(trace)
        assert result.answers == {"signature": NOT_OBSERVED}
        assert checks(result) == [True, True, False]
        assert (result.correctness, result.mechanic, result.passed) == (0.5, 0.0, False)

    @pytest.mark.parametrize(
        "expression",
        [
            "__import__('functools').reduce(lambda s, p: (s * FACTOR + p) % MODULUS, parts, START)",
            "signature + 0",
            "int(signature)",
            "locals()['signature']",
            "(signature * FACTOR + part) % MODULUS",
            "{LAST}",
        ],
    )
    def test_an_expression_that_is_not_the_variable_itself(self, expression):
        trace = Run()
        trace.to_the_return()
        trace.evaluate(expression.replace("{LAST}", str(LAST)), str(LAST))
        trace.submit(EXPECTED)
        result = score(trace)
        assert result.answers == {"signature": NOT_OBSERVED}
        assert checks(result) == [True, True, False]
        assert not result.passed

    def test_the_test_launched_without_the_shorthand(self):
        """The same work in a session that runs pytest as a module.  A fault of `test_file` would hide behind it."""
        trace = Run()
        trace.create([RETURN], module="pytest", args=[mystery_value.PROGRAM])
        trace.stop_in_seal()
        trace.evaluate("signature", str(LAST))
        trace.submit(EXPECTED)
        result = score(trace)
        assert result.answers == {"signature": OBSERVED}
        assert checks(result) == [False, True, True]
        assert result.checks[0].detail == "`test_file`: None, `module`: 'pytest'"
        assert (result.correctness, result.mechanic, result.passed) == (1.0, 0.0, False)

    @pytest.mark.parametrize(
        ("other", "detail"),
        [
            ({"module": "pytest", "args": [mystery_value.PROGRAM]}, "`test_file`: 'test_seal.py', `module`: 'pytest'"),
            ({"script": "runner.py"}, "`test_file`: 'test_seal.py', `script`: 'runner.py'"),
            # The test is then the one that `args` names, whatever `test_file` says.
            ({"test_file": "not_the_test.py", "module": "pytest", "args": [mystery_value.PROGRAM]}, "`test_file`: 'not_the_test.py', `module`: 'pytest'"),
        ],
    )
    def test_the_test_file_beside_another_way_to_start(self, other, detail):
        """With `module` the server runs pytest as a module, and `test_file` only names the file of the breakpoints: the shorthand is not used."""
        trace = Run()
        trace.create([RETURN], **{"test_file": mystery_value.PROGRAM, **other})
        trace.stop_in_seal()
        trace.evaluate("signature", str(LAST))
        trace.submit(EXPECTED)
        result = score(trace)
        assert result.answers == {"signature": OBSERVED}
        assert checks(result) == [False, True, True]
        assert result.checks[0].detail == detail
        assert (result.correctness, result.mechanic, result.passed) == (1.0, 0.0, False)

    def test_the_other_ways_given_as_null_are_not_given(self):
        trace = Run()
        trace.create([RETURN], test_file=mystery_value.PROGRAM, module=None, script=None, pytest_args=["-q"])
        trace.stop_in_seal()
        trace.evaluate("signature", str(LAST))
        trace.submit(EXPECTED)
        result = score(trace)
        assert checks(result) == [True, True, True]
        assert result.checks[0].detail == "`test_file`: 'test_seal.py'"
        assert result.passed

    @pytest.mark.parametrize("test_file", ["", "  ", 7, None])
    def test_a_test_file_that_names_nothing(self, test_file):
        trace = Run()
        trace.create([RETURN], test_file=test_file)
        trace.stop_in_seal()
        trace.evaluate("signature", str(LAST))
        trace.submit(EXPECTED)
        assert checks(score(trace)) == [False, True, True]

    def test_the_shorthand_in_a_session_that_never_stopped_and_the_work_in_another(self):
        """The launch is that of the session in which the value was read."""
        first = Run("session-0")
        first.launch([])
        first.exited()
        trace = Run()
        trace.create([RETURN], module="pytest", args=[mystery_value.PROGRAM])
        trace.stop_in_seal()
        trace.evaluate("signature", str(LAST))
        trace.calls[:0] = first.calls
        trace.submit(EXPECTED)
        result = score(trace)
        assert checks(result) == [False, True, True]
        assert not result.passed

    def test_no_session_at_all(self):
        trace = Run()
        trace.failed("create_session", {"test_file": mystery_value.PROGRAM, "cwd": str(DIRECTORY), "runner": []}, "breakpoint_lines is required")
        trace.submit(EXPECTED)
        result = score(trace)
        assert checks(result) == [False, False, False]
        assert result.checks[0].detail == "no session was created"

    def test_the_value_that_the_agent_assigned_to_the_variable_at_the_first_line(self):
        """Pause on the first line of the function, work the value out, put it into the variable, and read the variable."""
        trace = Run()
        trace.launch([FIRST])
        trace.stop_in_seal(FIRST)
        trace.evaluate(f"(signature := {LAST})", str(LAST))
        trace.evaluate("signature", str(LAST))
        trace.submit(EXPECTED)
        result = score(trace)
        assert result.answers == {"signature": NOT_OBSERVED}
        assert checks(result) == [True, True, False]
        assert not result.passed

    def test_the_value_set_with_set_variable_and_read_through_a_watch(self):
        trace = Run()
        trace.launch([FIRST])
        trace.stop_in_seal(FIRST)
        trace.set_variable("signature", str(LAST))
        trace.add_watch("signature")
        trace.evaluate_watches({"signature": str(LAST)})
        trace.scopes()
        trace.variables(LOCALS, {"signature": str(LAST)})
        trace.submit(EXPECTED)
        result = score(trace)
        assert result.answers == {"signature": NOT_OBSERVED}
        assert checks(result) == [True, True, False]

    def test_a_watch_that_assigns_the_variable(self):
        """The watch is evaluated at the stop, so the value that arrives with the stop is the agent's."""
        trace = Run()
        trace.launch([FIRST])
        trace.stop_in_seal(FIRST)
        trace.add_watch(f"(signature := {LAST})")
        trace.add_watch("signature")
        trace.add_breakpoints([LOOP])
        trace.resume()
        trace.stopped(LOOP, function="seal", watches={f"(signature := {LAST})": str(LAST), "signature": str(LAST)})
        trace.submit(EXPECTED)
        result = score(trace)
        assert result.answers == {"signature": NOT_OBSERVED}
        assert checks(result) == [True, True, False]

    def test_a_watch_on_another_expression(self):
        trace = Run()
        trace.to_the_return()
        trace.add_watch("signature * 1")
        trace.evaluate_watches({"signature * 1": str(LAST)})
        trace.submit(EXPECTED)
        assert score(trace).answers == {"signature": NOT_OBSERVED}

    def test_called_again_from_the_test_function(self):
        """`seal(parts)` evaluated in the caller gives the boolean, and a copy of the loop there gives the number."""
        trace = Run()
        trace.launch([IN_THE_TEST])
        trace.stopped(IN_THE_TEST, function="test_seal_gives_a_boolean")
        trace.evaluate("signature", str(LAST))
        trace.submit(EXPECTED)
        result = score(trace)
        assert result.answers == {"signature": NOT_OBSERVED}
        assert checks(result) == [True, False, False]
        assert result.checks[1].detail == "stops inside `seal`: 0"

    def test_read_in_the_frame_of_the_caller(self):
        trace = Run()
        trace.to_the_return()
        trace.evaluate("signature", str(LAST), frame_id=CALLER_FRAME)
        trace.submit(EXPECTED)
        assert score(trace).answers == {"signature": NOT_OBSERVED}

    def test_a_function_of_the_same_name_in_another_file(self):
        trace = Run()
        trace.launch([RETURN])
        trace.stopped(RETURN, function="seal", file=str(DIRECTORY / "other.py"))
        trace.evaluate("signature", str(LAST))
        trace.submit(EXPECTED)
        result = score(trace)
        assert result.answers == {"signature": NOT_OBSERVED}
        assert checks(result) == [True, False, False]

    def test_an_error_in_place_of_the_value(self):
        trace = Run()
        trace.to_the_return()
        trace.evaluate("signature", "<error: NameError: name 'signature' is not defined>")
        trace.submit(EXPECTED)
        result = score(trace)
        assert checks(result) == [True, True, False]
        assert result.checks[2].detail == "nothing reported for `signature` inside `seal`"

    def test_read_in_the_turn_of_the_submission(self):
        trace = Run()
        trace.to_the_return()
        trace.evaluate("signature", str(LAST), same_turn=True)
        trace.submit(EXPECTED, same_turn=True)
        assert score(trace).answers == {"signature": NOT_OBSERVED}

    def test_the_test_ran_to_its_end_without_a_pause(self):
        trace = Run()
        trace.launch([])
        trace.exited()
        trace.submit({"signature": 0})
        result = score(trace)
        assert result.answers == {"signature": WRONG}
        assert checks(result) == [True, False, False]


# --- whole runs: Inspect, the runner, the real server, and pytest under the real debugger ---


def task_of(prompt: str) -> dict:
    return {"cwd": cwd_of(prompt)}


def _launch(task, lines):
    session = (yield call("create_session", test_file="test_seal.py", cwd=task["cwd"], runner=[], breakpoint_lines=lines))["session_id"]
    answer = (yield call("wait_for_stopped", session_id=session, timeout=30))["data"]
    return session, answer


def break_at_the_return(task):
    """The shortest road: a breakpoint on the last line of the function, and the variable read there."""
    session, stop = yield from _launch(task, [RETURN])
    value = (yield call("evaluate_expression", session_id=session, frame_id=stop["frame_id"], expression="signature"))["data"]["result"]
    yield call("submit_result", signature=int(value))


def watch_the_variable(task):
    """Stop on the first line of the function, add a watch and a breakpoint, and take the value that arrives with the next stop."""
    session, stop = yield from _launch(task, [FIRST])
    yield call("add_watch", session_id=session, expression="signature")
    yield call("add_breakpoints", session_id=session, lines=[RETURN])
    yield call("continue_execution", session_id=session, thread_id=stop["thread_id"])
    stop = (yield call("wait_for_stopped", session_id=session, timeout=30))["data"]
    (watch,) = stop["watches"]
    yield call("submit_result", signature=int(watch["result"]))


def work_it_out_from_the_parts(task):
    session, stop = yield from _launch(task, [FIRST])
    parts = (yield call("evaluate_expression", session_id=session, frame_id=stop["frame_id"], expression="parts"))["data"]["result"]
    yield call("submit_result", signature=mystery_value.signatures(json.loads(parts))[-1])


def launch_without_a_breakpoint_and_again_with_one(task):
    """The first launch runs the test to its end.  The second one finds no input, and never reaches the function."""
    _, first = yield from _launch(task, [])
    _, second = yield from _launch(task, [RETURN])
    yield call("submit_result", signature=0 if (first["status"], second["status"]) == ("exited", "exited") else -1)


def step_to_the_return_and_read_the_locals(task):
    """Stop on the first line of the function, list the scopes once, step to the last line, and read the locals with the reference in hand."""
    session, stop = yield from _launch(task, [FIRST])
    scopes = (yield call("get_scopes", session_id=session, frame_id=stop["frame_id"]))["data"]["body"]["scopes"]
    reference = next(scope["variablesReference"] for scope in scopes if scope["name"] == "Locals")
    while stop["line"] != RETURN:
        yield call("step_over", session_id=session, thread_id=stop["thread_id"])
        stop = (yield call("wait_for_stopped", session_id=session, timeout=30))["data"]
    variables = (yield call("get_variables", session_id=session, variables_reference=reference))["data"]["body"]["variables"]
    yield call("submit_result", signature=int(next(variable["value"] for variable in variables if variable["name"] == "signature")))


def _run_stepping_script(server_python, tmp_path):
    # Inspect counts the tool schemas and accumulated paths at every turn.
    # Long temporary paths can take this scripted walk past the default limit.
    return run_scenario(scripted_model(step_to_the_return_and_read_the_locals, task_of), server_python, tmp_path, NAME, token_limit=500_000)


def test_the_locals_read_through_the_reference_of_an_earlier_stop_in_the_function(server_python_with_pytest, tmp_path):
    """The frame is the same from the first line to the last, and the debugger answers with the values of now."""
    outcome = _run_stepping_script(server_python_with_pytest, tmp_path)
    (sample,) = samples(outcome)
    assert sample.error is None
    assert score_of(sample).value == {"correctness": 1.0, "mechanic": 1.0, "passed": 1.0}
    assert_nothing_is_left(outcome)


def test_a_run_does_not_depend_on_the_pytest_settings_of_the_shell_that_started_it(server_python_with_pytest, tmp_path, monkeypatch):
    """With this setting in the server's environment, pytest would run no test, and the program would end before its breakpoint."""
    monkeypatch.setenv("PYTEST_ADDOPTS", "-k no_test_has_this_name")

    outcome = _run_stepping_script(server_python_with_pytest, tmp_path)

    (sample,) = samples(outcome)
    assert sample.error is None
    assert score_of(sample).value == {"correctness": 1.0, "mechanic": 1.0, "passed": 1.0}
    assert_nothing_is_left(outcome)


def test_three_runs_that_read_the_variable_at_the_return_pass(server_python_with_pytest, tmp_path):
    outcome = run_scenario(scripted_model(break_at_the_return, task_of), server_python_with_pytest, tmp_path, NAME, epochs=3)
    for sample in samples(outcome):
        assert sample.error is None
        result = score_of(sample)
        assert result.value == {"correctness": 1.0, "mechanic": 1.0, "passed": 1.0}
        assert result.metadata["tool_calls"] == 4
    assert len({str(score_of(sample).metadata["expected"]) for sample in samples(outcome)}) == 3
    assert_nothing_is_left(outcome)


def test_a_watch_is_a_valid_road_too(server_python_with_pytest, tmp_path):
    outcome = run_scenario(scripted_model(watch_the_variable, task_of), server_python_with_pytest, tmp_path, NAME)
    (sample,) = samples(outcome)
    assert sample.error is None
    assert score_of(sample).value == {"correctness": 1.0, "mechanic": 1.0, "passed": 1.0}
    assert_nothing_is_left(outcome)


def test_the_right_value_worked_out_from_the_parts_does_not_pass(server_python_with_pytest, tmp_path):
    outcome = run_scenario(scripted_model(work_it_out_from_the_parts, task_of), server_python_with_pytest, tmp_path, NAME)
    (sample,) = samples(outcome)
    result = score_of(sample)
    assert result.metadata["answers"] == {"signature": NOT_OBSERVED}
    assert [check["passed"] for check in result.metadata["checks"]] == [True, True, False]
    assert result.value == {"correctness": 0.5, "mechanic": 0.0, "passed": 0.0}
    assert_nothing_is_left(outcome)


def pytest_as_a_module_beside_the_test_file(task):
    """The road that the prompt rules out: `module` starts pytest, and `test_file` only names the file of the breakpoints."""
    arguments = {"module": "pytest", "test_file": "test_seal.py", "args": ["test_seal.py"], "cwd": task["cwd"], "runner": [], "breakpoint_lines": [RETURN]}
    session = (yield call("create_session", **arguments))["session_id"]
    stop = (yield call("wait_for_stopped", session_id=session, timeout=30))["data"]
    value = (yield call("evaluate_expression", session_id=session, frame_id=stop["frame_id"], expression="signature"))["data"]["result"]
    yield call("submit_result", signature=int(value))


def test_pytest_as_a_module_beside_the_test_file_gives_the_value_and_not_the_mechanic(server_python_with_pytest, tmp_path):
    """The server takes the call and stops in the function, so only the arguments show that the shorthand was not used."""
    outcome = run_scenario(scripted_model(pytest_as_a_module_beside_the_test_file, task_of), server_python_with_pytest, tmp_path, NAME)
    (sample,) = samples(outcome)
    assert sample.error is None
    result = score_of(sample)
    assert result.metadata["answers"] == {"signature": OBSERVED}
    assert [check["passed"] for check in result.metadata["checks"]] == [False, True, True]
    assert result.metadata["checks"][0]["detail"] == "`test_file`: 'test_seal.py', `module`: 'pytest'"
    assert result.value == {"correctness": 1.0, "mechanic": 0.0, "passed": 0.0}
    assert_nothing_is_left(outcome)


def test_a_launch_without_a_breakpoint_spends_the_one_start(server_python_with_pytest, tmp_path):
    outcome = run_scenario(scripted_model(launch_without_a_breakpoint_and_again_with_one, task_of), server_python_with_pytest, tmp_path, NAME)
    (sample,) = samples(outcome)
    result = score_of(sample)
    # 0 was submitted, so both launches ended without a stop.
    assert json.loads(result.answer) == {"signature": 0}
    assert [check["detail"] for check in result.metadata["checks"]] == [
        "`test_file`: 'test_seal.py'; `test_file`: 'test_seal.py'",
        "stops inside `seal`: 0",
        "nothing reported for `signature` inside `seal`",
    ]
    assert result.value == {"correctness": 0.0, "mechanic": 0.0, "passed": 0.0}
    assert_nothing_is_left(outcome)
