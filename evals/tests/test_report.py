from types import SimpleNamespace

import pytest

from debug_evals.cli import EXIT_INCOMPLETE, EXIT_LEFTOVER, EXIT_OK, EXIT_SERVER_ENDED, Outcome
from debug_evals.runner.processes import Leftover
from debug_evals.runner.report import FAIL, INCOMPLETE, NOT_JUDGED, PASS, ScenarioResult, format_report, results_from_log
from debug_evals.runner.task import SCORER_NAME


def result(passed: int, failed: int, errors: int = 0, **changes) -> ScenarioResult:
    scores = (1.0,) * passed + (0.0,) * failed
    fields = {
        "scenario": "conditional-and-watch",
        "passed": passed,
        "failed": failed,
        "errors": errors,
        "limits": 0,
        "correctness": scores,
        "mechanic": scores,
        "error_messages": ("RuntimeError('the provider is down')",) * errors,
    }
    return ScenarioResult(**{**fields, **changes})


def outcome(results, leftovers=(), status="success") -> Outcome:
    return Outcome(log=SimpleNamespace(status=status), results=list(results), leftovers=list(leftovers), seed=1)  # type: ignore[arg-type]


SERVER_ENDED = "ServerEndedError('the server ended during the run, with status 9\\n--- end of the server log ---\\n...')"
PROVIDER_DOWN = "RuntimeError('the provider is down')"


def sample(*, passed: bool | None, error: str | None = None, run_again: tuple[str, ...] = (), scenario: str = "conditional-and-watch"):
    """A sample of a log, as far as the report reads it.  *run_again* has the errors of the tries before the last one."""
    value = None if passed is None else {"correctness": float(passed), "mechanic": float(passed), "passed": float(passed)}
    return SimpleNamespace(
        id=scenario,
        error=None if error is None else SimpleNamespace(message=error),
        error_retries=[SimpleNamespace(message=message) for message in run_again] or None,
        scores=None if value is None else {SCORER_NAME: SimpleNamespace(value=value)},
        limit=None,
    )


LEFTOVER = Leftover(pid=4242, marker="run-1/conditional-and-watch/1/abcd", command="python app.py", killed=True)


class TestVerdict:
    @pytest.mark.parametrize(
        ("passed", "failed", "errors", "verdict"),
        [
            (3, 0, 0, PASS),
            (2, 1, 0, PASS),
            (2, 0, 1, PASS),
            (1, 2, 0, FAIL),
            (0, 3, 0, FAIL),
            (0, 2, 1, FAIL),
            # One more scored run could decide it either way.
            (1, 1, 1, INCOMPLETE),
            (1, 0, 2, INCOMPLETE),
            (0, 1, 2, INCOMPLETE),
            (0, 0, 3, INCOMPLETE),
        ],
    )
    def test_a_scenario_passes_with_two_of_three_runs(self, passed, failed, errors, verdict):
        assert result(passed, failed, errors).verdict == verdict

    @pytest.mark.parametrize(("passed", "failed"), [(1, 0), (0, 1), (2, 0), (4, 0), (5, 5)])
    def test_another_number_of_runs_is_not_judged(self, passed, failed):
        assert result(passed, failed).verdict == NOT_JUDGED


class TestExitCode:
    def test_a_complete_run_is_fine_whatever_the_scenarios_did(self):
        assert outcome([result(3, 0)]).exit_code == EXIT_OK
        assert outcome([result(0, 3)]).exit_code == EXIT_OK
        assert outcome([result(1, 0)]).exit_code == EXIT_OK

    def test_a_run_with_an_error_is_incomplete(self):
        assert outcome([result(3, 0), result(2, 0, 1)]).exit_code == EXIT_INCOMPLETE
        assert outcome([result(1, 1, 1)]).exit_code == EXIT_INCOMPLETE
        assert outcome([result(3, 0)], status="error").exit_code == EXIT_INCOMPLETE
        assert outcome([result(3, 0)], status="cancelled").exit_code == EXIT_INCOMPLETE

    def test_a_server_that_ended_is_never_a_complete_run(self):
        """Not when every run passed after a second try, and not when another run has an error of the provider."""
        assert outcome([result(3, 0, server_ended_and_run_again=(SERVER_ENDED,))]).exit_code == EXIT_SERVER_ENDED
        assert outcome([result(3, 0), result(0, 3, server_ended_and_run_again=(SERVER_ENDED,), scenario="other")]).exit_code == EXIT_SERVER_ENDED
        assert outcome([result(2, 0, 1, error_messages=(SERVER_ENDED,))]).exit_code == EXIT_SERVER_ENDED
        assert outcome([result(2, 0, 1), result(3, 0, server_ended_and_run_again=(SERVER_ENDED,), scenario="other")]).exit_code == EXIT_SERVER_ENDED
        assert outcome([result(2, 0, 1)]).exit_code == EXIT_INCOMPLETE

    def test_a_leftover_process_outweighs_everything(self):
        assert outcome([result(3, 0)], [LEFTOVER]).exit_code == EXIT_LEFTOVER
        assert outcome([result(1, 1, 1)], [LEFTOVER]).exit_code == EXIT_LEFTOVER
        assert outcome([result(3, 0, server_ended_and_run_again=(SERVER_ENDED,))], [LEFTOVER]).exit_code == EXIT_LEFTOVER


class TestServerEnded:
    """A try in which the server ended is counted, whatever the next try of that run did."""

    def test_the_tries_that_were_run_again_and_the_errors_of_a_run_are_counted(self):
        assert result(3, 0).server_ended == 0
        assert result(2, 0, 1).server_ended == 0
        assert result(3, 0, server_ended_and_run_again=(SERVER_ENDED, SERVER_ENDED)).server_ended == 2
        assert result(2, 0, 1, error_messages=(SERVER_ENDED,)).server_ended == 1
        assert result(1, 0, 2, error_messages=(SERVER_ENDED, PROVIDER_DOWN), server_ended_and_run_again=(SERVER_ENDED,)).server_ended == 2

    def test_a_log_keeps_the_server_that_ended_in_a_try_that_was_run_again(self):
        log = SimpleNamespace(
            samples=[
                sample(passed=True, run_again=(SERVER_ENDED,)),
                sample(passed=False, run_again=(PROVIDER_DOWN, SERVER_ENDED)),
                sample(passed=None, error=SERVER_ENDED, run_again=(SERVER_ENDED, PROVIDER_DOWN)),
                sample(passed=True, run_again=(PROVIDER_DOWN,), scenario="other"),
                sample(passed=True, scenario="other"),
            ]
        )
        first, other = results_from_log(log)  # type: ignore[arg-type]
        assert (first.passed, first.failed, first.errors) == (1, 1, 1)
        assert first.server_ended_and_run_again == (SERVER_ENDED, SERVER_ENDED, SERVER_ENDED)
        assert first.error_messages == (SERVER_ENDED,)
        assert first.server_ended == 4
        assert (other.passed, other.server_ended, other.server_ended_and_run_again) == (2, 0, ())

    def test_the_report_names_each_of_them(self):
        ended = result(3, 0, server_ended_and_run_again=(SERVER_ENDED,))
        report = format_report([ended, result(2, 0, 1, error_messages=(SERVER_ENDED,), scenario="other"), result(3, 0, scenario="third")], [])
        rows = [line.split() for line in report.splitlines()[1:4]]
        assert [(row[0], row[5], row[6]) for row in rows] == [("conditional-and-watch", "0", "1"), ("other", "1", "1"), ("third", "0", "0")]
        assert "error in conditional-and-watch, in a try that was run again: ServerEndedError('the server ended during the run, with status 9" in report
        assert "error in other: ServerEndedError('the server ended during the run, with status 9" in report
        assert "THE SERVER ENDED DURING A RUN: 2" in report

    def test_a_report_without_one_says_nothing_about_it(self):
        report = format_report([result(2, 0, 1), result(3, 0, scenario="other")], [])
        assert "THE SERVER ENDED" not in report
        assert "run again" not in report


class TestResultsFromLog:
    def test_the_results_follow_the_order_of_the_scenarios_and_an_unknown_name_comes_last(self):
        def sample(name: str, passed: float) -> SimpleNamespace:
            score = SimpleNamespace(value={"passed": passed, "correctness": passed, "mechanic": passed})
            return SimpleNamespace(id=name, error=None, error_retries=None, limit=None, scores={SCORER_NAME: score})

        log = SimpleNamespace(
            samples=[sample("a-scenario-of-old", 1.0), sample("mystery-value", 1.0), sample("conditional-and-watch", 0.0), sample("mystery-value", 0.0)]
        )
        results = results_from_log(log)  # type: ignore[arg-type]
        assert [(result.scenario, result.passed, result.failed) for result in results] == [
            ("conditional-and-watch", 0, 1),
            ("mystery-value", 1, 1),
            ("a-scenario-of-old", 1, 0),
        ]


class TestFormat:
    def test_the_table_has_a_row_for_each_scenario_with_medians(self):
        mixed = result(2, 1, correctness=(1.0, 0.5, 1.0), mechanic=(1.0, 0.0, 1.0), limits=1)
        report = format_report([mixed, result(0, 0, 3, scenario="other")], [])
        header, first, second = report.splitlines()[:3]
        columns = ["scenario", "style", "runs", "passed", "failed", "errors", "server", "ended"]
        assert header.split() == [*columns, "at", "a", "limit", "correctness", "mechanic", "verdict"]
        assert first.split() == ["conditional-and-watch", "contract", "3", "2", "1", "0", "0", "1", "1.00", "1.00", "pass"]
        assert second.split() == ["other", "-", "3", "0", "0", "3", "0", "0", "-", "-", "incomplete"]
        assert report.count("error in other: RuntimeError('the provider is down')") == 3
        assert "LEFTOVER" not in report

    def test_each_row_names_the_style_of_its_scenario(self):
        report = format_report([result(3, 0), result(3, 0, scenario="mystery-value")], [])
        _, contract, low_hint = report.splitlines()[:3]
        assert contract.split()[:2] == ["conditional-and-watch", "contract"]
        assert low_hint.split()[:3] == ["mystery-value", "low", "hint"]
        assert "read the two apart" in report

    def test_a_long_error_is_cut_and_an_empty_one_is_named(self):
        report = format_report([result(0, 0, 2, error_messages=("x" * 500 + "\nsecond line", ""))], [])
        assert f"error in conditional-and-watch: {'x' * 160}...\n" in report
        assert "second line" not in report
        assert "error in conditional-and-watch: (no message)" in report

    def test_leftover_processes_are_listed(self):
        still_there = Leftover(pid=4343, marker="run-1/x/2/ef", command="python -m debugpy", killed=False)
        report = format_report([result(3, 0)], [LEFTOVER, still_there])
        assert "LEFTOVER PROCESSES: 2" in report
        assert "pid 4242 (killed by the runner), marker run-1/conditional-and-watch/1/abcd: python app.py" in report
        assert "pid 4343 (STILL RUNNING), marker run-1/x/2/ef: python -m debugpy" in report
