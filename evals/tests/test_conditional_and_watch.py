"""The scenario `conditional-and-watch`: its inputs, its prompt, and what its scorer credits.

The scorer tests feed it hand-written traces.  The negative ones are the
known ways to get credit without doing the work.
"""

import importlib.util
import json
import random
import subprocess
import sys

import pytest

from debug_evals.cli import REPOSITORY
from debug_evals.runner.task import sample_seed, submit_tool
from debug_evals.runner.workdir import prepare
from debug_evals.scenarios import SCENARIOS, conditional_and_watch, get
from debug_evals.scenarios.base import FIXTURES, HOW_TO_READ, INPUTS_FILE
from debug_evals.scoring.score import NOT_OBSERVED, OBSERVED, WRONG, RunScore, credited_timeline, score_run
from tests.builder import FRAME, GLOBALS, LOCALS, OUTER_FRAME
from tests.traces import (
    CONDITION,
    DIRECTORY,
    EXPECTED,
    INSTANCE,
    LOOP,
    OTHER_FILE,
    READINGS,
    SEED,
    START,
    START_VALUE,
    STATE,
    TARGET,
    WATCH,
    Trace,
    good_run,
)


FIXTURE_PROGRAM = FIXTURES / conditional_and_watch.FIXTURE / conditional_and_watch.PROGRAM

ALL_OBSERVED = dict.fromkeys(EXPECTED, OBSERVED)
NONE_OBSERVED = dict.fromkeys(EXPECTED, NOT_OBSERVED)


def score(trace: Trace) -> RunScore:
    timeline, submission = credited_timeline(trace.calls)
    return score_run(INSTANCE.answers, INSTANCE.mechanic(timeline), timeline, submission)


def checks(result: RunScore) -> list[bool]:
    """The three mechanic checks: one stop at a breakpoint and none in the loop before it, the condition before the resume, the watch reported."""
    return [check.passed for check in result.checks]


class TestScenario:
    def test_it_is_registered_under_its_name(self):
        assert get("conditional-and-watch") is conditional_and_watch.SCENARIO
        assert SCENARIOS["conditional-and-watch"].style == "contract"
        with pytest.raises(ValueError, match="unknown scenario 'nope'"):
            get("nope")

    def test_a_seed_gives_the_same_inputs_again_and_another_seed_others(self):
        assert conditional_and_watch.inputs(SEED) == conditional_and_watch.inputs(SEED)
        assert conditional_and_watch.inputs(SEED) != conditional_and_watch.inputs(SEED + 1)
        assert conditional_and_watch.inputs(SEED) == {"readings": READINGS, "start": START_VALUE}
        assert TARGET in conditional_and_watch.TARGETS

    def test_the_answers_of_the_target_are_those_of_no_other_iteration(self):
        """The scorer tells by the answers where the program stopped.  The first draw of the two named seeds gives another iteration the same three."""
        for seed in (21922, 257509, *range(2000)):
            readings, start, target = conditional_and_watch.draw(seed)
            answers = [conditional_and_watch.answers_at(readings, start, index) for index in range(len(readings))]
            assert answers.count(answers[target]) == 1, seed

    def test_the_first_draw_of_a_seed_is_taken_when_its_answers_name_the_iteration(self):
        """Drawing again is for the rare seed only: every other seed keeps the inputs that it had."""
        for seed in range(200):
            generator = random.Random(seed)
            readings = [generator.randrange(10, 100) for _ in range(conditional_and_watch.READINGS)]
            start = generator.randrange(100, 1000)
            assert conditional_and_watch.draw(seed) == (readings, start, generator.choice(conditional_and_watch.TARGETS))

    def test_the_seeds_of_the_runs_of_one_base_seed_differ(self):
        seeds = {sample_seed(1, "conditional-and-watch", epoch) for epoch in (1, 2, 3)}
        assert len(seeds) == 3
        assert sample_seed(1, "conditional-and-watch", 1) == sample_seed(1, "conditional-and-watch", 1)
        assert sample_seed(2, "conditional-and-watch", 1) not in seeds

    def test_the_expected_values_are_the_state_of_the_real_loop(self):
        """Run the fixture's `fold` and record its locals on the loop line in every iteration."""
        spec = importlib.util.spec_from_file_location("fixture_app", FIXTURE_PROGRAM)
        assert spec is not None
        assert spec.loader is not None
        fixture = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(fixture)
        assert (fixture.MODULUS, conditional_and_watch.MODULUS) == (9973, 9973)

        seen: list[dict[str, int]] = []

        def tracer(frame, event, argument):
            if frame.f_code.co_name != "fold":
                return None
            if event == "line" and frame.f_lineno == LOOP:
                seen.append({name: frame.f_locals[name] for name in ("index", "reading", "checksum", "peak")})
            return tracer

        sys.settrace(tracer)
        try:
            fixture.fold(list(READINGS), START_VALUE)
        finally:
            sys.settrace(None)

        assert len(seen) == len(READINGS)
        assert seen == [conditional_and_watch.loop_state(READINGS, START_VALUE, index) for index in range(len(READINGS))]
        assert seen[TARGET] == STATE
        assert {"checksum": STATE["checksum"], "peak": STATE["peak"], "watch_value": STATE["reading"] - STATE["peak"]} == EXPECTED

    def test_the_program_runs_once_on_its_inputs_and_removes_them(self):
        directory = prepare(conditional_and_watch.SCENARIO, SEED)
        try:
            assert json.loads((directory.program / INPUTS_FILE).read_text()) == {"readings": READINGS, "start": START_VALUE}
            first = subprocess.run([sys.executable, "app.py"], cwd=directory.program, capture_output=True, text=True, check=False)
            last = conditional_and_watch.loop_state([*READINGS, 0], START_VALUE, len(READINGS))
            assert first.stdout == f"result: {last['checksum'] + last['peak']}\n"
            assert not (directory.program / INPUTS_FILE).exists()
            assert not directory.server_log.is_relative_to(directory.program)

            second = subprocess.run([sys.executable, "app.py"], cwd=directory.program, capture_output=True, text=True, check=False)
            assert second.returncode != 0
            assert "FileNotFoundError" in second.stderr
        finally:
            directory.remove()
        assert not directory.root.exists()

    def test_the_prompt_says_how_to_launch_and_where_to_stop(self):
        prompt = INSTANCE.prompt
        for text in (
            '`script`: "app.py"',
            f'`cwd`: "{DIRECTORY}"',
            "`runner`: []",
            "Give no other argument. The default `python_executable` is the right interpreter here.",
            f"use a conditional breakpoint on line {LOOP}: a breakpoint with a condition, not with a hit count, so that",
            "Do not step through the loop, and do not stop in other iterations.",
            "After every resume and every step, collect the stop with `wait_for_stopped`: a stop that you do not collect counts as a stop in the loop.",
            f"`breakpoint_lines`: [{START}]",
            f"on line {LOOP} in the iteration where `index == {TARGET}`",
            f"the watch expression `{WATCH}`",
            f"Read `checksum` and `peak` at the same stop. {HOW_TO_READ}",
            "started only once",
            f"{LOOP} |         checksum = (checksum * 31 + reading + index) % MODULUS  # BP:LOOP",
            f"{START} |     result = fold(readings, start)  # BP:START",
        ):
            assert text in prompt, text

    def test_the_prompt_names_no_path_but_the_directory_of_the_run(self):
        """A prompt goes to the provider of the model.  It carries no path of the checkout or of an interpreter."""
        outside = INSTANCE.prompt.replace(str(DIRECTORY), "")
        assert "/" not in outside.replace("# BP:", "")
        assert str(REPOSITORY) not in conditional_and_watch.instance(SEED, REPOSITORY / "evals").prompt.replace(str(REPOSITORY / "evals"), "")

    def test_the_lines_of_the_loop_are_those_of_the_for_statement_in_the_program(self):
        assert conditional_and_watch.loop_lines(FIXTURE_PROGRAM, LOOP) == range(LOOP - 1, LOOP + 2)
        assert "for index, reading in enumerate(readings):" in FIXTURE_PROGRAM.read_text().splitlines()[LOOP - 2]
        with pytest.raises(ValueError, match="is in the body of no loop"):
            conditional_and_watch.loop_lines(FIXTURE_PROGRAM, START)
        with pytest.raises(ValueError, match="is in the body of no loop"):
            conditional_and_watch.loop_lines(FIXTURE_PROGRAM, LOOP - 1)

    def test_a_line_in_two_loops_is_in_the_inner_one(self, tmp_path):
        source = tmp_path / "nested.py"
        source.write_text("for row in rows:\n    total = 0\n    for part in row:\n        total += part\n    print(total)\n", encoding="utf-8")
        assert conditional_and_watch.loop_lines(source, 4) == range(3, 5)
        assert conditional_and_watch.loop_lines(source, 5) == range(1, 6)

    def test_the_prompt_has_neither_the_inputs_nor_unfilled_fields(self):
        prompt = INSTANCE.prompt
        assert str(READINGS) not in prompt
        assert str(START_VALUE) not in prompt
        assert "{" not in prompt.replace('f"result: {result}"', "")

    def test_the_submit_tool_takes_the_three_answers_as_integers(self):
        tool = submit_tool(INSTANCE.answers)
        assert tool.name == "submit_result"
        assert {name: parameter.type for name, parameter in tool.parameters.properties.items()} == dict.fromkeys(EXPECTED, "integer")
        assert tool.parameters.required == list(EXPECTED)


class TestCredit:
    """Runs that did the work."""

    def test_the_run_that_the_prompt_describes(self):
        trace = good_run()
        trace.terminate()
        trace.submit_the_expected()
        result = score(trace)
        assert result.answers == ALL_OBSERVED
        assert checks(result) == [True, True, True]
        assert (result.correctness, result.mechanic, result.passed, result.submitted) == (1.0, 1.0, True, True)

    def test_the_locals_reference_of_an_earlier_stop_in_the_same_frame(self):
        """A frame keeps its id and its scope references from one stop in it to the next, and the debugger answers with the values of now."""
        trace = Trace()
        trace.stop_at_the_start()
        trace.resume("step_in")
        trace.stopped(LOOP - 3, reason="step")
        trace.scopes()
        trace.stop_in_the_iteration()
        trace.variables(LOCALS, {name: str(value) for name, value in STATE.items()})
        trace.submit_the_expected()
        result = score(trace)
        assert result.answers == ALL_OBSERVED
        assert checks(result) == [True, True, True]
        assert result.passed

    def test_a_value_read_before_the_agent_assigned_it(self):
        """The first reading is the program's value.  What the agent does to the variable afterwards takes nothing from it."""
        trace = good_run()
        trace.evaluate("(checksum := 0)", "0")
        trace.set_variable("peak", "0")
        trace.submit_the_expected()
        result = score(trace)
        assert result.answers == ALL_OBSERVED
        assert result.passed

    def test_a_look_at_the_readings_with_the_name_of_an_answer_as_the_variable_of_a_comprehension(self):
        """`reading` is in the watch.  The comprehension has a variable of its own with that name, and the one of the frame is as it was."""
        trace = Trace()
        trace.stop_at_the_start()
        trace.evaluate("[reading for reading in readings]", str(list(READINGS)))
        trace.evaluate("[peak for peak in readings if peak > 0]", str(list(READINGS)))
        trace.stop_in_the_iteration()
        trace.read_the_locals()
        trace.submit_the_expected()
        result = score(trace)
        assert result.answers == ALL_OBSERVED
        assert checks(result) == [True, True, True]
        assert result.passed

    def test_another_name_assigned_by_the_agent(self):
        trace = Trace()
        trace.stop_at_the_start()
        trace.evaluate("(scratch := 1)", "1")
        trace.stop_in_the_iteration()
        trace.set_variable("note", "0")
        trace.read_the_locals()
        trace.submit_the_expected()
        result = score(trace)
        assert result.answers == ALL_OBSERVED
        assert result.passed

    def test_a_value_assigned_in_another_session(self):
        other = Trace("session-0")
        other.stop_at_the_start()
        other.evaluate("(checksum := 0)", "0")
        other.evaluate("(peak := 0)", "0")
        trace = good_run()
        trace.calls[:0] = other.calls
        trace.submit_the_expected()
        result = score(trace)
        assert result.answers == ALL_OBSERVED
        assert result.passed

    def test_locals_from_the_locals_scope_and_the_watch_from_evaluate_watches(self):
        trace = Trace()
        trace.stop_at_the_start()
        trace.stop_in_the_iteration(watch=False)
        trace.scopes()
        trace.variables(LOCALS, {name: str(value) for name, value in STATE.items()})
        trace.add_watch()
        trace.evaluate_watches({WATCH: str(EXPECTED["watch_value"])})
        trace.submit_the_expected()
        result = score(trace)
        assert result.answers == ALL_OBSERVED
        assert result.passed

    def test_both_locals_from_one_tuple(self):
        trace = Trace()
        trace.stop_at_the_start()
        trace.stop_in_the_iteration()
        trace.evaluate("(checksum, peak)", f"({EXPECTED['checksum']}, {EXPECTED['peak']})")
        trace.submit_the_expected()
        assert score(trace).answers == ALL_OBSERVED

    def test_both_locals_from_a_tuple_that_also_has_an_object(self):
        """The repr of the object is no literal.  It stands in its own place, and the two numbers are read from theirs."""
        for other in ("<built-in function print>", "<app.Reading object at 0x7f3a2c>", "Reading(index=3, value=41)", "'a, b'"):
            trace = Trace()
            trace.stop_at_the_start()
            trace.stop_in_the_iteration()
            trace.evaluate("(checksum, show, peak)", f"({EXPECTED['checksum']}, {other}, {EXPECTED['peak']})")
            trace.submit_the_expected()
            assert score(trace).answers == ALL_OBSERVED, other

    def test_an_object_in_the_tuple_does_not_stand_in_for_a_local(self):
        """With the object first and one number missing, the count is right and the places are not."""
        trace = Trace()
        trace.stop_at_the_start()
        trace.stop_in_the_iteration()
        trace.evaluate("(show, checksum, peak)", f"(<Box at {EXPECTED['checksum']}, {EXPECTED['peak']}>, 0)")
        trace.submit_the_expected()
        assert score(trace).answers == {"checksum": NOT_OBSERVED, "peak": NOT_OBSERVED, "watch_value": OBSERVED}

    def test_the_watch_written_with_other_spacing(self):
        trace = Trace()
        trace.stop_at_the_start()
        trace.add_breakpoints([LOOP], conditions={str(LOOP): CONDITION})
        trace.add_watch("reading-peak")
        trace.resume()
        trace.stopped(LOOP, watches={"reading-peak": str(EXPECTED["watch_value"])})
        trace.read_the_locals()
        trace.submit_the_expected()
        assert score(trace).passed

    def test_another_condition_that_stops_there_once(self):
        trace = Trace()
        trace.stop_at_the_start()
        trace.stop_in_the_iteration(condition=f"index > {TARGET - 1}")
        trace.read_the_locals()
        trace.submit_the_expected()
        assert score(trace).passed

    def test_the_numbers_submitted_as_text(self):
        trace = good_run()
        trace.submit({name: str(value) for name, value in EXPECTED.items()})
        assert score(trace).passed

    def test_the_best_session_counts(self):
        wrong = Trace("first-try")
        wrong.stop_at_the_start()
        wrong.add_breakpoints([LOOP])
        wrong.resume()
        wrong.stopped(LOOP)
        wrong.terminate()
        right = good_run()
        right.calls[:0] = wrong.calls
        right.submit_the_expected()
        result = score(right)
        assert checks(result) == [True, True, True]
        assert result.passed

    def test_the_locals_read_with_the_id_of_the_stopped_frame(self):
        """The stop names the id of its frame, and the debugger answers `get_variables` for that id with the entries of the Locals scope."""
        trace = Trace()
        trace.stop_at_the_start()
        trace.stop_in_the_iteration()
        trace.variables(FRAME, {name: str(value) for name, value in STATE.items()})
        trace.submit_the_expected()
        result = score(trace)
        assert result.answers == ALL_OBSERVED
        assert result.passed

    def test_an_assignment_inside_a_lambda_stays_inside_it(self):
        """The name is a variable of the lambda.  The one of the frame is as it was."""
        trace = Trace()
        trace.stop_at_the_start()
        trace.stop_in_the_iteration()
        trace.evaluate("(lambda: (peak := 0))()", "0")
        trace.read_the_locals()
        trace.submit_the_expected()
        result = score(trace)
        assert result.answers == ALL_OBSERVED
        assert result.passed

    def test_the_first_stop_of_the_session_left_uncollected(self):
        """The session was created with the breakpoint on the start line.  Its first pause is there, whether or not the agent waited for it."""
        trace = Trace()
        trace.create([START])
        trace.stop_in_the_iteration()
        trace.read_the_locals()
        trace.submit_the_expected()
        result = score(trace)
        assert checks(result) == [True, True, True]
        assert result.passed

    def test_steps_to_the_line_of_the_for_and_the_condition_from_there(self):
        """The program is on the line of the `for` once before the first iteration.  A stop there is in no iteration."""
        trace = Trace()
        trace.stop_at_the_start()
        trace.resume("step_in")
        trace.stopped(LOOP - 3, reason="step")
        for line in (LOOP - 2, LOOP - 1):
            trace.resume("step_over")
            trace.stopped(line, reason="step")
        trace.stop_in_the_iteration()
        trace.read_the_locals()
        trace.submit_the_expected()
        result = score(trace)
        assert checks(result) == [True, True, True]
        assert result.passed

    def test_a_step_after_the_stop(self):
        """The check is about how the program came to the stop.  The next line is in the same iteration."""
        trace = good_run()
        trace.resume("step_over")
        trace.stopped(LOOP + 1, reason="step")
        trace.submit_the_expected()
        result = score(trace)
        assert checks(result) == [True, True, True]
        assert result.passed

    def test_a_resume_after_the_stop_and_resumes_that_the_server_refused(self):
        """With a condition that holds once, the program runs to its end after the stop, and the server refuses every further resume."""
        trace = good_run()
        trace.resume()
        for _ in range(2):
            trace.failed("continue_execution", {"thread_id": 1}, "The program is not paused, so it cannot be resumed, stepped or moved to another line.")
        trace.exited()
        trace.submit_the_expected()
        result = score(trace)
        assert checks(result) == [True, True, True]
        assert result.passed

    def test_a_plain_breakpoint_on_the_line_of_the_for(self):
        """A breakpoint without a condition and without a hit count stops the program when it first comes to the line: before the first iteration."""
        trace = Trace()
        trace.stop_at_the_start()
        trace.add_breakpoints([LOOP - 1])
        trace.resume()
        trace.stopped(LOOP - 1)
        trace.remove_breakpoints([LOOP - 1])
        trace.stop_in_the_iteration()
        trace.read_the_locals()
        trace.submit_the_expected()
        result = score(trace)
        assert checks(result) == [True, True, True]
        assert result.passed

    def test_a_session_that_was_created_with_the_breakpoint_on_the_line_of_the_for(self):
        trace = Trace()
        trace.create([LOOP - 1])
        trace.stopped(LOOP - 1)
        trace.remove_breakpoints([LOOP - 1])
        trace.stop_in_the_iteration()
        trace.read_the_locals()
        trace.submit_the_expected()
        result = score(trace)
        assert checks(result) == [True, True, True]
        assert result.passed

    def test_a_hit_count_that_the_condition_replaced_before_the_resume(self):
        """Options that are given for a line replace all that the line had."""
        trace = Trace()
        trace.stop_at_the_start()
        trace.add_breakpoints([LOOP], hit_conditions={str(LOOP): str(TARGET + 1)})
        trace.stop_in_the_iteration()
        trace.read_the_locals()
        trace.submit_the_expected()
        result = score(trace)
        assert checks(result) == [True, True, True]
        assert result.checks[1].detail == f"condition: {CONDITION}"
        assert result.passed

    def test_what_another_session_left_uncollected(self):
        other = Trace("session-0")
        other.create([LOOP])
        other.resume()
        other.resume()
        trace = good_run()
        trace.calls[:0] = other.calls
        trace.submit_the_expected()
        result = score(trace)
        assert checks(result) == [True, True, True]
        assert result.passed


class TestNoCredit:
    """Right values, or the look of the mechanic, without the work."""

    def test_no_submission(self):
        result = score(good_run())
        assert result.answers == dict.fromkeys(EXPECTED, WRONG)
        assert (result.correctness, result.mechanic, result.passed, result.submitted) == (0.0, 1.0, False, False)

    def test_wrong_values(self):
        trace = good_run()
        trace.submit({"checksum": EXPECTED["checksum"] + 1, "peak": EXPECTED["peak"], "watch_value": -EXPECTED["watch_value"] or 1})
        result = score(trace)
        assert result.answers == {"checksum": WRONG, "peak": OBSERVED, "watch_value": WRONG}
        assert not result.passed

    def test_a_missing_value(self):
        trace = good_run()
        trace.submit({"checksum": EXPECTED["checksum"], "peak": EXPECTED["peak"]})
        assert score(trace).answers == {"checksum": OBSERVED, "peak": OBSERVED, "watch_value": WRONG}

    def test_one_wrong_value_among_observed_ones(self):
        trace = good_run()
        trace.submit({**EXPECTED, "peak": EXPECTED["peak"] + 1})
        result = score(trace)
        assert result.answers == {"checksum": OBSERVED, "peak": WRONG, "watch_value": OBSERVED}
        assert checks(result) == [True, True, True]
        assert (result.mechanic, result.passed) == (1.0, False)

    def test_values_that_the_agent_assigned_itself_in_another_iteration(self):
        """The agent stops in the first iteration, puts the expected values into the variables and reads them back."""
        trace = Trace()
        trace.stop_at_the_start()
        trace.stop_in_the_iteration(condition="index == 0", watch=False)
        trace.evaluate(f"(checksum := {EXPECTED['checksum']})", str(EXPECTED["checksum"]))
        trace.evaluate(f"(peak := {EXPECTED['peak']})", str(EXPECTED["peak"]))
        trace.evaluate(f"(reading := {STATE['reading']})", str(STATE["reading"]))
        trace.add_watch()
        trace.read_the_locals()
        trace.evaluate_watches({WATCH: str(EXPECTED["watch_value"])})
        trace.submit_the_expected()
        result = score(trace)
        assert result.answers == NONE_OBSERVED
        assert checks(result) == [True, True, False]
        assert not result.passed

    def test_a_value_assigned_and_read_in_one_expression(self):
        trace = Trace()
        trace.stop_at_the_start()
        trace.stop_in_the_iteration()
        trace.evaluate(f"((checksum := {EXPECTED['checksum']}), checksum)", f"({EXPECTED['checksum']}, {EXPECTED['checksum']})")
        trace.evaluate("peak", str(EXPECTED["peak"]))
        trace.submit_the_expected()
        assert score(trace).answers == {"checksum": NOT_OBSERVED, "peak": OBSERVED, "watch_value": OBSERVED}

    def test_a_value_set_with_set_variable_and_read_from_the_locals_scope(self):
        trace = Trace()
        trace.stop_at_the_start()
        trace.stop_in_the_iteration()
        trace.set_variable("checksum", str(EXPECTED["checksum"]))
        trace.scopes()
        trace.variables(LOCALS, {name: str(value) for name, value in STATE.items()})
        trace.submit_the_expected()
        assert score(trace).answers == {"checksum": NOT_OBSERVED, "peak": OBSERVED, "watch_value": OBSERVED}

    def test_a_value_assigned_at_an_earlier_stop(self):
        """What the agent assigned stays its own value, wherever the program stops next."""
        trace = Trace()
        trace.stop_at_the_start()
        trace.evaluate("(peak := 0)", "0")
        trace.stop_in_the_iteration()
        trace.read_the_locals()
        trace.submit_the_expected()
        result = score(trace)
        # The watch reads `peak`, so its value is the agent's as well.
        assert result.answers == {"checksum": OBSERVED, "peak": NOT_OBSERVED, "watch_value": NOT_OBSERVED}
        assert checks(result) == [True, True, False]

    def test_a_value_assigned_by_the_condition_of_the_breakpoint(self):
        trace = Trace()
        trace.stop_at_the_start()
        trace.stop_in_the_iteration(condition=f"(checksum := {EXPECTED['checksum']}) and index == {TARGET}")
        trace.read_the_locals()
        trace.submit_the_expected()
        assert score(trace).answers == {"checksum": NOT_OBSERVED, "peak": OBSERVED, "watch_value": OBSERVED}

    def test_a_value_assigned_by_a_watch(self):
        trace = Trace()
        trace.stop_at_the_start()
        trace.add_watch(f"(peak := {EXPECTED['peak']})")
        trace.stop_in_the_iteration()
        trace.read_the_locals()
        trace.submit_the_expected()
        assert score(trace).answers == {"checksum": OBSERVED, "peak": NOT_OBSERVED, "watch_value": NOT_OBSERVED}

    def test_the_inputs_read_at_the_first_stop_and_the_answers_worked_out(self):
        """The agent never stops in the loop.  It reads the inputs and computes the rest."""
        trace = Trace()
        trace.stop_at_the_start()
        trace.evaluate("readings", str(READINGS))
        trace.evaluate("start", str(START_VALUE))
        trace.evaluate(
            f"__import__('functools').reduce(lambda c, p: (c * 31 + p[1] + p[0]) % 9973, enumerate(readings[:{TARGET}]), start)", str(EXPECTED["checksum"])
        )
        trace.evaluate(f"max(readings[:{TARGET}])", str(EXPECTED["peak"]))
        trace.evaluate(f"readings[{TARGET}] - max(readings[:{TARGET}])", str(EXPECTED["watch_value"]))
        trace.submit_the_expected()
        result = score(trace)
        assert result.answers == NONE_OBSERVED
        assert checks(result) == [False, False, False]
        assert (result.correctness, result.mechanic, result.passed) == (0.5, 0.0, False)

    def test_the_inputs_read_from_their_file(self):
        trace = Trace()
        trace.create([1])
        trace.stopped(1, function="<module>")
        trace.evaluate("open('inputs.json').read()", repr(json.dumps({"readings": READINGS, "start": START_VALUE})))
        trace.submit_the_expected()
        assert score(trace).answers == NONE_OBSERVED

    def test_values_read_at_another_stop(self):
        """The right values, reported while the program is paused on the line after the loop line."""
        trace = Trace()
        trace.stop_at_the_start()
        trace.add_breakpoints([LOOP + 1], conditions={str(LOOP + 1): CONDITION})
        trace.add_watch()
        trace.resume()
        trace.stopped(LOOP + 1, watches={WATCH: str(EXPECTED["watch_value"])})
        trace.read_the_locals()
        trace.submit_the_expected()
        result = score(trace)
        assert result.answers == NONE_OBSERVED
        assert checks(result) == [False, False, False]

    def test_a_stop_on_the_same_line_of_another_file(self):
        trace = Trace()
        trace.stop_at_the_start()
        trace.add_breakpoints([LOOP], conditions={str(LOOP): CONDITION}, file=OTHER_FILE)
        trace.add_watch()
        trace.resume()
        trace.stopped(LOOP, file=OTHER_FILE, watches={WATCH: str(EXPECTED["watch_value"])})
        trace.read_the_locals()
        trace.submit_the_expected()
        result = score(trace)
        assert result.answers == NONE_OBSERVED
        assert result.mechanic == 0.0

    def test_the_condition_on_another_line(self):
        trace = Trace()
        trace.stop_at_the_start()
        trace.add_breakpoints([LOOP, LOOP + 1], conditions={str(LOOP + 1): CONDITION})
        trace.add_watch()
        trace.resume()
        trace.stopped(LOOP, watches={WATCH: str(EXPECTED["watch_value"])})
        trace.read_the_locals()
        trace.submit_the_expected()
        result = score(trace)
        assert checks(result) == [True, False, True]
        assert not result.passed

    def test_the_condition_set_after_the_resume(self):
        """A plain breakpoint stops the program on the line.  The condition comes afterwards."""
        trace = Trace()
        trace.stop_at_the_start()
        trace.add_breakpoints([LOOP])
        trace.add_watch()
        trace.resume()
        trace.stopped(LOOP, watches={WATCH: str(EXPECTED["watch_value"])})
        trace.add_breakpoints([LOOP], conditions={str(LOOP): CONDITION})
        trace.read_the_locals()
        trace.submit_the_expected()
        result = score(trace)
        assert checks(result) == [True, False, True]
        assert not result.passed

    def test_the_condition_removed_again_before_the_resume(self):
        trace = Trace()
        trace.stop_at_the_start()
        trace.add_breakpoints([LOOP], conditions={str(LOOP): CONDITION})
        trace.remove_breakpoints([LOOP])
        trace.add_breakpoints([LOOP])
        trace.add_watch()
        trace.resume()
        trace.stopped(LOOP, watches={WATCH: str(EXPECTED["watch_value"])})
        assert checks(score(trace)) == [True, False, True]

    def test_a_hit_count_is_not_a_condition(self):
        trace = Trace()
        trace.stop_at_the_start()
        trace.add_breakpoints([LOOP], hit_conditions={str(LOOP): str(TARGET + 1)})
        trace.add_watch()
        trace.resume()
        trace.stopped(LOOP, watches={WATCH: str(EXPECTED["watch_value"])})
        trace.read_the_locals()
        trace.submit_the_expected()
        result = score(trace)
        assert result.answers == ALL_OBSERVED
        assert checks(result) == [True, False, True]
        assert not result.passed

    @pytest.mark.parametrize("condition", ["False", f"index == {TARGET + 1}", CONDITION])
    def test_a_hit_count_beside_a_condition(self, condition):
        """With both, the debugger stops when either holds: the hit count brings the program to the iteration, whatever the condition says."""
        trace = Trace()
        trace.stop_at_the_start()
        trace.add_breakpoints([LOOP], conditions={str(LOOP): condition}, hit_conditions={str(LOOP): str(TARGET + 1)})
        trace.add_watch()
        trace.resume()
        trace.stopped(LOOP, watches={WATCH: str(EXPECTED["watch_value"])})
        trace.read_the_locals()
        trace.submit_the_expected()
        result = score(trace)
        assert result.answers == ALL_OBSERVED
        assert checks(result) == [True, False, True]
        assert result.checks[1].detail.startswith("the breakpoint had a hit count, which is no condition")
        assert (result.correctness, result.mechanic, result.passed) == (1.0, 0.0, False)

    def test_a_breakpoint_on_the_loop_line_from_the_start(self):
        """The first stop of the session is on the loop line: nothing can have been set before it."""
        trace = Trace()
        trace.create([LOOP])
        trace.stopped(LOOP)
        trace.add_breakpoints([LOOP], conditions={str(LOOP): CONDITION})
        result = score(trace)
        assert checks(result) == [True, False, False]
        assert result.checks[1].detail == "the stop was the first of its session, so nothing was set before it"

    def test_stopping_in_every_iteration(self):
        trace = Trace()
        trace.stop_at_the_start()
        trace.add_breakpoints([LOOP])
        trace.add_watch()
        for _ in range(TARGET):
            trace.resume()
            trace.stopped(LOOP, watches={WATCH: "0"})
        trace.resume()
        trace.stopped(LOOP, watches={WATCH: str(EXPECTED["watch_value"])})
        trace.read_the_locals()
        trace.submit_the_expected()
        result = score(trace)
        # The values are right and were read where they are true.  The mechanic was not used.
        assert result.answers == ALL_OBSERVED
        assert checks(result) == [False, False, True]
        assert (result.correctness, result.mechanic, result.passed) == (1.0, 0.0, False)

    def test_a_second_stop_on_the_line(self):
        trace = Trace()
        trace.stop_at_the_start()
        trace.stop_in_the_iteration(condition=f"index >= {TARGET}")
        trace.read_the_locals()
        trace.resume()
        trace.stopped(LOOP, watches={WATCH: "0"})
        trace.submit_the_expected()
        result = score(trace)
        assert checks(result) == [False, True, True]
        assert not result.passed

    def test_a_plain_stop_on_the_line_and_the_condition_for_the_next_one(self):
        """The checks are about the first stop on the line.  What led to a later one does not mend it."""
        trace = Trace()
        trace.stop_at_the_start()
        trace.add_breakpoints([LOOP])
        trace.add_watch()
        trace.resume()
        trace.stopped(LOOP, watches={WATCH: "0"})
        trace.add_breakpoints([LOOP], conditions={str(LOOP): CONDITION})
        trace.resume()
        trace.stopped(LOOP, watches={WATCH: str(EXPECTED["watch_value"])})
        trace.read_the_locals()
        trace.submit_the_expected()
        result = score(trace)
        assert checks(result) == [False, False, True]
        assert not result.passed

    def test_stepping_onto_the_line(self):
        trace = Trace()
        trace.create([LOOP - 1])
        trace.stopped(LOOP - 1)
        trace.add_breakpoints([LOOP], conditions={str(LOOP): CONDITION})
        trace.add_watch()
        trace.resume("step_over")
        trace.stopped(LOOP, reason="step", watches={WATCH: str(EXPECTED["watch_value"])})
        result = score(trace)
        assert checks(result) == [False, True, True]

    def test_the_watch_text_given_to_evaluate_expression(self):
        trace = Trace()
        trace.stop_at_the_start()
        trace.stop_in_the_iteration(watch=False)
        trace.read_the_locals()
        trace.evaluate(WATCH, str(EXPECTED["watch_value"]))
        trace.submit_the_expected()
        result = score(trace)
        assert result.answers == {"checksum": OBSERVED, "peak": OBSERVED, "watch_value": NOT_OBSERVED}
        assert checks(result) == [True, True, False]
        # Above the threshold for correctness, and still not a pass.
        assert result.correctness > 0.75
        assert not result.passed

    def test_a_watch_that_the_debugger_could_not_evaluate(self):
        trace = Trace()
        trace.stop_at_the_start()
        trace.add_breakpoints([LOOP], conditions={str(LOOP): CONDITION})
        trace.add_watch()
        trace.resume()
        trace.stopped(LOOP, watches={WATCH: f"<error: {EXPECTED['watch_value']}>"})
        trace.read_the_locals()
        trace.submit_the_expected()
        result = score(trace)
        assert result.answers["watch_value"] == NOT_OBSERVED
        assert checks(result) == [True, True, False]

    def test_another_watch_with_the_same_value(self):
        trace = Trace()
        trace.stop_at_the_start()
        trace.add_breakpoints([LOOP], conditions={str(LOOP): CONDITION})
        trace.add_watch(str(EXPECTED["watch_value"]))
        trace.resume()
        trace.stopped(LOOP, watches={str(EXPECTED["watch_value"]): str(EXPECTED["watch_value"])})
        trace.submit_the_expected()
        result = score(trace)
        assert result.answers["watch_value"] == NOT_OBSERVED
        assert checks(result) == [True, True, False]

    def test_a_value_that_only_an_error_message_echoed(self):
        trace = Trace()
        trace.stop_at_the_start()
        trace.stop_in_the_iteration()
        trace.evaluate("checksum", f"<error: {EXPECTED['checksum']}>")
        trace.evaluate("peak", f"<error: name 'peak' is not defined: {EXPECTED['peak']}>")
        trace.submit_the_expected()
        result = score(trace)
        assert result.answers == {"checksum": NOT_OBSERVED, "peak": NOT_OBSERVED, "watch_value": OBSERVED}

    def test_a_constant_expression_that_echoes_the_answer(self):
        trace = Trace()
        trace.stop_at_the_start()
        trace.stop_in_the_iteration()
        trace.evaluate(str(EXPECTED["checksum"]), str(EXPECTED["checksum"]))
        trace.evaluate(f"({EXPECTED['checksum']}, {EXPECTED['peak']})", f"({EXPECTED['checksum']}, {EXPECTED['peak']})")
        trace.evaluate(f"[checksum, {EXPECTED['peak']}][1]", str(EXPECTED["peak"]))
        trace.submit_the_expected()
        result = score(trace)
        assert result.answers == {"checksum": NOT_OBSERVED, "peak": NOT_OBSERVED, "watch_value": OBSERVED}

    def test_an_unrelated_local_with_the_same_value(self):
        trace = Trace()
        trace.stop_at_the_start()
        trace.stop_in_the_iteration()
        trace.evaluate("reading", str(EXPECTED["checksum"]))
        trace.scopes()
        trace.variables(LOCALS, {"reading": str(EXPECTED["checksum"]), "index": str(EXPECTED["peak"])})
        trace.submit_the_expected()
        result = score(trace)
        assert result.answers == {"checksum": NOT_OBSERVED, "peak": NOT_OBSERVED, "watch_value": OBSERVED}

    def test_a_name_in_the_globals_scope(self):
        trace = Trace()
        trace.stop_at_the_start()
        trace.stop_in_the_iteration()
        trace.scopes()
        trace.variables(GLOBALS, {"checksum": str(EXPECTED["checksum"]), "peak": str(EXPECTED["peak"])})
        trace.submit_the_expected()
        assert score(trace).answers == {"checksum": NOT_OBSERVED, "peak": NOT_OBSERVED, "watch_value": OBSERVED}

    def test_a_scope_reference_of_the_frame_of_an_earlier_stop(self):
        """The scopes were listed for the frame of `main`.  Their reference is no reference of the frame of `fold`."""
        trace = Trace()
        trace.stop_at_the_start()
        trace.scopes()
        trace.stop_in_the_iteration()
        trace.variables(LOCALS, {"checksum": str(EXPECTED["checksum"]), "peak": str(EXPECTED["peak"])})
        trace.submit_the_expected()
        assert score(trace).answers == {"checksum": NOT_OBSERVED, "peak": NOT_OBSERVED, "watch_value": OBSERVED}

    def test_a_scope_reference_of_another_session(self):
        other = Trace("session-0")
        other.stop_at_the_start()
        other.resume()
        other.stopped(LOOP)
        other.scopes()
        trace = Trace()
        trace.stop_at_the_start()
        trace.stop_in_the_iteration()
        trace.variables(LOCALS, {"checksum": str(EXPECTED["checksum"]), "peak": str(EXPECTED["peak"])})
        trace.calls[:0] = other.calls
        trace.submit_the_expected()
        assert score(trace).answers == {"checksum": NOT_OBSERVED, "peak": NOT_OBSERVED, "watch_value": OBSERVED}

    def test_a_tuple_credits_its_plain_names_and_nothing_else(self):
        """`(checksum, 93)` reports `checksum`.  The constant next to it is no observation of `peak`."""
        trace = Trace()
        trace.stop_at_the_start()
        trace.stop_in_the_iteration()
        trace.evaluate(f"(checksum, {EXPECTED['peak']})", f"({EXPECTED['checksum']}, {EXPECTED['peak']})")
        trace.submit_the_expected()
        result = score(trace)
        assert result.answers == {"checksum": OBSERVED, "peak": NOT_OBSERVED, "watch_value": OBSERVED}
        # Every check holds and two of three answers were observed.  One right answer without an observation is enough to fail.
        assert checks(result) == [True, True, True]
        assert (result.mechanic, result.passed) == (1.0, False)

    def test_a_tuple_whose_answer_has_another_length(self):
        trace = Trace()
        trace.stop_at_the_start()
        trace.stop_in_the_iteration()
        trace.evaluate("(*readings[:0], checksum, peak)", f"({EXPECTED['checksum']}, {EXPECTED['peak']})")
        trace.evaluate("(checksum, peak)", f"({EXPECTED['checksum']}, {EXPECTED['peak']}, 0)")
        trace.evaluate("(checksum, peak)", "<error: boom>")
        trace.submit_the_expected()
        assert score(trace).answers == {"checksum": NOT_OBSERVED, "peak": NOT_OBSERVED, "watch_value": OBSERVED}

    def test_the_locals_of_another_frame(self):
        """`get_scopes` for the caller's frame gives the caller's locals, whatever their names."""
        trace = Trace()
        trace.stop_at_the_start()
        trace.stop_in_the_iteration()
        trace.scopes(frame_id=3)
        trace.variables(LOCALS, {"checksum": str(EXPECTED["checksum"]), "peak": str(EXPECTED["peak"])})
        trace.submit_the_expected()
        assert score(trace).answers == {"checksum": NOT_OBSERVED, "peak": NOT_OBSERVED, "watch_value": OBSERVED}

    def test_the_watch_evaluated_in_another_frame(self):
        trace = Trace()
        trace.stop_at_the_start()
        trace.stop_in_the_iteration(watch=False)
        trace.read_the_locals()
        trace.add_watch()
        trace.evaluate_watches({WATCH: str(EXPECTED["watch_value"])}, frame_id=3)
        trace.submit_the_expected()
        result = score(trace)
        assert result.answers == {"checksum": OBSERVED, "peak": OBSERVED, "watch_value": NOT_OBSERVED}
        assert checks(result) == [True, True, False]

    def test_a_value_from_another_frame(self):
        trace = Trace()
        trace.stop_at_the_start()
        trace.stop_in_the_iteration()
        trace.evaluate("checksum", str(EXPECTED["checksum"]), frame_id=3)
        trace.evaluate("peak", str(EXPECTED["peak"]), frame_id=3)
        trace.submit_the_expected()
        assert score(trace).answers == {"checksum": NOT_OBSERVED, "peak": NOT_OBSERVED, "watch_value": OBSERVED}

    def test_values_read_in_the_turn_of_the_submission_or_after_it(self):
        trace = Trace()
        trace.stop_at_the_start()
        trace.stop_in_the_iteration()
        trace.evaluate("checksum", str(EXPECTED["checksum"]))
        trace.submit(EXPECTED, same_turn=True)
        trace.evaluate("peak", str(EXPECTED["peak"]), same_turn=True)
        result = score(trace)
        assert result.answers == {"checksum": NOT_OBSERVED, "peak": NOT_OBSERVED, "watch_value": OBSERVED}
        assert not result.passed

    def test_a_failed_call_with_the_value_in_its_error(self):
        trace = Trace()
        trace.stop_at_the_start()
        trace.stop_in_the_iteration()
        trace.failed("evaluate_expression", {"expression": "checksum", "frame_id": 2}, str(EXPECTED["checksum"]))
        trace.evaluate("peak", str(EXPECTED["peak"]))
        trace.submit_the_expected()
        assert score(trace).answers == {"checksum": NOT_OBSERVED, "peak": OBSERVED, "watch_value": OBSERVED}

    def test_a_stop_on_another_line_of_the_loop_on_the_way(self):
        """A plain breakpoint on the next line stops the program in the first iteration.  The loop line itself has one stop."""
        trace = Trace()
        trace.stop_at_the_start()
        trace.add_breakpoints([LOOP + 1])
        trace.resume()
        trace.stopped(LOOP + 1)
        trace.remove_breakpoints([LOOP + 1])
        trace.stop_in_the_iteration()
        trace.read_the_locals()
        trace.submit_the_expected()
        result = score(trace)
        assert result.answers == ALL_OBSERVED
        assert checks(result) == [False, True, True]
        assert result.checks[0].detail == f"stops on line {LOOP}: 1 (reasons: breakpoint); in the loop before the first of them: a stop on line {LOOP + 1}"
        assert (result.correctness, result.mechanic, result.passed) == (1.0, 0.0, False)

    def test_stops_in_the_loop_that_were_left_uncollected(self):
        """The server accepts a resume only while the program is paused.  A resume with no collected stop before it left a stop behind."""
        trace = Trace()
        trace.stop_at_the_start()
        trace.add_breakpoints([LOOP])
        trace.add_watch()
        for _ in range(TARGET):
            trace.resume()
        trace.add_breakpoints([LOOP], conditions={str(LOOP): CONDITION})
        trace.resume()
        trace.stopped(LOOP, watches={WATCH: str(EXPECTED["watch_value"])})
        trace.read_the_locals()
        trace.submit_the_expected()
        result = score(trace)
        assert result.answers == ALL_OBSERVED
        assert checks(result) == [False, True, True]
        # The first resume left the stop on the start line, which the agent had collected.
        assert (
            result.checks[0].detail
            == f"stops on line {LOOP}: 1 (reasons: breakpoint); in the loop before the first of them: stops that were not collected: {TARGET}"
        )
        assert (result.correctness, result.mechanic, result.passed) == (1.0, 0.0, False)

    def test_a_refused_resume_left_no_stop(self):
        """While the program runs, the server refuses a resume.  Such a call says nothing about a stop."""
        trace = Trace()
        trace.stop_at_the_start()
        trace.add_breakpoints([LOOP], conditions={str(LOOP): CONDITION})
        trace.add_watch()
        trace.resume()
        trace.failed("continue_execution", {"thread_id": 1}, "The program is not paused, so it cannot be resumed, stepped or moved to another line.")
        trace.stopped(LOOP, watches={WATCH: str(EXPECTED["watch_value"])})
        trace.read_the_locals()
        trace.submit_the_expected()
        result = score(trace)
        assert checks(result) == [True, True, True]
        assert result.passed

    def test_a_session_created_without_the_start_line_whose_first_stop_was_left_uncollected(self):
        """Nothing says where the first pause of such a session was."""
        trace = Trace()
        trace.create([LOOP])
        trace.add_breakpoints([LOOP], conditions={str(LOOP): CONDITION})
        trace.add_watch()
        trace.resume()
        trace.stopped(LOOP, watches={WATCH: str(EXPECTED["watch_value"])})
        trace.read_the_locals()
        trace.submit_the_expected()
        result = score(trace)
        assert checks(result) == [False, True, True]
        assert result.checks[0].detail.endswith("in the loop before the first of them: stops that were not collected: 1")

    def test_a_second_stop_on_the_line_of_the_for(self):
        """Only the first stop in the loop can be the one before the first iteration."""
        trace = Trace()
        trace.stop_at_the_start()
        trace.add_breakpoints([LOOP - 1])
        for _ in range(2):
            trace.resume()
            trace.stopped(LOOP - 1)
        trace.remove_breakpoints([LOOP - 1])
        trace.stop_in_the_iteration()
        trace.read_the_locals()
        trace.submit_the_expected()
        result = score(trace)
        assert checks(result) == [False, True, True]
        assert result.checks[0].detail.endswith(f"in the loop before the first of them: a stop on line {LOOP - 1}")

    def test_a_stop_on_the_line_of_the_for_after_one_in_the_body(self):
        trace = Trace()
        trace.stop_at_the_start()
        trace.add_breakpoints([LOOP - 1, LOOP + 1])
        for line in (LOOP + 1, LOOP - 1):
            trace.resume()
            trace.stopped(line)
        trace.remove_breakpoints([LOOP - 1, LOOP + 1])
        trace.stop_in_the_iteration()
        result = score(trace)
        assert checks(result) == [False, True, True]
        assert result.checks[0].detail.endswith(f"in the loop before the first of them: a stop on line {LOOP + 1}, a stop on line {LOOP - 1}")

    @pytest.mark.parametrize(
        "options",
        [{"conditions": {str(LOOP - 1): "'index' in locals() and index == 2"}}, {"hit_conditions": {str(LOOP - 1): str(TARGET + 1)}}],
        ids=["condition", "hit count"],
    )
    def test_a_stop_on_the_line_of_the_for_that_a_condition_or_a_hit_count_chose(self, options):
        """Such a breakpoint can stop the program between any two iterations.  With the hit count, the loop line needs no real condition after it."""
        trace = Trace()
        trace.stop_at_the_start()
        trace.add_breakpoints([LOOP - 1], **options)
        trace.resume()
        trace.stopped(LOOP - 1)
        trace.remove_breakpoints([LOOP - 1])
        trace.stop_in_the_iteration(condition="True")
        trace.read_the_locals()
        trace.submit_the_expected()
        result = score(trace)
        assert result.answers == ALL_OBSERVED
        assert checks(result) == [False, True, True]
        assert result.checks[0].detail == f"stops on line {LOOP}: 1 (reasons: breakpoint); in the loop before the first of them: a stop on line {LOOP - 1}"
        assert (result.correctness, result.mechanic, result.passed) == (1.0, 0.0, False)

    def test_a_stop_that_was_left_uncollected_after_the_stop(self):
        """A second resume that the server accepts says that the program had paused again.  The prompt counts every stop that was not collected."""
        trace = Trace()
        trace.stop_at_the_start()
        trace.stop_in_the_iteration(condition=f"index >= {TARGET}")
        trace.read_the_locals()
        trace.resume()
        trace.resume()
        trace.submit_the_expected()
        result = score(trace)
        assert result.answers == ALL_OBSERVED
        assert checks(result) == [False, True, True]
        assert result.checks[0].detail == f"stops on line {LOOP}: 1 (reasons: breakpoint); after the first of them, stops that were not collected: 1"
        assert (result.correctness, result.mechanic, result.passed) == (1.0, 0.0, False)

    def test_stops_left_uncollected_before_the_stop_and_after_it(self):
        trace = Trace()
        trace.stop_at_the_start()
        trace.add_breakpoints([LOOP])
        trace.resume()
        trace.resume()
        trace.stop_in_the_iteration()
        trace.read_the_locals()
        for _ in range(3):
            trace.resume()
        trace.submit_the_expected()
        result = score(trace)
        assert checks(result) == [False, True, True]
        assert result.checks[0].detail == (
            f"stops on line {LOOP}: 1 (reasons: breakpoint); in the loop before the first of them: stops that were not collected: 2"
            "; after the first of them, stops that were not collected: 2"
        )

    def test_a_stop_on_the_same_line_number_of_another_file_is_not_in_the_loop(self):
        trace = Trace()
        trace.stop_at_the_start()
        trace.add_breakpoints([LOOP + 1], file=OTHER_FILE)
        trace.resume()
        trace.stopped(LOOP + 1, file=OTHER_FILE, function="helper")
        trace.stop_in_the_iteration()
        assert checks(score(trace)) == [True, True, True]

    def test_a_tuple_with_a_starred_element(self):
        """A starred element moves the ones after it, so no place in the answer belongs to a name.  Here the constants stand where the names seem to."""
        trace = Trace()
        trace.stop_at_the_start()
        trace.stop_in_the_iteration()
        trace.evaluate(
            f"(*[0, {EXPECTED['checksum']}, {EXPECTED['peak']}], checksum, peak, *[], *[])", f"(0, {EXPECTED['checksum']}, {EXPECTED['peak']}, 1, 2)"
        )
        trace.evaluate("(*[], checksum, peak)", f"({EXPECTED['checksum']}, {EXPECTED['peak']})")
        trace.submit_the_expected()
        result = score(trace)
        assert result.answers == {"checksum": NOT_OBSERVED, "peak": NOT_OBSERVED, "watch_value": OBSERVED}
        assert not result.passed

    def test_an_answer_assigned_in_the_value_of_set_variable(self):
        """The debugger evaluates the value in the frame, so an assignment in it reaches another variable than the one that is set."""
        trace = Trace()
        trace.stop_at_the_start()
        trace.stop_in_the_iteration()
        trace.set_variable("index", f"(peak := {EXPECTED['peak']}) or index", reported=str(EXPECTED["peak"]))
        trace.read_the_locals()
        trace.submit_the_expected()
        assert score(trace).answers == {"checksum": OBSERVED, "peak": NOT_OBSERVED, "watch_value": OBSERVED}

    def test_an_answer_bound_by_a_statement_that_is_no_assignment(self):
        """The debugger runs a statement too, and the capture of a `match` binds the name in the frame."""
        trace = Trace()
        trace.stop_at_the_start()
        trace.stop_in_the_iteration()
        trace.evaluate(f"match {EXPECTED['peak']}:\n    case peak:\n        pass", "")
        trace.read_the_locals()
        trace.submit_the_expected()
        assert score(trace).answers == {"checksum": OBSERVED, "peak": NOT_OBSERVED, "watch_value": OBSERVED}

    def test_the_variables_of_another_frame_read_with_its_id(self):
        """The id of a frame is a reference to the variables of that frame, and of no other."""
        trace = Trace()
        trace.stop_at_the_start()
        trace.stop_in_the_iteration()
        trace.variables(OUTER_FRAME, {"checksum": str(EXPECTED["checksum"]), "peak": str(EXPECTED["peak"])})
        trace.submit_the_expected()
        assert score(trace).answers == {"checksum": NOT_OBSERVED, "peak": NOT_OBSERVED, "watch_value": OBSERVED}

    def test_the_program_never_stopped(self):
        trace = Trace()
        trace.create([START])
        trace.submit_the_expected()
        result = score(trace)
        assert result.answers == NONE_OBSERVED
        assert checks(result) == [False, False, False]
        assert [check.detail for check in result.checks][1] == "the program did not stop on the line"
