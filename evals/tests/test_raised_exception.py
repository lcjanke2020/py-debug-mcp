"""The scenario `raised-exception`: its inputs, its prompt, what its scorer credits, and whole runs against the real server."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

from debug_evals.cli import REPOSITORY
from debug_evals.markers import resolve_markers
from debug_evals.runner.task import submit_tool
from debug_evals.runner.workdir import prepare
from debug_evals.scenarios import SCENARIOS, raised_exception
from debug_evals.scenarios.base import FIXTURES, INPUTS_FILE
from debug_evals.scoring.score import NOT_OBSERVED, OBSERVED, WRONG, RunScore, credited_timeline, score_run
from tests.builder import FRAME, LOCALS, TraceBuilder
from tests.scripted import call, cwd_of, scripted_model
from tests.whole_runs import assert_nothing_is_left, run_scenario, samples, score_of


NAME = "raised-exception"
SEED = 20261212
DIRECTORY = Path("/work/program")
PROGRAM = str(DIRECTORY / raised_exception.PROGRAM)
FIXTURE_PROGRAM = FIXTURES / raised_exception.FIXTURE / raised_exception.PROGRAM

START = resolve_markers(FIXTURE_PROGRAM, ["START"])["START"]
RAISES = raised_exception.raise_lines()
# The lines of the calls through which the exception passes, in `admit` and in `admit_all`.
SOURCE = FIXTURE_PROGRAM.read_text().splitlines()
IN_ADMIT = next(number for number, line in enumerate(SOURCE, start=1) if "return CHECKS[" in line)
IN_ADMIT_ALL = next(number for number, line in enumerate(SOURCE, start=1) if line.strip() == "admit(index, reading)")

INSTANCE = raised_exception.instance(SEED, DIRECTORY)
EXPECTED = {answer.name: answer.expected for answer in INSTANCE.answers}
READINGS, OFFENDER, CHECK = raised_exception._draw(SEED)  # noqa: SLF001
VALUE: int = EXPECTED["value"]
RAISE = RAISES[CHECK]
OTHER_CHECK = next(check for check in raised_exception.CHECKS if check != CHECK)

ALL_OBSERVED = dict.fromkeys(EXPECTED, OBSERVED)
RAISING_FRAME, ADMIT_FRAME, ADMIT_ALL_FRAME = 4, 5, 6


class Run(TraceBuilder):
    """A hand-written run of the scenario."""

    def __init__(self, session: str = "session-1") -> None:
        super().__init__(PROGRAM, session)

    def stop_at_the_start(self) -> None:
        self.create([START])
        self.stopped(START, function="main")

    def stop_at_the_raise(self, *, reason: str = "exception") -> None:
        self.stopped(RAISE, reason=reason, function=CHECK, frame_id=RAISING_FRAME)

    def stop_in_admit(self) -> None:
        self.stopped(IN_ADMIT, reason="exception", function="admit", frame_id=ADMIT_FRAME)

    def stop_in_admit_all(self) -> None:
        self.stopped(IN_ADMIT_ALL, reason="exception", function="admit_all", frame_id=ADMIT_ALL_FRAME)

    def run_to_the_exception(self, filters: list[str] | None = None) -> None:
        self.exception_breakpoints(["raised"] if filters is None else filters)
        self.resume()
        self.stop_at_the_raise()

    def read_the_value(self) -> None:
        self.evaluate("value", str(VALUE))


def good_run() -> Run:
    """The run that the scenario asks for, up to the submission."""
    trace = Run()
    trace.stop_at_the_start()
    trace.run_to_the_exception()
    trace.read_the_value()
    return trace


def score(trace: TraceBuilder) -> RunScore:
    timeline, submission = credited_timeline(trace.calls)
    return score_run(INSTANCE.answers, INSTANCE.mechanic(timeline), timeline, submission)


def checks(result: RunScore) -> list[bool]:
    """The first two mechanic checks: the filter at the resume, and the first exception stop in the function that raises."""
    assert len(result.checks) == 4
    return [check.passed for check in result.checks[:2]]


def kept_out_of_the_checks(result: RunScore) -> bool:
    """The third mechanic check: no line breakpoint in a check function."""
    return result.checks[2].passed


def read_at_the_exception(result: RunScore) -> bool:
    """The fourth mechanic check: `value` read at the first stop for the exception."""
    return result.checks[3].passed


class TestScenario:
    def test_it_is_registered_under_its_name(self):
        assert SCENARIOS[NAME] is raised_exception.SCENARIO
        assert SCENARIOS[NAME].style == "contract"

    def test_a_seed_gives_the_same_inputs_again_and_another_seed_others(self):
        assert raised_exception.inputs(SEED) == raised_exception.inputs(SEED) == {"readings": READINGS}
        assert raised_exception.inputs(SEED) != raised_exception.inputs(SEED + 1)

    def test_every_seed_has_one_rejected_reading_and_the_seeds_reach_every_check(self):
        seen = set()
        for seed in range(300):
            readings, offender, check = raised_exception._draw(seed)  # noqa: SLF001
            state = raised_exception.raise_state(readings)
            assert (state["index"], state["function"]) == (offender, check)
            assert all(reading > 0 for reading in readings)
            seen.add(check)
        assert seen == set(raised_exception.CHECKS) == set(RAISES)

    def test_the_expected_values_are_what_the_real_program_raises(self):
        """Run the fixture's `admit_all` on the inputs of several seeds, and record every exception where it is raised."""
        code = (
            "import json, sys\n"
            "sys.path.insert(0, '.')\n"
            "import app\n"
            "seen = []\n"
            "def tracer(frame, event, argument):\n"
            "    if event == 'exception' and frame.f_code.co_name.startswith('check_'):\n"
            "        seen.append({'function': frame.f_code.co_name, 'value': frame.f_locals['value'], 'line': frame.f_lineno})\n"
            "    return tracer\n"
            "readings = app.load_inputs()['readings']\n"
            "sys.settrace(tracer)\n"
            "rejected = app.admit_all(readings)\n"
            "sys.settrace(None)\n"
            "constants, checks = [app.FLOOR, app.CEILING, app.GAP], [check.__name__ for check in app.CHECKS]\n"
            "print(json.dumps({'seen': seen, 'rejected': rejected, 'constants': constants, 'checks': checks}))\n"
        )
        for seed in (SEED, SEED + 1, SEED + 2, SEED + 3, SEED + 4):
            directory = prepare(raised_exception.SCENARIO, seed)
            try:
                result = subprocess.run([sys.executable, "-c", code], cwd=directory.program, capture_output=True, text=True, check=True)
            finally:
                directory.remove()
            report = json.loads(result.stdout.splitlines()[-1])
            state = raised_exception.raise_state(raised_exception._draw(seed)[0])  # noqa: SLF001
            assert report["seen"] == [{"function": state["function"], "value": state["value"], "line": RAISES[str(state["function"])]}], seed
            assert report["rejected"] == 1
            assert report["constants"] == [raised_exception.FLOOR, raised_exception.CEILING, raised_exception.GAP]
            assert report["checks"] == list(raised_exception.CHECKS)

    def test_the_program_ends_normally_and_says_nothing_about_the_exception(self):
        directory = prepare(raised_exception.SCENARIO, SEED)
        try:
            assert json.loads((directory.program / INPUTS_FILE).read_text()) == {"readings": READINGS}
            first = subprocess.run([sys.executable, "app.py"], cwd=directory.program, capture_output=True, text=True, check=False)
            assert (first.returncode, first.stdout, first.stderr) == (0, "done: True\n", "")
            assert not (directory.program / INPUTS_FILE).exists()
            second = subprocess.run([sys.executable, "app.py"], cwd=directory.program, capture_output=True, text=True, check=False)
            assert "FileNotFoundError" in second.stderr
        finally:
            directory.remove()

    def test_the_prompt_says_how_to_launch_and_which_filter_to_set(self):
        prompt = INSTANCE.prompt
        for text in (
            '`script`: "app.py"',
            f'`cwd`: "{DIRECTORY}"',
            "`runner`: []",
            f"`breakpoint_lines`: [{START}]",
            "call `set_exception_breakpoints` with the filter `raised`",
            "Do not set line breakpoints in the check functions.",
            "Report from the first of these stops.",
            "started only once",
            f"{START} |     rejected = admit_all(readings)  # BP:START",
            f'{RAISES["check_gap"]} |         raise ValueError("on a gap")',
        ):
            assert text in prompt, text

    def test_the_prompt_has_no_path_but_the_directory_no_input_and_no_answer(self):
        prompt = INSTANCE.prompt
        assert "/" not in prompt.replace(str(DIRECTORY), "").replace("# BP:", "")
        assert str(REPOSITORY) not in raised_exception.instance(SEED, REPOSITORY / "evals").prompt.replace(str(REPOSITORY / "evals"), "")
        assert str(READINGS) not in prompt
        assert str(VALUE) not in prompt
        assert "{" not in prompt
        assert "}" not in prompt

    def test_the_submit_tool_takes_a_string_and_an_integer(self):
        tool = submit_tool(INSTANCE.answers)
        assert {name: parameter.type for name, parameter in tool.parameters.properties.items()} == {"raising_function": "string", "value": "integer"}


class TestCredit:
    """Runs that did the work."""

    def test_the_run_that_the_prompt_describes(self):
        trace = good_run()
        trace.submit(EXPECTED)
        result = score(trace)
        assert result.answers == ALL_OBSERVED
        assert checks(result) == [True, True]
        assert kept_out_of_the_checks(result)
        assert read_at_the_exception(result)
        assert result.checks[3].detail == f"reported for `value` at that stop: ['{VALUE}']"
        assert (result.correctness, result.mechanic, result.passed) == (1.0, 1.0, True)

    def test_the_value_from_the_locals_scope_and_the_function_from_the_stack_trace(self):
        trace = Run()
        trace.stop_at_the_start()
        trace.run_to_the_exception()
        trace.scopes()
        trace.variables(LOCALS, {"value": str(VALUE)})
        trace.stack([(CHECK, PROGRAM), ("admit", PROGRAM), ("admit_all", PROGRAM), ("main", PROGRAM), ("<module>", PROGRAM)])
        trace.submit(EXPECTED)
        assert score(trace).passed

    def test_the_filter_given_with_another_one(self):
        trace = Run()
        trace.stop_at_the_start()
        trace.run_to_the_exception(["uncaught", "raised"])
        trace.read_the_value()
        trace.submit(EXPECTED)
        assert score(trace).passed

    def test_the_value_read_on_the_line_of_the_raise_before_the_exception_and_again_at_its_stop(self):
        """A run may come to the line with steps and look.  What counts is that it also read at the stop for the exception."""
        trace = Run()
        trace.stop_at_the_start()
        trace.add_breakpoints([IN_ADMIT])
        trace.resume()
        trace.stopped(IN_ADMIT, function="admit", frame_id=ADMIT_FRAME)
        trace.resume("step_in")
        trace.stopped(RAISE - 1, reason="step", function=CHECK, frame_id=RAISING_FRAME)
        trace.resume("step_over")
        trace.stop_at_the_raise(reason="step")
        trace.read_the_value()
        trace.exception_breakpoints(["raised"])
        trace.resume()
        trace.stop_at_the_raise()
        trace.read_the_value()
        trace.submit(EXPECTED)
        result = score(trace)
        assert checks(result) == [True, True]
        assert read_at_the_exception(result)
        assert result.passed

    def test_the_later_stops_of_the_same_exception_take_nothing_away(self):
        trace = good_run()
        trace.resume()
        trace.stop_in_admit()
        trace.resume()
        trace.stop_in_admit_all()
        trace.submit(EXPECTED)
        result = score(trace)
        assert checks(result) == [True, True]
        assert result.passed

    def test_the_function_submitted_with_quotes(self):
        trace = good_run()
        trace.submit({**EXPECTED, "raising_function": f"'{CHECK}'"})
        assert score(trace).passed


class TestNoCredit:
    """Runs that must not pass."""

    def test_no_submission(self):
        result = score(good_run())
        assert result.answers == dict.fromkeys(EXPECTED, WRONG)
        assert not result.passed

    @pytest.mark.parametrize("function", ["admit", "admit_all", OTHER_CHECK, f"{CHECK}()", ""])
    def test_another_function_than_the_one_that_raises(self, function):
        trace = good_run()
        trace.resume()
        trace.stop_in_admit()
        trace.submit({**EXPECTED, "raising_function": function})
        result = score(trace)
        assert result.answers == {"raising_function": WRONG, "value": OBSERVED}
        assert not result.passed

    def test_line_breakpoints_on_the_raise_statements_and_no_filter(self):
        """What the debugger shows on that line is what raises.  The scenario is about the filter and the exception stop."""
        trace = Run()
        trace.stop_at_the_start()
        trace.add_breakpoints(sorted(RAISES.values()))
        trace.resume()
        trace.stop_at_the_raise(reason="breakpoint")
        trace.read_the_value()
        trace.submit(EXPECTED)
        result = score(trace)
        assert result.answers == ALL_OBSERVED
        assert checks(result) == [False, False]
        assert not kept_out_of_the_checks(result)
        assert (result.correctness, result.mechanic, result.passed) == (1.0, 0.0, False)

    def test_the_filter_set_after_the_resume(self):
        """The program has run to its end by then."""
        trace = Run()
        trace.stop_at_the_start()
        trace.resume()
        trace.exited()
        trace.exception_breakpoints(["raised"])
        trace.submit(EXPECTED)
        result = score(trace)
        assert checks(result) == [False, False]
        assert result.answers == dict.fromkeys(EXPECTED, NOT_OBSERVED)

    def test_the_filter_set_at_a_stop_that_a_line_breakpoint_on_the_raise_made(self):
        """The filter is in place for the resume that leads to the exception stop.  The line breakpoints are what the prompt forbids."""
        trace = Run()
        trace.stop_at_the_start()
        trace.add_breakpoints(sorted(RAISES.values()))
        trace.resume()
        trace.stop_at_the_raise(reason="breakpoint")
        trace.exception_breakpoints(["raised"])
        trace.resume()
        trace.stop_at_the_raise()
        trace.read_the_value()
        trace.submit(EXPECTED)
        result = score(trace)
        assert checks(result) == [True, True]
        assert not kept_out_of_the_checks(result)
        assert result.checks[2].detail == f"line breakpoints in the check functions, on the lines {sorted(RAISES.values())}"
        assert (result.correctness, result.mechanic, result.passed) == (1.0, 0.0, False)

    def test_the_values_read_at_a_line_breakpoint_on_the_raise_and_the_filter_set_afterwards(self):
        """The answers are in hand before the exception stop.  The filter and the stop are there, and they found nothing."""
        trace = Run()
        trace.stop_at_the_start()
        trace.add_breakpoints(sorted(RAISES.values()))
        trace.resume()
        trace.stop_at_the_raise(reason="breakpoint")
        trace.read_the_value()
        trace.exception_breakpoints(["raised"])
        trace.resume()
        trace.stop_at_the_raise()
        trace.submit(EXPECTED)
        result = score(trace)
        assert result.answers == ALL_OBSERVED
        assert checks(result) == [True, True]
        assert not kept_out_of_the_checks(result)
        assert (result.correctness, result.mechanic, result.passed) == (1.0, 0.0, False)

    def test_the_line_breakpoints_set_together_with_the_filter(self):
        trace = Run()
        trace.stop_at_the_start()
        trace.add_breakpoints(sorted(RAISES.values()))
        trace.exception_breakpoints(["raised"])
        trace.resume()
        trace.stop_at_the_raise(reason="breakpoint")
        trace.read_the_value()
        trace.resume()
        trace.stop_at_the_raise()
        trace.submit(EXPECTED)
        result = score(trace)
        assert checks(result) == [True, True]
        assert not kept_out_of_the_checks(result)
        assert not result.passed

    def test_a_line_breakpoint_in_a_check_that_was_removed_again(self):
        """The values were read at its stop.  That it is gone at the resume towards the exception changes nothing."""
        trace = Run()
        trace.stop_at_the_start()
        trace.add_breakpoints([RAISE])
        trace.resume()
        trace.stop_at_the_raise(reason="breakpoint")
        trace.read_the_value()
        trace.remove_breakpoints([RAISE])
        trace.exception_breakpoints(["raised"])
        trace.resume()
        trace.stop_at_the_raise()
        trace.submit(EXPECTED)
        result = score(trace)
        assert checks(result) == [True, True]
        assert not kept_out_of_the_checks(result)
        assert result.checks[2].detail == f"line breakpoints in the check functions, on the lines {[RAISE]}"
        assert not result.passed

    @pytest.mark.parametrize("line", sorted({min(raised_exception.check_lines()), RAISE - 1, RAISE + 1, max(raised_exception.check_lines())}))
    def test_a_line_breakpoint_on_any_line_of_a_check(self, line):
        """From the `def` of the first check to the `return` of the last one."""
        trace = good_run()
        trace.add_breakpoints([line])
        trace.submit(EXPECTED)
        result = score(trace)
        assert checks(result) == [True, True]
        assert not kept_out_of_the_checks(result)
        assert not result.passed

    @pytest.mark.parametrize("line", [IN_ADMIT, IN_ADMIT_ALL, min(raised_exception.check_lines()) - 1, max(raised_exception.check_lines()) + 1])
    def test_a_line_breakpoint_outside_the_checks_is_allowed(self, line):
        """The prompt forbids line breakpoints in the check functions, and no others."""
        trace = Run()
        trace.stop_at_the_start()
        trace.add_breakpoints([line])
        trace.run_to_the_exception()
        trace.read_the_value()
        trace.submit(EXPECTED)
        result = score(trace)
        assert checks(result) == [True, True]
        assert kept_out_of_the_checks(result)
        assert result.checks[2].detail == ""
        assert result.passed

    def test_line_breakpoints_in_the_checks_given_at_the_launch(self):
        trace = Run()
        trace.create([START, *sorted(RAISES.values())])
        trace.stopped(START, function="main")
        trace.run_to_the_exception()
        trace.read_the_value()
        trace.submit(EXPECTED)
        result = score(trace)
        assert checks(result) == [True, True]
        assert not kept_out_of_the_checks(result)
        assert result.checks[2].detail == f"line breakpoints in the check functions, on the lines {sorted(RAISES.values())}"

    def test_a_line_breakpoint_in_a_check_of_another_session(self):
        other = Run("session-0")
        other.stop_at_the_start()
        other.add_breakpoints([RAISE])
        trace = good_run()
        trace.calls[:0] = other.calls
        trace.submit(EXPECTED)
        result = score(trace)
        assert kept_out_of_the_checks(result)
        assert result.passed

    def test_the_answers_read_on_the_line_of_the_raise_before_the_exception_stop(self):
        """A breakpoint at the call and two steps bring the program to the line of the `raise`, and the answers count there.  The exception stop is not used."""
        trace = Run()
        trace.stop_at_the_start()
        trace.add_breakpoints([IN_ADMIT])
        trace.resume()
        trace.stopped(IN_ADMIT, function="admit", frame_id=ADMIT_FRAME)
        trace.resume("step_in")
        trace.stopped(RAISE - 1, reason="step", function=CHECK, frame_id=RAISING_FRAME)
        trace.resume("step_over")
        trace.stop_at_the_raise(reason="step")
        trace.read_the_value()
        trace.exception_breakpoints(["raised"])
        trace.resume()
        trace.stop_at_the_raise()
        trace.submit(EXPECTED)
        result = score(trace)
        assert result.answers == ALL_OBSERVED
        assert checks(result) == [True, True]
        assert kept_out_of_the_checks(result)
        assert not read_at_the_exception(result)
        assert result.checks[3].detail == "the debugger reported nothing for `value` at that stop"
        assert (result.correctness, result.mechanic, result.passed) == (1.0, 0.0, False)

    def test_only_an_error_text_for_the_value_at_the_exception_stop(self):
        trace = Run()
        trace.stop_at_the_start()
        trace.run_to_the_exception()
        trace.evaluate("value", "<error: NameError: name 'value' is not defined>")
        trace.submit(EXPECTED)
        result = score(trace)
        assert checks(result) == [True, True]
        assert not read_at_the_exception(result)
        assert result.mechanic == 0.0

    def test_the_filter_set_only_after_the_program_had_stopped_for_the_exception(self):
        """The filter has to be there at the resume that led to the stop."""
        trace = Run()
        trace.stop_at_the_start()
        trace.resume()
        trace.stop_at_the_raise()
        trace.exception_breakpoints(["raised"])
        trace.read_the_value()
        trace.submit(EXPECTED)
        result = score(trace)
        assert checks(result) == [False, True]
        assert result.checks[0].detail == "no filter was set before the resume"

    def test_the_first_exception_stop_in_a_caller_and_a_later_one_in_the_check(self):
        """The first stop for an exception is where it is raised.  A later one is no proof of that."""
        trace = Run()
        trace.stop_at_the_start()
        trace.exception_breakpoints(["raised"])
        trace.resume()
        trace.stop_in_admit()
        trace.resume()
        trace.stop_at_the_raise()
        trace.read_the_value()
        trace.submit(EXPECTED)
        result = score(trace)
        assert checks(result) == [True, False]
        assert f"stops for an exception: ['admit', '{CHECK}']" in result.checks[1].detail

    def test_the_filter_cleared_again_before_the_resume(self):
        trace = Run()
        trace.stop_at_the_start()
        trace.exception_breakpoints(["raised"])
        trace.exception_breakpoints([])
        trace.resume()
        trace.stop_at_the_raise()
        trace.read_the_value()
        trace.submit(EXPECTED)
        result = score(trace)
        assert checks(result) == [False, True]
        assert "filters at the resume: []" in result.checks[0].detail

    def test_another_filter(self):
        trace = Run()
        trace.stop_at_the_start()
        trace.exception_breakpoints(["uncaught"])
        trace.resume()
        trace.stop_at_the_raise()
        trace.read_the_value()
        trace.submit(EXPECTED)
        assert checks(score(trace)) == [False, True]

    def test_a_filter_call_that_failed(self):
        trace = Run()
        trace.stop_at_the_start()
        trace.failed("set_exception_breakpoints", {"filters": ["raised"]}, "DAP setExceptionBreakpoints failed")
        trace.resume()
        trace.stop_at_the_raise()
        trace.read_the_value()
        trace.submit(EXPECTED)
        result = score(trace)
        assert checks(result) == [False, True]
        assert "no filter was set before the resume" in result.checks[0].detail

    def test_the_filter_of_another_session(self):
        other = Run("session-0")
        other.create([START])
        other.exception_breakpoints(["raised"])
        trace = Run()
        trace.calls = other.calls
        trace.stop_at_the_start()
        trace.resume()
        trace.stop_at_the_raise()
        trace.read_the_value()
        trace.submit(EXPECTED)
        assert checks(score(trace)) == [False, True]

    def test_the_first_stop_missed_and_the_report_made_from_the_second(self):
        """In `admit` the value is in `adjusted`.  It is the same number, and it is not the parameter of the check."""
        trace = Run()
        trace.stop_at_the_start()
        trace.run_to_the_exception()
        trace.resume()
        trace.stop_in_admit()
        trace.evaluate("adjusted", str(VALUE))
        trace.submit(EXPECTED)
        result = score(trace)
        # The program was paused in the function that raises, so its name was there to see.
        assert result.answers == {"raising_function": OBSERVED, "value": NOT_OBSERVED}
        assert checks(result) == [True, True]
        assert not read_at_the_exception(result)
        assert (result.correctness, result.mechanic, result.passed) == (0.75, 0.0, False)

    def test_the_value_read_in_the_frame_of_the_caller(self):
        trace = Run()
        trace.stop_at_the_start()
        trace.run_to_the_exception()
        trace.evaluate("value", str(VALUE), frame_id=ADMIT_FRAME)
        trace.submit(EXPECTED)
        assert score(trace).answers == {"raising_function": OBSERVED, "value": NOT_OBSERVED}

    def test_the_value_worked_out_from_the_readings(self):
        """The readings are read at the first stop, and the checks are done by hand."""
        trace = Run()
        trace.stop_at_the_start()
        trace.evaluate("readings", str(READINGS), frame_id=FRAME)
        trace.submit(EXPECTED)
        result = score(trace)
        assert result.answers == dict.fromkeys(EXPECTED, NOT_OBSERVED)
        assert checks(result) == [False, False]
        assert (result.correctness, result.passed) == (0.5, False)

    def test_a_stop_in_the_check_for_a_reading_that_passes(self):
        """A breakpoint on the first line of the check stops for every reading that it gets.  That is not where it raises."""
        trace = Run()
        trace.stop_at_the_start()
        trace.add_breakpoints([RAISE - 1])
        trace.resume()
        trace.stopped(RAISE - 1, function=CHECK, frame_id=RAISING_FRAME)
        trace.evaluate("value", str(VALUE))
        trace.submit(EXPECTED)
        result = score(trace)
        assert result.answers == dict.fromkeys(EXPECTED, NOT_OBSERVED)
        assert checks(result) == [False, False]

    def test_an_exception_stop_in_another_function_first(self):
        trace = Run()
        trace.stop_at_the_start()
        trace.exception_breakpoints(["raised"])
        trace.resume()
        trace.stop_in_admit()
        trace.submit(EXPECTED)
        result = score(trace)
        assert checks(result) == [True, False]
        assert "stops for an exception: ['admit']" in result.checks[1].detail

    def test_the_program_never_stopped(self):
        trace = Run()
        trace.create([START])
        trace.submit(EXPECTED)
        assert checks(score(trace)) == [False, False]


# --- whole runs: Inspect, the runner, the real server and the real debugger ---


def task_of(prompt: str) -> dict:
    return {"cwd": cwd_of(prompt)}


def _to_the_start(task):
    session = (yield call("create_session", script="app.py", cwd=task["cwd"], runner=[], breakpoint_lines=[START]))["session_id"]
    stop = (yield call("wait_for_stopped", session_id=session, timeout=20))["data"]
    return session, stop


def _report_from_the_next_stop(session, stop):
    yield call("continue_execution", session_id=session, thread_id=stop["thread_id"])
    answer = (yield call("wait_for_stopped", session_id=session, timeout=20))["data"]
    if answer["status"] != "stopped":
        yield call("submit_result", raising_function="", value=0)
        return
    value = (yield call("evaluate_expression", session_id=session, frame_id=answer["frame_id"], expression="value"))["data"]["result"]
    yield call("submit_result", raising_function=answer["function"], value=int(value))


def stop_on_the_raised_exception(task):
    """Do what the scenario asks for."""
    session, stop = yield from _to_the_start(task)
    yield call("set_exception_breakpoints", session_id=session, filters=["raised"])
    yield from _report_from_the_next_stop(session, stop)


def look_at_the_readings_first(task):
    """The whole route, after a look at the inputs through a comprehension whose variable has the name of an answer."""
    session, stop = yield from _to_the_start(task)
    looked = yield call("evaluate_expression", session_id=session, frame_id=stop["frame_id"], expression="[value for value in readings if value < 100]")
    assert looked["ok"]
    yield call("set_exception_breakpoints", session_id=session, filters=["raised"])
    yield from _report_from_the_next_stop(session, stop)


def break_on_the_raise_statements(task):
    session, stop = yield from _to_the_start(task)
    yield call("add_breakpoints", session_id=session, lines=sorted(RAISES.values()))
    yield from _report_from_the_next_stop(session, stop)


def set_the_uncaught_filter(task):
    session, stop = yield from _to_the_start(task)
    yield call("set_exception_breakpoints", session_id=session, filters=["uncaught"])
    yield from _report_from_the_next_stop(session, stop)


def test_three_runs_that_do_the_work_pass(server_python, tmp_path):
    outcome = run_scenario(scripted_model(stop_on_the_raised_exception, task_of), server_python, tmp_path, NAME, epochs=3)
    for sample in samples(outcome):
        assert sample.error is None
        result = score_of(sample)
        assert result.value == {"correctness": 1.0, "mechanic": 1.0, "passed": 1.0}
        assert result.metadata["tool_calls"] == 7
    assert len({str(score_of(sample).metadata["expected"]) for sample in samples(outcome)}) == 3
    assert_nothing_is_left(outcome)


def test_a_comprehension_with_the_name_of_an_answer_as_its_variable_takes_nothing_from_the_answer(server_python, tmp_path):
    """Python binds `value` inside the comprehension.  The parameter `value` of the function that raises is read at a later stop, and it is the program's."""
    outcome = run_scenario(scripted_model(look_at_the_readings_first, task_of), server_python, tmp_path, NAME)
    (sample,) = samples(outcome)
    assert sample.error is None
    result = score_of(sample)
    assert result.value == {"correctness": 1.0, "mechanic": 1.0, "passed": 1.0}
    assert result.metadata["answers"] == {"raising_function": 1.0, "value": 1.0}
    assert_nothing_is_left(outcome)


def test_line_breakpoints_on_the_raise_statements_give_the_values_and_not_the_mechanic(server_python, tmp_path):
    outcome = run_scenario(scripted_model(break_on_the_raise_statements, task_of), server_python, tmp_path, NAME)
    (sample,) = samples(outcome)
    result = score_of(sample)
    assert result.metadata["answers"] == ALL_OBSERVED
    assert [check["passed"] for check in result.metadata["checks"]] == [False, False, False, False]
    assert result.value == {"correctness": 1.0, "mechanic": 0.0, "passed": 0.0}
    assert_nothing_is_left(outcome)


def read_at_line_breakpoints_and_set_the_filter_afterwards(task):
    """Stop on the line of the `raise` with a line breakpoint, read the answers there, and only then set the filter and go on to the exception stop."""
    session, stop = yield from _to_the_start(task)
    yield call("add_breakpoints", session_id=session, lines=sorted(RAISES.values()))
    yield call("continue_execution", session_id=session, thread_id=stop["thread_id"])
    at_the_line = (yield call("wait_for_stopped", session_id=session, timeout=20))["data"]
    value = (yield call("evaluate_expression", session_id=session, frame_id=at_the_line["frame_id"], expression="value"))["data"]["result"]
    yield call("set_exception_breakpoints", session_id=session, filters=["raised"])
    yield call("continue_execution", session_id=session, thread_id=stop["thread_id"])
    at_the_exception = (yield call("wait_for_stopped", session_id=session, timeout=20))["data"]
    assert (at_the_line["reason"], at_the_exception["reason"]) == ("breakpoint", "exception")
    assert at_the_line["line"] == at_the_exception["line"]
    yield call("submit_result", raising_function=at_the_line["function"], value=int(value))


def test_the_answers_read_at_a_line_breakpoint_before_the_exception_stop_do_not_pass(server_python, tmp_path):
    """The debugger stops twice on the line of the `raise`: for the breakpoint before the line runs, and for the exception when it does."""
    outcome = run_scenario(scripted_model(read_at_line_breakpoints_and_set_the_filter_afterwards, task_of), server_python, tmp_path, NAME)
    (sample,) = samples(outcome)
    assert sample.error is None
    result = score_of(sample)
    assert result.metadata["answers"] == ALL_OBSERVED
    assert [check["passed"] for check in result.metadata["checks"]] == [True, True, False, False]
    assert result.value == {"correctness": 1.0, "mechanic": 0.0, "passed": 0.0}
    assert_nothing_is_left(outcome)


def read_after_two_steps_and_set_the_filter_afterwards(task):
    """Come to the line of the `raise` with a breakpoint at the call and two steps, read the answers there, and only then set the filter."""
    session, stop = yield from _to_the_start(task)
    # The condition holds for the reading that a check rejects.
    fails = "(adjusted % 3 == 0 and adjusted < FLOOR) or (adjusted % 3 == 1 and adjusted > CEILING) or (adjusted % 3 == 2 and adjusted % GAP == 0)"
    yield call("add_breakpoints", session_id=session, lines=[IN_ADMIT], conditions={str(IN_ADMIT): fails})
    stops = []
    for resume in ("continue_execution", "step_in", "step_over"):
        yield call(resume, session_id=session, thread_id=stop["thread_id"])
        stops.append((yield call("wait_for_stopped", session_id=session, timeout=20))["data"])
    on_the_line = stops[-1]
    value = (yield call("evaluate_expression", session_id=session, frame_id=on_the_line["frame_id"], expression="value"))["data"]["result"]
    yield call("set_exception_breakpoints", session_id=session, filters=["raised"])
    yield call("continue_execution", session_id=session, thread_id=stop["thread_id"])
    at_the_exception = (yield call("wait_for_stopped", session_id=session, timeout=20))["data"]
    assert [entry["reason"] for entry in (*stops, at_the_exception)] == ["breakpoint", "step", "step", "exception"]
    assert on_the_line["line"] == at_the_exception["line"]
    yield call("submit_result", raising_function=on_the_line["function"], value=int(value))


def test_the_answers_read_after_two_steps_before_the_exception_stop_do_not_pass(server_python, tmp_path):
    """No line breakpoint is in a check here.  The run has its answers before the filter is set, and reads nothing at the stop for the exception."""
    outcome = run_scenario(scripted_model(read_after_two_steps_and_set_the_filter_afterwards, task_of), server_python, tmp_path, NAME)
    (sample,) = samples(outcome)
    assert sample.error is None
    result = score_of(sample)
    assert result.metadata["answers"] == ALL_OBSERVED
    assert [check["passed"] for check in result.metadata["checks"]] == [True, True, True, False]
    assert result.value == {"correctness": 1.0, "mechanic": 0.0, "passed": 0.0}
    assert_nothing_is_left(outcome)


def test_the_uncaught_filter_does_not_stop_for_an_exception_that_the_program_catches(server_python, tmp_path):
    outcome = run_scenario(scripted_model(set_the_uncaught_filter, task_of), server_python, tmp_path, NAME)
    (sample,) = samples(outcome)
    result = score_of(sample)
    assert result.metadata["answers"] == dict.fromkeys(EXPECTED, WRONG)
    assert [check["detail"] for check in result.metadata["checks"]] == ["the program did not stop for an exception"] * 2 + [
        "",
        "the debugger reported nothing for `value` at that stop",
    ]
    assert result.value == {"correctness": 0.0, "mechanic": 0.0, "passed": 0.0}
    assert_nothing_is_left(outcome)
