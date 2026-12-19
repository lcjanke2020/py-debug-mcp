"""Whole runs: Inspect, the runner, the real server and the real debugger, with a scripted model.

The scripts are in `tests/scripted.py`.  No model key is needed.
"""

import os
import subprocess
import sys
import time
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import psutil
import pytest
from inspect_ai.event import ToolEvent

from debug_evals.cli import EXIT_INCOMPLETE, EXIT_OK, EXIT_SERVER_ENDED
from debug_evals.runner.processes import MARKER_VARIABLE, marked_processes, process_marker
from debug_evals.runner.report import NOT_JUDGED, PASS, format_report
from debug_evals.runner.server import ServerProcess
from debug_evals.runner.task import STORE_KEY
from debug_evals.scoring.score import NOT_OBSERVED, OBSERVED
from tests.scripted import (
    a_hit_count_beside_a_condition_that_never_holds,
    a_hit_count_on_the_line_of_the_for,
    failing_once,
    kill_the_server_and_submit,
    kill_the_server_in_the_first_try,
    leave_a_stop_uncollected_after_the_stop,
    leave_stops_uncollected,
    model_of,
    never_submit,
    put_the_answers_into_the_variables,
    put_the_answers_into_the_variables_with_set_variable,
    read_and_submit_in_one_turn,
    read_through_scopes_and_watches,
    read_with_the_id_of_the_frame,
    resume_after_the_stop_and_ask_twice_more,
    scripted_model,
    scripted_outputs,
    step_to_the_line_of_the_for,
    stop_in_every_iteration,
    stop_in_the_iteration,
    work_it_out_from_the_inputs,
)
from tests.whole_runs import assert_nothing_is_left, run_scenario, samples, saved_means, score_of


SEED = 4242
SCENARIO = "conditional-and-watch"


def run(model, server_python, tmp_path, **options):
    return run_scenario(model, server_python, tmp_path, SCENARIO, seed=SEED, **options)


def processes_of_the_running_samples() -> list[psutil.Process]:
    """Return the processes of the samples that this process is running now.

    The server of a sample is a child of the process that runs the eval,
    which is this one.  Its marker names its sample, and every process of
    the sample carries it, also one that is no longer below the server.
    """
    markers = set()
    for child in psutil.Process().children(recursive=True):
        try:
            markers.add(process_marker(child))
        except psutil.Error:
            continue
    return [process for marker in markers if marker for process in marked_processes(marker)]


def test_the_sample_scan_retries_a_failed_read_of_a_child_marker(monkeypatch):
    exiting = Mock()
    exiting.environ.side_effect = [SystemError(), psutil.NoSuchProcess(1)]
    running = Mock()
    environment = {MARKER_VARIABLE: "run/sample"}
    # The child scan retries once, then marked_processes reads the marker again.
    running.environ.side_effect = [SystemError(), environment, environment]
    monkeypatch.setattr(psutil.Process, "children", Mock(return_value=[exiting, running]))
    monkeypatch.setattr(psutil, "process_iter", lambda: [running])

    assert processes_of_the_running_samples() == [running]


@pytest.fixture
def process_of_another_run():
    """A process with the marker of a sample of this scenario in another run, as a second run on the machine has them.

    It is no child of this process: it is started by a process that ends
    at once.
    """
    marker = f"run-{uuid.uuid4().hex[:12]}/{SCENARIO}/1/{uuid.uuid4().hex[:8]}"
    stand_in = "import os, time\nif os.fork():\n    os._exit(0)\nos.setsid()\ntime.sleep(600)\n"
    subprocess.run([sys.executable, "-c", stand_in], env={**os.environ, MARKER_VARIABLE: marker}, check=True)
    (process,) = marked_processes(marker)
    try:
        yield process
    finally:
        process.kill()
        process.wait(10)


def test_three_runs_that_do_the_work_pass_the_scenario(server_python, tmp_path):
    outcome = run(scripted_model(stop_in_the_iteration), server_python, tmp_path, epochs=3)

    assert outcome.log.status == "success"
    metadata = outcome.log.eval.metadata or {}
    assert metadata["base_seed"] == SEED
    assert metadata["run_id"].startswith("run-")
    assert [sample.epoch for sample in samples(outcome)] == [1, 2, 3]
    for sample in samples(outcome):
        assert sample.error is None
        assert sample.limit is None
        score = score_of(sample)
        assert score.value == {"correctness": 1.0, "mechanic": 1.0, "passed": 1.0}
        assert score.metadata["answers"] == dict.fromkeys(("checksum", "peak", "watch_value"), OBSERVED)
        assert all(check["passed"] for check in score.metadata["checks"])
        assert score.metadata["tool_calls"] == 10
        # The model's provider gets the directory of the run, and no other path of this machine.
        # The directory itself may be under the home directory, when `TMPDIR` is.
        directory = sample.store[STORE_KEY]["directory"]
        assert directory in sample.messages[1].text
        elsewhere = sample.messages[1].text.replace(directory, "")
        assert server_python not in elsewhere
        assert str(Path.home()) not in elsewhere
        # The submitted values are the ones that the debugger reported, and they are the ones worked out from the seed.
        assert sample.store[STORE_KEY]["seed"] == score.metadata["seed"]
    assert len({score_of(sample).metadata["seed"] for sample in samples(outcome)}) == 3
    assert len({str(score_of(sample).metadata["expected"]) for sample in samples(outcome)}) == 3

    (result,) = outcome.results
    assert (result.scenario, result.passed, result.failed, result.errors, result.limits, result.verdict) == (SCENARIO, 3, 0, 0, 0, PASS)
    assert outcome.exit_code == EXIT_OK
    # The log keeps the means of each scenario under its name, and no mean over all scenarios.
    assert saved_means(outcome) == {value: {SCENARIO: 1.0} for value in ("correctness", "mechanic", "passed")}
    assert_nothing_is_left(outcome)

    report = format_report(outcome.results, outcome.leftovers)
    assert "conditional-and-watch  contract  3     3       0       0       0             0           1.00         1.00      pass" in report
    assert "LEFTOVER" not in report


# Settings that a shell can have for its own Python work.  Each of them
# alone breaks a run when the server gets it: with the first the server
# offers tools without descriptions, and with the other two the program
# under debug does not start.
SETTINGS_OF_A_SHELL = {"PYTHONOPTIMIZE": "2", "PYTHONVERBOSE": "1", "DEBUGPY_LOG_DIR": "/no/such/directory"}


@pytest.mark.parametrize("name", SETTINGS_OF_A_SHELL)
def test_a_run_does_not_depend_on_the_python_settings_of_the_shell_that_started_it(server_python, tmp_path, monkeypatch, name):
    monkeypatch.setenv(name, SETTINGS_OF_A_SHELL[name])

    outcome = run(scripted_model(stop_in_the_iteration), server_python, tmp_path)

    (sample,) = samples(outcome)
    assert sample.error is None
    assert score_of(sample).value == {"correctness": 1.0, "mechanic": 1.0, "passed": 1.0}
    assert_nothing_is_left(outcome)


def test_the_same_seed_gives_the_same_inputs_again(server_python, tmp_path):
    first = run(scripted_model(stop_in_the_iteration), server_python, tmp_path)
    second = run(scripted_model(stop_in_the_iteration), server_python, tmp_path)
    assert score_of(samples(first)[0]).metadata["expected"] == score_of(samples(second)[0]).metadata["expected"]
    assert first.seed == second.seed == SEED


def test_the_locals_scope_and_evaluate_watches_are_valid_sources(server_python, tmp_path):
    outcome = run(scripted_model(read_through_scopes_and_watches), server_python, tmp_path)
    (sample,) = samples(outcome)
    assert sample.error is None
    assert score_of(sample).value == {"correctness": 1.0, "mechanic": 1.0, "passed": 1.0}
    assert outcome.results[0].verdict == NOT_JUDGED
    assert_nothing_is_left(outcome)


def test_the_locals_read_with_the_id_of_the_frame_are_a_valid_source(server_python, tmp_path):
    """The real debugger answers `get_variables` for the id of the stopped frame, with no `get_scopes` call before it."""
    outcome = run(scripted_model(read_with_the_id_of_the_frame), server_python, tmp_path)
    (sample,) = samples(outcome)
    assert sample.error is None
    assert score_of(sample).value == {"correctness": 1.0, "mechanic": 1.0, "passed": 1.0}
    assert_nothing_is_left(outcome)


def test_a_relative_path_of_the_server_python_names_the_same_python_in_the_directory_of_a_sample(server_python, tmp_path):
    """The server is started in the directory of its sample, and so is the program under debug."""
    relative = os.path.relpath(server_python)
    assert not os.path.isabs(relative)
    outcome = run(scripted_model(stop_in_the_iteration), relative, tmp_path)
    (sample,) = samples(outcome)
    assert sample.error is None
    assert score_of(sample).value == {"correctness": 1.0, "mechanic": 1.0, "passed": 1.0}
    assert_nothing_is_left(outcome)


def test_a_scenario_that_is_named_twice_is_run_once(server_python, tmp_path):
    outcome = run(scripted_model(stop_in_the_iteration), server_python, tmp_path, scenario_names=[SCENARIO, SCENARIO])
    assert outcome.log.status == "success"
    assert [(sample.id, sample.error) for sample in samples(outcome)] == [(SCENARIO, None)]
    assert [(result.scenario, result.runs, result.passed) for result in outcome.results] == [(SCENARIO, 1, 1)]
    assert_nothing_is_left(outcome)


def test_stops_that_the_agent_did_not_collect_are_stops_in_the_loop(server_python, tmp_path):
    """The server takes a resume from a stop that was never collected, and the trace then has one stop where the program made three."""
    outcome = run(scripted_model(leave_stops_uncollected), server_python, tmp_path)
    (sample,) = samples(outcome)
    assert sample.error is None
    score = score_of(sample)
    # The values are those of the right iteration, read where they are true.
    assert score.metadata["answers"] == dict.fromkeys(("checksum", "peak", "watch_value"), OBSERVED)
    assert [check["passed"] for check in score.metadata["checks"]] == [False, True, True]
    assert score.metadata["checks"][0]["detail"].endswith("in the loop before the first of them: stops that were not collected: 2")
    assert score.value == {"correctness": 1.0, "mechanic": 0.0, "passed": 0.0}
    assert_nothing_is_left(outcome)


@pytest.mark.parametrize(
    ("script", "checks", "failed", "detail"),
    [
        (a_hit_count_beside_a_condition_that_never_holds, [True, False, True], 1, "the breakpoint had a hit count, which is no condition"),
        (a_hit_count_on_the_line_of_the_for, [False, True, True], 0, "in the loop before the first of them: a stop on line "),
        (leave_a_stop_uncollected_after_the_stop, [False, True, True], 0, "after the first of them, stops that were not collected: 1"),
    ],
    ids=["hit count beside a condition", "hit count on the line of the for", "uncollected after the stop"],
)
def test_a_way_to_the_iteration_that_the_prompt_rules_out_gives_the_values_and_not_the_mechanic(server_python, tmp_path, script, checks, failed, detail):
    """Each of these reads the right values where they are true, with one stop on the loop line in the trace."""
    outcome = run(scripted_model(script), server_python, tmp_path)
    (sample,) = samples(outcome)
    assert sample.error is None
    score = score_of(sample)
    assert score.metadata["answers"] == dict.fromkeys(("checksum", "peak", "watch_value"), OBSERVED)
    assert [check["passed"] for check in score.metadata["checks"]] == checks
    assert detail in score.metadata["checks"][failed]["detail"]
    assert score.value == {"correctness": 1.0, "mechanic": 0.0, "passed": 0.0}
    assert_nothing_is_left(outcome)


@pytest.mark.parametrize("script", [step_to_the_line_of_the_for, resume_after_the_stop_and_ask_twice_more], ids=["steps to the for", "resumes at the end"])
def test_a_run_that_does_more_than_the_prompt_describes_and_breaks_no_rule_passes(server_python, tmp_path, script):
    """The rules about the way to the stop must not cost a run that keeps them."""
    outcome = run(scripted_model(script), server_python, tmp_path)
    (sample,) = samples(outcome)
    assert sample.error is None
    assert score_of(sample).value == {"correctness": 1.0, "mechanic": 1.0, "passed": 1.0}
    assert_nothing_is_left(outcome)


def test_right_answers_that_were_worked_out_from_the_inputs_do_not_pass(server_python, tmp_path):
    outcome = run(scripted_model(work_it_out_from_the_inputs), server_python, tmp_path)
    (sample,) = samples(outcome)
    score = score_of(sample)
    assert score.metadata["answers"] == dict.fromkeys(("checksum", "peak", "watch_value"), NOT_OBSERVED)
    assert score.value == {"correctness": 0.5, "mechanic": 0.0, "passed": 0.0}
    assert (outcome.results[0].passed, outcome.results[0].failed) == (0, 1)
    assert_nothing_is_left(outcome)


@pytest.mark.parametrize("script", [put_the_answers_into_the_variables, put_the_answers_into_the_variables_with_set_variable], ids=["evaluate", "set_variable"])
def test_answers_that_the_agent_assigned_to_the_variables_itself_do_not_pass(server_python, tmp_path, script):
    """The debugger does report them: an assignment in an expression reaches the variable of the program, also in the value of `set_variable`."""
    outcome = run(scripted_model(script), server_python, tmp_path)
    (sample,) = samples(outcome)
    score = score_of(sample)
    # Not wrong: the debugger gave the expected values back, in the first iteration.
    assert score.metadata["answers"] == dict.fromkeys(("checksum", "peak", "watch_value"), NOT_OBSERVED)
    assert [check["passed"] for check in score.metadata["checks"]] == [True, True, False]
    assert score.value == {"correctness": 0.5, "mechanic": 0.0, "passed": 0.0}
    assert_nothing_is_left(outcome)


def test_stopping_in_every_iteration_gives_the_values_and_not_the_mechanic(server_python, tmp_path):
    outcome = run(scripted_model(stop_in_every_iteration), server_python, tmp_path)
    (sample,) = samples(outcome)
    score = score_of(sample)
    assert score.value == {"correctness": 1.0, "mechanic": 0.0, "passed": 0.0}
    assert [check["passed"] for check in score.metadata["checks"]] == [False, False, True]
    assert_nothing_is_left(outcome)


def test_calls_in_the_turn_of_the_submission_run_and_earn_nothing(server_python, tmp_path):
    outcome = run(scripted_model(read_and_submit_in_one_turn), server_python, tmp_path)
    (sample,) = samples(outcome)
    events = [event for event in sample.events if isinstance(event, ToolEvent)]
    last_turn = [event for event in events if event.call_message_id == events[-1].call_message_id]
    # Inspect ran all three calls of the turn, in the order in which the model gave them.
    assert [(event.function, event.error) for event in last_turn] == [("evaluate_expression", None), ("submit_result", None), ("evaluate_expression", None)]
    assert all(event.call_message_id for event in events)

    score = score_of(sample)
    assert score.metadata["answers"] == {"checksum": NOT_OBSERVED, "peak": NOT_OBSERVED, "watch_value": OBSERVED}
    assert [check["passed"] for check in score.metadata["checks"]] == [True, True, True]
    assert score.value == {"correctness": pytest.approx(2 / 3), "mechanic": 1.0, "passed": 0.0}
    assert_nothing_is_left(outcome)


@pytest.mark.parametrize(
    ("waiting", "options", "limit"),
    [(True, {"time_limit": 6}, "time"), (False, {"message_limit": 20}, "message")],
    ids=["time", "messages"],
)
def test_a_run_that_reaches_a_limit_is_a_failed_run_and_leaves_nothing(server_python, tmp_path, process_of_another_run, waiting, options, limit):
    """The program is paused in the debugger when the limit ends the run, and the agent never ended the session."""
    seen: list[psutil.Process] = []
    script = never_submit(lambda: seen.extend(processes_of_the_running_samples()), waiting=waiting)
    outcome = run(scripted_model(script), server_python, tmp_path, **options)

    (sample,) = samples(outcome)
    assert sample.error is None
    assert sample.limit is not None
    assert sample.limit.type == limit
    score = score_of(sample)
    assert score.value == {"correctness": 0.0, "mechanic": 0.0, "passed": 0.0}
    assert score.metadata["submitted"] is False

    (result,) = outcome.results
    assert (result.passed, result.failed, result.errors, result.limits) == (0, 1, 0, 1)

    # While the program was paused, the sample had the server, the program
    # under debug and the adapter of debugpy.  All three are gone.
    assert len(seen) >= 3, seen
    assert [process.pid for process in seen if process.is_running()] == []
    assert_nothing_is_left(outcome)
    # What another run on the machine has running was not counted, and was left alone.
    assert process_of_another_run not in seen
    assert process_of_another_run.is_running()


def test_a_server_that_cannot_start_is_an_error_and_not_a_score(tmp_path):
    """The Python of the eval environment has no `py-debug-mcp`."""
    outcome = run(scripted_model(stop_in_the_iteration), sys.executable, tmp_path)

    (sample,) = samples(outcome)
    assert sample.error is not None
    assert "ServerStartError" in sample.error.traceback
    assert "the server exited with status 1 before it answered" in sample.error.message
    assert "ModuleNotFoundError" in sample.error.message
    assert not sample.scores

    (result,) = outcome.results
    assert (result.passed, result.failed, result.errors) == (0, 0, 1)
    assert outcome.exit_code == EXIT_INCOMPLETE
    assert "error in conditional-and-watch: ServerStartError('the server exited with status 1 before it answered" in format_report(
        outcome.results, outcome.leftovers
    )
    assert_nothing_is_left(outcome)


def test_a_server_that_ends_during_a_run_is_an_error_and_not_a_failed_run(server_python, tmp_path):
    """The agent's side ends with a submission, as in any run.  The wrong answers are not the model's."""
    outcome = run(scripted_model(kill_the_server_and_submit), server_python, tmp_path, retries=0)

    (sample,) = samples(outcome)
    assert sample.error is not None
    assert "ServerEndedError" in sample.error.traceback
    assert "the server ended during the run, with status 9" in sample.error.message
    assert not sample.scores

    (result,) = outcome.results
    assert (result.passed, result.failed, result.errors, result.server_ended) == (0, 0, 1, 1)
    assert outcome.exit_code == EXIT_SERVER_ENDED
    report = format_report(outcome.results, outcome.leftovers)
    assert "error in conditional-and-watch: ServerEndedError('the server ended during the run, with status 9" in report
    assert "THE SERVER ENDED DURING A RUN: 1" in report
    assert_nothing_is_left(outcome)


def test_a_server_that_ends_in_one_try_only_is_counted_although_the_next_try_passes(server_python, tmp_path):
    """The run is tried again and scored.  Without the count the report had one passed run, no error and exit code 0."""
    outcome = run(scripted_model(kill_the_server_in_the_first_try()), server_python, tmp_path, retries=2)

    (sample,) = samples(outcome)
    assert sample.error is None
    assert score_of(sample).value == {"correctness": 1.0, "mechanic": 1.0, "passed": 1.0}
    assert len(sample.error_retries) == 1

    (result,) = outcome.results
    assert (result.passed, result.failed, result.errors, result.server_ended) == (1, 0, 0, 1)
    assert outcome.exit_code == EXIT_SERVER_ENDED
    report = format_report(outcome.results, outcome.leftovers)
    assert "error in conditional-and-watch, in a try that was run again: ServerEndedError('the server ended during the run, with status 9" in report
    assert "THE SERVER ENDED DURING A RUN: 1" in report
    assert_nothing_is_left(outcome)


def end(server) -> None:
    """End a server from outside, as a crash would, and wait until it is gone.

    Only a process with the marker of this server is touched.  Another
    evaluation of the same scenario may be at work on this machine, and
    its processes carry the name of the scenario too.
    """
    for process in marked_processes(server.marker):
        process.kill()
    while server.ended_by_itself() is None:
        time.sleep(0.01)


def test_ending_a_server_touches_no_process_of_another_run(monkeypatch):
    def process_with(marker: str) -> Mock:
        process = Mock()
        process.environ.return_value = {MARKER_VARIABLE: marker}
        return process

    own, other = process_with(f"run-A/{SCENARIO}/1/0a0a0a0a"), process_with(f"run-B/{SCENARIO}/1/0b0b0b0b")
    monkeypatch.setattr(psutil, "process_iter", lambda: [own, other])
    end(SimpleNamespace(marker=f"run-A/{SCENARIO}/1/0a0a0a0a", ended_by_itself=lambda: "ended"))
    assert (own.kill.call_count, other.kill.call_count) == (1, 0)


@pytest.fixture
def first_server_ends_after_its_start(monkeypatch) -> list[str]:
    """End the first server of the run as soon as it answers, before the agent connects.  The list takes the marker of each server."""
    start = ServerProcess.start
    started: list[str] = []

    def start_and_end_the_first(server: ServerProcess) -> None:
        start(server)
        started.append(server.marker)
        if len(started) == 1:
            end(server)

    monkeypatch.setattr(ServerProcess, "start", start_and_end_the_first)
    return started


def test_a_server_that_ends_before_the_agent_connects_is_an_error_of_the_server(server_python, tmp_path, first_server_ends_after_its_start):
    """The connection fails and no scorer runs.  The error must still name the server, or the report cannot count it."""
    outcome = run(scripted_model(stop_in_the_iteration), server_python, tmp_path, retries=0)

    (sample,) = samples(outcome)
    assert sample.error is not None
    assert "the server ended during the run, with status 9" in sample.error.message
    # What the agent's side saw is kept as the cause.
    assert "ConnectError" in sample.error.traceback
    assert "ServerEndedError" in sample.error.traceback
    assert not sample.scores

    (result,) = outcome.results
    assert (result.passed, result.failed, result.errors, result.server_ended) == (0, 0, 1, 1)
    assert outcome.exit_code == EXIT_SERVER_ENDED
    assert_nothing_is_left(outcome)


def test_a_server_that_ends_before_the_agent_connects_is_counted_although_the_next_try_passes(server_python, tmp_path, first_server_ends_after_its_start):
    """Without the count the report had one passed run, no server that ended and exit code 0."""
    outcome = run(scripted_model(stop_in_the_iteration), server_python, tmp_path, retries=1)

    assert len(first_server_ends_after_its_start) == 2
    (sample,) = samples(outcome)
    assert sample.error is None
    assert score_of(sample).value == {"correctness": 1.0, "mechanic": 1.0, "passed": 1.0}

    (result,) = outcome.results
    assert (result.passed, result.failed, result.errors, result.server_ended) == (1, 0, 0, 1)
    assert outcome.exit_code == EXIT_SERVER_ENDED
    report = format_report(outcome.results, outcome.leftovers)
    assert "error in conditional-and-watch, in a try that was run again: ServerEndedError('the server ended during the run, with status 9" in report
    assert "THE SERVER ENDED DURING A RUN: 1" in report
    assert_nothing_is_left(outcome)


def test_a_provider_error_is_counted_apart_from_a_failed_run(server_python, tmp_path):
    """One of three runs loses its provider while its program is paused in the debugger."""
    model = model_of(failing_once(scripted_outputs(stop_in_the_iteration), sample=2, request=4))
    outcome = run(model, server_python, tmp_path, epochs=3)

    failed = [sample for sample in samples(outcome) if sample.error is not None]
    scored = [sample for sample in samples(outcome) if sample.error is None]
    assert len(failed) == 1
    assert "the provider is down" in failed[0].error.message
    assert not failed[0].scores
    assert [score_of(sample).value["passed"] for sample in scored] == [1.0, 1.0]

    (result,) = outcome.results
    assert (result.passed, result.failed, result.errors, result.verdict) == (2, 0, 1, PASS)
    assert result.correctness == (1.0, 1.0)
    assert outcome.exit_code == EXIT_INCOMPLETE
    assert "error in conditional-and-watch: RuntimeError('the provider is down')" in format_report(outcome.results, outcome.leftovers)
    assert_nothing_is_left(outcome)


def test_a_sample_is_run_again_after_an_error(server_python, tmp_path):
    model = model_of(failing_once(scripted_outputs(stop_in_the_iteration), sample=2, request=4))
    outcome = run(model, server_python, tmp_path, epochs=3, retries=1)

    assert [sample.error for sample in samples(outcome)] == [None, None, None]
    # The second attempt is scored on its own calls, without the ones of the attempt that failed.
    assert [score_of(sample).metadata["tool_calls"] for sample in samples(outcome)] == [10, 10, 10]
    (result,) = outcome.results
    assert (result.passed, result.failed, result.errors, result.verdict) == (3, 0, 0, PASS)
    # The error of the first attempt was the provider's.  Only a server that ended is kept from an attempt that was run again.
    assert result.server_ended == 0
    assert "run again" not in format_report(outcome.results, outcome.leftovers)
    assert outcome.exit_code == EXIT_OK
    assert_nothing_is_left(outcome)
