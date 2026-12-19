"""The scenario `step-in-cross-file`: its inputs, its prompt, what its scorer credits, and whole runs against the real server."""

import ast
import json
import subprocess
import sys
from pathlib import Path

import pytest

from debug_evals.cli import REPOSITORY
from debug_evals.markers import resolve_markers
from debug_evals.runner.task import submit_tool
from debug_evals.runner.workdir import prepare
from debug_evals.scenarios import SCENARIOS, step_in_cross_file
from debug_evals.scenarios.base import FIXTURES, INPUTS_FILE
from debug_evals.scoring.score import NOT_OBSERVED, OBSERVED, WRONG, RunScore, credited_timeline, score_run
from tests.builder import FRAME, LOCALS, TraceBuilder
from tests.scripted import call, cwd_of, scripted_model
from tests.whole_runs import assert_nothing_is_left, run_scenario, samples, score_of


NAME = "step-in-cross-file"
SEED = 20261211
DIRECTORY = Path("/work/program")
PROGRAM = str(DIRECTORY / step_in_cross_file.PROGRAM)
HELPER = str(DIRECTORY / step_in_cross_file.HELPER)
FIXTURE = FIXTURES / step_in_cross_file.FIXTURE

CALL = resolve_markers(FIXTURE / step_in_cross_file.PROGRAM, ["CALL"])["CALL"]
# For each function of the helper file: the line of its body, where `step_in` stops.
BODIES = {node.name: node.body[0].lineno for node in ast.parse((FIXTURE / step_in_cross_file.HELPER).read_text()).body if isinstance(node, ast.FunctionDef)}

INSTANCE = step_in_cross_file.instance(SEED, DIRECTORY)
EXPECTED = {answer.name: answer.expected for answer in INSTANCE.answers}
SAMPLES = step_in_cross_file._draw(SEED)  # noqa: SLF001
STATE = step_in_cross_file.call_state(SAMPLES)
CALLEE: str = STATE["callee"]  # type: ignore[assignment]
FRAMES: list[str] = EXPECTED["frames"]

ALL_OBSERVED = dict.fromkeys(EXPECTED, OBSERVED)
INSIDE = 6


class Run(TraceBuilder):
    """A hand-written run of the scenario."""

    def __init__(self, session: str = "session-1") -> None:
        super().__init__(PROGRAM, session)

    def stop_at_the_call(self) -> None:
        self.create([CALL])
        self.stopped(CALL, function="apply")

    def stop_inside(self, *, reason: str = "step", function: str = CALLEE) -> None:
        self.stopped(BODIES[function], reason=reason, function=function, file=HELPER, frame_id=INSIDE)

    def step_in(self) -> None:
        self.resume("step_in")
        self.stop_inside()

    def read_the_arguments(self) -> None:
        self.evaluate("(amount, steps)", f"({EXPECTED['amount']}, {EXPECTED['steps']})")

    def read_the_stack(self, names: list[str] | None = None) -> None:
        names = FRAMES if names is None else names
        self.stack([(name, HELPER if position == 0 else PROGRAM) for position, name in enumerate(names)])


def good_run() -> Run:
    """The run that the scenario asks for, up to the submission."""
    trace = Run()
    trace.stop_at_the_call()
    trace.step_in()
    trace.read_the_arguments()
    trace.read_the_stack()
    return trace


def score(trace: TraceBuilder) -> RunScore:
    timeline, submission = credited_timeline(trace.calls)
    return score_run(INSTANCE.answers, INSTANCE.mechanic(timeline), timeline, submission)


def checks(result: RunScore) -> list[bool]:
    """The first three mechanic checks: the stop at the call, the step into the other file, and the stack trace read there."""
    assert len(result.checks) == 4
    return [check.passed for check in result.checks[:3]]


def kept_out_of_the_helper(result: RunScore) -> bool:
    """The fourth mechanic check: no breakpoint in the other file."""
    return result.checks[3].passed


class TestScenario:
    def test_it_is_registered_under_its_name(self):
        assert SCENARIOS[NAME] is step_in_cross_file.SCENARIO
        assert SCENARIOS[NAME].style == "contract"

    def test_a_seed_gives_the_same_inputs_again_and_another_seed_others(self):
        assert step_in_cross_file.inputs(SEED) == step_in_cross_file.inputs(SEED) == {"samples": SAMPLES}
        assert step_in_cross_file.inputs(SEED) != step_in_cross_file.inputs(SEED + 1)

    def test_the_seeds_reach_every_function_and_both_chains_of_calls(self):
        states = [step_in_cross_file.call_state(step_in_cross_file._draw(seed)) for seed in range(200)]  # noqa: SLF001
        assert {state["callee"] for state in states} == set(step_in_cross_file.RULES) == set(BODIES)
        assert {len(state["frames"]) for state in states} == {5, 6}  # type: ignore[arg-type]

    def test_the_expected_values_are_what_the_real_program_does(self):
        """Run the fixture's `main` on the inputs of several seeds, and record the call into the helper file."""
        code = (
            "import json, sys\n"
            "sys.path.insert(0, '.')\n"
            "import app, rules\n"
            "seen = {}\n"
            "def tracer(frame, event, argument):\n"
            "    if event == 'call' and frame.f_code.co_filename == rules.__file__ and frame.f_code.co_name != '<module>':\n"
            "        names, caller = [], frame\n"
            "        while caller is not None and caller.f_code.co_filename != '<string>':\n"
            "            names.append(caller.f_code.co_name)\n"
            "            caller = caller.f_back\n"
            "        seen.update(callee=frame.f_code.co_name, amount=frame.f_locals['amount'], steps=frame.f_locals['steps'], frames=names)\n"
            "sys.settrace(tracer)\n"
            "app.main()\n"
            "sys.settrace(None)\n"
            "print(json.dumps(seen))\n"
        )
        for seed in (SEED, SEED + 1, SEED + 2, SEED + 3):
            directory = prepare(step_in_cross_file.SCENARIO, seed)
            try:
                result = subprocess.run([sys.executable, "-c", code], cwd=directory.program, capture_output=True, text=True, check=True)
            finally:
                directory.remove()
            seen = json.loads(result.stdout.splitlines()[-1])
            # Under the debugger the bottom frame is the module of the script; here `main` was called from a string.
            seen["frames"].append("<module>")
            assert seen == step_in_cross_file.call_state(step_in_cross_file._draw(seed)), seed  # noqa: SLF001

    def test_the_program_runs_once_on_its_inputs_and_removes_them(self):
        directory = prepare(step_in_cross_file.SCENARIO, SEED)
        try:
            assert json.loads((directory.program / INPUTS_FILE).read_text()) == {"samples": SAMPLES}
            first = subprocess.run([sys.executable, "app.py"], cwd=directory.program, capture_output=True, text=True, check=False)
            assert first.stdout == "applied: True\n"
            assert not (directory.program / INPUTS_FILE).exists()
            second = subprocess.run([sys.executable, "app.py"], cwd=directory.program, capture_output=True, text=True, check=False)
            assert "FileNotFoundError" in second.stderr
        finally:
            directory.remove()

    def test_the_prompt_says_how_to_launch_and_what_to_do_and_shows_both_files(self):
        prompt = INSTANCE.prompt
        for text in (
            '`script`: "app.py"',
            f'`cwd`: "{DIRECTORY}"',
            "`runner`: []",
            f"`breakpoint_lines`: [{CALL}]",
            "Step into the call with `step_in`. Do not set a breakpoint in `rules.py`.",
            "down to `<module>`",
            "started only once",
            "`app.py`:\n\n```\n",
            "`rules.py`:\n\n```\n",
            f"{CALL} |     return rule(base * 3 + spread, spread % 7 + 2)  # BP:CALL",
            f"{BODIES['narrow']:>2} |     return max(amount - steps * 5, 0)",
        ):
            assert text in prompt, text

    def test_the_prompt_has_no_path_but_the_directory_no_input_and_no_unfilled_field(self):
        prompt = INSTANCE.prompt
        assert "/" not in prompt.replace(str(DIRECTORY), "").replace("# BP:", "")
        assert str(REPOSITORY) not in step_in_cross_file.instance(SEED, REPOSITORY / "evals").prompt.replace(str(REPOSITORY / "evals"), "")
        assert str(SAMPLES) not in prompt
        assert "{" not in prompt
        assert "}" not in prompt

    def test_the_submit_tool_takes_two_integers_and_a_list_of_strings(self):
        tool = submit_tool(INSTANCE.answers)
        properties = tool.parameters.properties
        assert {name: parameter.type for name, parameter in properties.items()} == {"amount": "integer", "steps": "integer", "frames": "array"}
        assert properties["frames"].items is not None
        assert properties["frames"].items.type == "string"


class TestCredit:
    """Runs that did the work."""

    def test_the_run_that_the_prompt_describes(self):
        trace = good_run()
        trace.submit(EXPECTED)
        result = score(trace)
        assert result.answers == ALL_OBSERVED
        assert checks(result) == [True, True, True]
        assert kept_out_of_the_helper(result)
        assert result.checks[3].detail == ""
        assert (result.correctness, result.mechanic, result.passed) == (1.0, 1.0, True)

    def test_the_arguments_from_the_locals_scope(self):
        trace = Run()
        trace.stop_at_the_call()
        trace.step_in()
        trace.scopes()
        trace.variables(LOCALS, {"amount": str(EXPECTED["amount"]), "steps": str(EXPECTED["steps"])})
        trace.read_the_stack()
        trace.submit(EXPECTED)
        assert score(trace).passed

    def test_the_frames_submitted_as_the_text_of_a_list(self):
        trace = good_run()
        trace.submit({**EXPECTED, "frames": json.dumps(FRAMES)})
        assert score(trace).passed

    @pytest.mark.parametrize(("start", "thread", "credit"), [(2, 1, OBSERVED), (1, 1, OBSERVED), (3, 1, NOT_OBSERVED), (2, 2, NOT_OBSERVED)])
    def test_stack_pages_need_every_frame_of_the_same_thread(self, start, thread, credit):
        trace = Run()
        trace.stop_at_the_call()
        trace.step_in()
        trace.read_the_arguments()
        frames = [(name, HELPER if i == 0 else PROGRAM) for i, name in enumerate(FRAMES)]
        trace.stack(frames, start_frame=start, thread_id=thread)
        trace.stack(frames, frame_count=2)
        trace.submit(EXPECTED)
        assert score(trace).answers["frames"] == credit

    def test_a_prefix_proves_the_top_frame_but_not_the_whole_stack(self):
        trace = Run()
        trace.stop_at_the_call()
        trace.step_in()
        trace.read_the_arguments()
        trace.stack([(name, HELPER) for name in [*FRAMES, "extra"]], frame_count=len(FRAMES))
        trace.submit(EXPECTED)
        result = score(trace)
        assert checks(result) == [True, True, True]
        assert result.answers["frames"] == NOT_OBSERVED

    def test_the_start_of_a_later_page_is_not_the_top_frame(self):
        trace = Run()
        trace.stop_at_the_call()
        trace.step_in()
        trace.read_the_arguments()
        trace.stack([("nested", HELPER), *((name, HELPER) for name in FRAMES)], start_frame=1)
        trace.submit(EXPECTED)
        result = score(trace)
        assert result.answers["frames"] == NOT_OBSERVED
        assert checks(result) == [True, True, False]

    def test_the_stack_read_twice(self):
        trace = good_run()
        trace.read_the_stack()
        trace.submit(EXPECTED)
        assert score(trace).passed


class TestNoCredit:
    """Runs that must not pass."""

    def test_no_submission(self):
        result = score(good_run())
        assert result.answers == dict.fromkeys(EXPECTED, WRONG)
        assert not result.passed

    @pytest.mark.parametrize(
        "frames",
        [FRAMES[:-1], list(reversed(FRAMES)), FRAMES[:1], [*FRAMES, "<module>"], ["apply", *FRAMES[1:]], ", ".join(FRAMES)],
        ids=["without the module", "bottom first", "the top only", "one too many", "another top", "not a list"],
    )
    def test_other_frames_than_the_stack_has(self, frames):
        trace = good_run()
        trace.submit({**EXPECTED, "frames": frames})
        result = score(trace)
        assert result.answers == {"amount": OBSERVED, "steps": OBSERVED, "frames": WRONG}
        assert not result.passed

    def test_a_breakpoint_in_the_helper_and_no_step(self):
        """The values are the real ones.  The scenario is about `step_in`, and the reason of the stop decides."""
        trace = Run()
        trace.stop_at_the_call()
        trace.add_breakpoints(list(BODIES.values()), file=HELPER)
        trace.resume()
        trace.stop_inside(reason="breakpoint")
        trace.read_the_arguments()
        trace.read_the_stack()
        trace.submit(EXPECTED)
        result = score(trace)
        assert result.answers == ALL_OBSERVED
        assert checks(result) == [True, False, False]
        assert "`continue_execution` led to the stop in `rules.py`, not `step_in`" in result.checks[1].detail
        assert not kept_out_of_the_helper(result)
        assert (result.correctness, result.mechanic, result.passed) == (1.0, 0.0, False)

    def test_a_breakpoint_in_the_helper_and_a_step_in_that_does_not_enter_it(self):
        """The program is already in the helper when `step_in` is called there, and leaves it."""
        trace = Run()
        trace.stop_at_the_call()
        trace.add_breakpoints(list(BODIES.values()), file=HELPER)
        trace.resume()
        trace.stop_inside(reason="breakpoint")
        trace.read_the_arguments()
        trace.read_the_stack()
        trace.resume("step_in")
        trace.stopped(CALL, function="apply", reason="step")
        trace.submit(EXPECTED)
        result = score(trace)
        assert checks(result) == [True, False, False]

    def test_a_step_in_onto_a_breakpoint_of_the_helper(self):
        """The prompt forbids the breakpoint.  With it, the debugger gives `breakpoint` as the reason of the stop."""
        trace = Run()
        trace.stop_at_the_call()
        trace.add_breakpoints(list(BODIES.values()), file=HELPER)
        trace.resume("step_in")
        trace.stop_inside(reason="breakpoint")
        trace.read_the_arguments()
        trace.read_the_stack()
        trace.submit(EXPECTED)
        result = score(trace)
        assert checks(result) == [True, False, False]
        assert "has the reason `breakpoint`, not `step`" in result.checks[1].detail
        assert not kept_out_of_the_helper(result)

    def test_a_breakpoint_in_the_helper_set_after_the_step(self):
        """The check is about the whole session, as the prompt is: a breakpoint there after the step counts too."""
        trace = Run()
        trace.stop_at_the_call()
        trace.step_in()
        trace.read_the_arguments()
        trace.read_the_stack()
        trace.add_breakpoints([BODIES[CALLEE]], file=HELPER)
        trace.submit(EXPECTED)
        result = score(trace)
        assert checks(result) == [True, True, True]
        assert not kept_out_of_the_helper(result)
        assert (result.correctness, result.mechanic, result.passed) == (1.0, 0.0, False)

    def test_a_breakpoint_in_another_function_of_the_helper(self):
        """The step does not land on it, so the stop is a step.  The run set what the prompt forbids all the same."""
        other = next(line for name, line in BODIES.items() if name != CALLEE)
        trace = Run()
        trace.stop_at_the_call()
        trace.add_breakpoints([other], file=HELPER)
        trace.step_in()
        trace.read_the_arguments()
        trace.read_the_stack()
        trace.submit(EXPECTED)
        result = score(trace)
        assert result.answers == ALL_OBSERVED
        assert checks(result) == [True, True, True]
        assert not kept_out_of_the_helper(result)
        assert result.checks[3].detail == f"breakpoints in `rules.py`, on the lines {[other]}"
        assert (result.correctness, result.mechanic, result.passed) == (1.0, 0.0, False)

    @pytest.mark.parametrize("name", step_in_cross_file.RULES)
    def test_a_function_breakpoint_in_the_helper_counts_even_after_clearing(self, name):
        trace = Run()
        trace.stop_at_the_call()
        trace.set_function_breakpoints([name])
        trace.set_function_breakpoints([])
        trace.step_in()
        trace.read_the_arguments()
        trace.read_the_stack()
        trace.submit(EXPECTED)
        result = score(trace)
        assert checks(result) == [True, True, True]
        assert not kept_out_of_the_helper(result)
        assert name in result.checks[3].detail
        assert not result.passed

    def test_only_successful_helper_selections_in_this_session_count(self):
        other = Run("session-0")
        other.stop_at_the_call()
        other.set_function_breakpoints(["widen"])
        trace = good_run()
        trace.calls[:0] = other.calls
        trace.failed("set_function_breakpoints", {"names": ["narrow"]}, "rejected")
        trace.set_function_breakpoints(["apply"])
        trace.submit(EXPECTED)
        assert score(trace).passed

    def test_restored_helper_function_breakpoints_count(self):
        trace = good_run()
        startup = trace.calls[0].data
        assert isinstance(startup, dict)
        startup["function_results"] = [{"name": "wrap", "verified": True}]
        trace.submit(EXPECTED)
        assert not kept_out_of_the_helper(score(trace))

    def test_another_breakpoint_in_the_program_is_allowed(self):
        trace = Run()
        trace.stop_at_the_call()
        trace.add_breakpoints([CALL + 5])
        trace.step_in()
        trace.read_the_arguments()
        trace.read_the_stack()
        trace.submit(EXPECTED)
        result = score(trace)
        assert checks(result) == [True, True, True]
        assert kept_out_of_the_helper(result)
        assert result.passed

    def test_a_breakpoint_in_the_helper_of_another_session(self):
        """Each session is judged by what it did itself."""
        other = Run("session-0")
        other.stop_at_the_call()
        other.add_breakpoints(list(BODIES.values()), file=HELPER)
        trace = good_run()
        trace.calls[:0] = other.calls
        trace.submit(EXPECTED)
        result = score(trace)
        assert checks(result) == [True, True, True]
        assert kept_out_of_the_helper(result)
        assert result.passed

    def test_step_over_does_not_enter_the_helper(self):
        trace = Run()
        trace.stop_at_the_call()
        trace.resume("step_over")
        trace.stopped(CALL + 5, function="direct", reason="step")
        trace.read_the_stack(FRAMES[2:])
        trace.submit(EXPECTED)
        result = score(trace)
        assert result.answers == dict.fromkeys(EXPECTED, NOT_OBSERVED)
        assert checks(result) == [True, False, False]
        assert "no stop in `rules.py`" in result.checks[1].detail

    def test_the_step_made_from_another_line_than_the_call(self):
        trace = Run()
        trace.create([CALL - 1])
        trace.stopped(CALL - 1, function="apply")
        trace.resume("step_over")
        trace.stopped(CALL, function="apply", reason="step")
        trace.step_in()
        trace.read_the_arguments()
        trace.read_the_stack()
        trace.submit(EXPECTED)
        result = score(trace)
        assert result.answers == ALL_OBSERVED
        # The stop at the call was not at a breakpoint.  The step from it is still the step that was asked for.
        assert checks(result) == [False, True, True]
        assert not result.passed

    def test_a_step_in_from_another_stop_than_the_one_at_the_call(self):
        trace = Run()
        trace.stop_at_the_call()
        trace.resume("step_over")
        trace.stopped(CALL + 1, function="apply", reason="step")
        trace.step_in()
        trace.read_the_arguments()
        trace.read_the_stack()
        trace.submit(EXPECTED)
        result = score(trace)
        assert checks(result) == [True, False, False]
        assert result.checks[1].detail == "the stop in `rules.py` did not follow the stop at the call"

    def test_the_arguments_worked_out_at_the_call(self):
        trace = Run()
        trace.stop_at_the_call()
        trace.evaluate("(base * 3 + spread, spread % 7 + 2)", f"({EXPECTED['amount']}, {EXPECTED['steps']})")
        trace.step_in()
        trace.read_the_stack()
        trace.submit(EXPECTED)
        result = score(trace)
        assert result.answers == {"amount": NOT_OBSERVED, "steps": NOT_OBSERVED, "frames": OBSERVED}
        assert checks(result) == [True, True, True]
        assert result.correctness == pytest.approx(2 / 3)
        assert not result.passed

    def test_the_arguments_read_in_the_frame_of_the_caller(self):
        trace = Run()
        trace.stop_at_the_call()
        trace.step_in()
        trace.evaluate("(amount, steps)", f"({EXPECTED['amount']}, {EXPECTED['steps']})", frame_id=FRAME)
        trace.read_the_stack()
        trace.submit(EXPECTED)
        assert score(trace).answers == {"amount": NOT_OBSERVED, "steps": NOT_OBSERVED, "frames": OBSERVED}

    def test_the_frames_taken_from_the_stop_and_the_source(self):
        """The stop names the function, and the rest can be read off the program.  The stack trace was asked for."""
        trace = Run()
        trace.stop_at_the_call()
        trace.step_in()
        trace.read_the_arguments()
        trace.submit(EXPECTED)
        result = score(trace)
        assert result.answers == {"amount": OBSERVED, "steps": OBSERVED, "frames": NOT_OBSERVED}
        assert checks(result) == [True, True, False]
        assert not result.passed

    def test_the_stack_read_at_the_call_and_not_in_the_helper(self):
        trace = Run()
        trace.stop_at_the_call()
        trace.read_the_stack(FRAMES[1:])
        trace.step_in()
        trace.read_the_arguments()
        trace.submit(EXPECTED)
        result = score(trace)
        assert result.answers["frames"] == NOT_OBSERVED
        assert checks(result) == [True, True, False]

    def test_the_stack_read_after_the_program_left_the_helper(self):
        trace = Run()
        trace.stop_at_the_call()
        trace.step_in()
        trace.read_the_arguments()
        trace.resume("step_out")
        trace.stopped(CALL, function="apply", reason="step")
        trace.read_the_stack(FRAMES[1:])
        trace.submit(EXPECTED)
        result = score(trace)
        assert result.answers["frames"] == NOT_OBSERVED
        assert checks(result) == [True, True, False]

    def test_a_stack_trace_whose_top_frame_is_in_another_file(self):
        trace = Run()
        trace.stop_at_the_call()
        trace.step_in()
        trace.read_the_arguments()
        trace.stack([(name, PROGRAM) for name in FRAMES])
        trace.submit(EXPECTED)
        result = score(trace)
        assert checks(result) == [True, True, False]

    def test_a_failed_stack_trace_call(self):
        trace = Run()
        trace.stop_at_the_call()
        trace.step_in()
        trace.read_the_arguments()
        trace.failed("get_stack_trace", {"thread_id": 1}, f"frames: {FRAMES}")
        trace.submit(EXPECTED)
        result = score(trace)
        assert result.answers["frames"] == NOT_OBSERVED
        assert checks(result) == [True, True, False]

    def test_the_program_never_stopped(self):
        trace = Run()
        trace.create([CALL])
        trace.submit(EXPECTED)
        result = score(trace)
        assert checks(result) == [False, False, False]
        assert "there was no such stop" in result.checks[2].detail


# --- whole runs: Inspect, the runner, the real server and the real debugger ---


def task_of(prompt: str) -> dict:
    return {"cwd": cwd_of(prompt)}


def _read_and_submit(session, stop):
    values = (yield call("evaluate_expression", session_id=session, frame_id=stop["frame_id"], expression="(amount, steps)"))["data"]["result"]
    frames = (yield call("get_stack_trace", session_id=session, thread_id=stop["thread_id"]))["data"]["body"]["stackFrames"]
    amount, steps = (int(part) for part in values.strip("()").split(","))
    yield call("submit_result", amount=amount, steps=steps, frames=[frame["name"] for frame in frames])


def step_in_and_read(task):
    """Do what the scenario asks for."""
    session = (yield call("create_session", script="app.py", cwd=task["cwd"], runner=[], breakpoint_lines=[CALL]))["session_id"]
    stop = (yield call("wait_for_stopped", session_id=session, timeout=20))["data"]
    yield call("step_in", session_id=session, thread_id=stop["thread_id"])
    inside = (yield call("wait_for_stopped", session_id=session, timeout=20))["data"]
    yield from _read_and_submit(session, inside)


def _break_in_the_helper(task, resume: str):
    session = (yield call("create_session", script="app.py", cwd=task["cwd"], runner=[], breakpoint_lines=[CALL]))["session_id"]
    stop = (yield call("wait_for_stopped", session_id=session, timeout=20))["data"]
    yield call("add_breakpoints", session_id=session, lines=sorted(BODIES.values()), file="rules.py")
    yield call(resume, session_id=session, thread_id=stop["thread_id"])
    inside = (yield call("wait_for_stopped", session_id=session, timeout=20))["data"]
    yield from _read_and_submit(session, inside)


def continue_to_a_breakpoint_in_the_helper(task):
    yield from _break_in_the_helper(task, "continue_execution")


def step_in_onto_a_breakpoint_in_the_helper(task):
    yield from _break_in_the_helper(task, "step_in")


def test_three_runs_that_do_the_work_pass(server_python, tmp_path):
    """Three seeds: the function that is entered and the chain of calls are not the same in every run."""
    outcome = run_scenario(scripted_model(step_in_and_read, task_of), server_python, tmp_path, NAME, epochs=3)
    for sample in samples(outcome):
        assert sample.error is None
        result = score_of(sample)
        assert result.value == {"correctness": 1.0, "mechanic": 1.0, "passed": 1.0}
        assert result.metadata["tool_calls"] == 7
    assert len({str(score_of(sample).metadata["expected"]) for sample in samples(outcome)}) == 3
    assert_nothing_is_left(outcome)


def test_a_breakpoint_in_the_helper_gives_the_values_and_not_the_mechanic(server_python, tmp_path):
    outcome = run_scenario(scripted_model(continue_to_a_breakpoint_in_the_helper, task_of), server_python, tmp_path, NAME)
    (sample,) = samples(outcome)
    result = score_of(sample)
    assert result.metadata["answers"] == ALL_OBSERVED
    assert [check["passed"] for check in result.metadata["checks"]] == [True, False, False, False]
    assert result.value == {"correctness": 1.0, "mechanic": 0.0, "passed": 0.0}
    assert_nothing_is_left(outcome)


def test_a_step_onto_a_breakpoint_has_the_reason_breakpoint(server_python, tmp_path):
    """Why the prompt forbids a breakpoint in the helper: with one, the debugger does not call the stop a step."""
    outcome = run_scenario(scripted_model(step_in_onto_a_breakpoint_in_the_helper, task_of), server_python, tmp_path, NAME)
    (sample,) = samples(outcome)
    result = score_of(sample)
    assert result.metadata["answers"] == ALL_OBSERVED
    assert [check["passed"] for check in result.metadata["checks"]] == [True, False, False, False]
    assert result.metadata["checks"][1]["detail"] == "the stop in `rules.py` has the reason `breakpoint`, not `step`"
    assert_nothing_is_left(outcome)


def break_in_one_function_of_the_helper_and_step_in(task):
    """Set a breakpoint in one of the three functions of the helper, which the prompt forbids, and step in."""
    session = (yield call("create_session", script="app.py", cwd=task["cwd"], runner=[], breakpoint_lines=[CALL]))["session_id"]
    stop = (yield call("wait_for_stopped", session_id=session, timeout=20))["data"]
    yield call("add_breakpoints", session_id=session, lines=[BODIES["widen"]], file="rules.py")
    yield call("step_in", session_id=session, thread_id=stop["thread_id"])
    inside = (yield call("wait_for_stopped", session_id=session, timeout=20))["data"]
    yield from _read_and_submit(session, inside)


def test_a_breakpoint_in_one_function_of_the_helper_passes_in_no_run(server_python, tmp_path):
    """The step lands on the breakpoint only in the run that calls that function.  In the others the stop is a step, and the breakpoint was set all the same."""
    outcome = run_scenario(scripted_model(break_in_one_function_of_the_helper_and_step_in, task_of), server_python, tmp_path, NAME, epochs=3)
    steps = set()
    for sample in samples(outcome):
        assert sample.error is None
        result = score_of(sample)
        assert result.metadata["answers"] == ALL_OBSERVED
        passed = [check["passed"] for check in result.metadata["checks"]]
        assert passed in ([True, True, True, False], [True, False, False, False])
        assert result.value == {"correctness": 1.0, "mechanic": 0.0, "passed": 0.0}
        steps.add(passed[1])
    assert steps == {True, False}
    assert_nothing_is_left(outcome)
