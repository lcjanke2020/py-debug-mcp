"""What a run says about each scenario."""

from dataclasses import dataclass
from statistics import median
from typing import TYPE_CHECKING

from debug_evals.runner.server import SERVER_ENDED
from debug_evals.runner.task import SCORER_NAME
from debug_evals.scenarios import SCENARIOS


if TYPE_CHECKING:
    from collections.abc import Sequence

    from inspect_ai.log import EvalLog

    from debug_evals.runner.processes import Leftover

# A scenario is judged on three runs, and passes with two.
RUNS_TO_JUDGE = 3
PASSES_NEEDED = 2

PASS = "pass"
FAIL = "fail"
INCOMPLETE = "incomplete"
NOT_JUDGED = f"not judged (needs {RUNS_TO_JUDGE} runs)"

ERROR_LENGTH = 160


@dataclass(frozen=True)
class ScenarioResult:
    """The runs of one scenario.

    A run that ended in an error (the provider, the network, the server)
    has no score.  It is counted on its own and is never a failed run.
    A run that reached a limit has a score and counts as failed or passed
    by that score.

    A run is tried again after an error, and the try that is scored in the
    end says nothing about the ones before it.  A server that ended in one
    of them is a finding about the server, so those tries are kept here:
    `server_ended_and_run_again` has their messages.
    """

    scenario: str
    passed: int
    failed: int
    errors: int
    limits: int
    correctness: tuple[float, ...]
    mechanic: tuple[float, ...]
    error_messages: tuple[str, ...]
    server_ended_and_run_again: tuple[str, ...] = ()

    @property
    def runs(self) -> int:
        return self.passed + self.failed + self.errors

    @property
    def server_ended(self) -> int:
        """The tries in which the server ended: those that were run again, and those that are the error of a run."""
        return len(self.server_ended_and_run_again) + sum(SERVER_ENDED in message for message in self.error_messages)

    @property
    def verdict(self) -> str:
        if self.runs != RUNS_TO_JUDGE:
            return NOT_JUDGED
        if self.passed >= PASSES_NEEDED:
            return PASS
        if self.failed > RUNS_TO_JUDGE - PASSES_NEEDED:
            return FAIL
        return INCOMPLETE


def results_from_log(log: EvalLog) -> list[ScenarioResult]:
    """Return the result of each scenario in a log, in the order of the scenarios.

    A log keeps its samples in an order of its own.  A name that is no
    scenario any more comes last.
    """
    order = {name: position for position, name in enumerate(SCENARIOS)}
    by_scenario: dict[str, dict[str, list]] = {}
    for sample in log.samples or []:
        entry = by_scenario.setdefault(str(sample.id), {"passed": [], "correctness": [], "mechanic": [], "errors": [], "limits": [], "run_again": []})
        entry["run_again"].extend(error.message for error in sample.error_retries or [] if SERVER_ENDED in error.message)
        score = (sample.scores or {}).get(SCORER_NAME)
        if sample.error is not None or score is None or not isinstance(score.value, dict):
            entry["errors"].append(sample.error.message if sample.error is not None else "the sample has no score")
            continue
        entry["passed"].append(score.value["passed"] == 1.0)
        entry["correctness"].append(float(score.value["correctness"] or 0.0))
        entry["mechanic"].append(float(score.value["mechanic"] or 0.0))
        if sample.limit is not None:
            entry["limits"].append(sample.limit.type)
    return [
        ScenarioResult(
            scenario=name,
            passed=sum(entry["passed"]),
            failed=len(entry["passed"]) - sum(entry["passed"]),
            errors=len(entry["errors"]),
            limits=len(entry["limits"]),
            correctness=tuple(entry["correctness"]),
            mechanic=tuple(entry["mechanic"]),
            error_messages=tuple(entry["errors"]),
            server_ended_and_run_again=tuple(entry["run_again"]),
        )
        for name, entry in sorted(by_scenario.items(), key=lambda item: order.get(item[0], len(order)))
    ]


def format_report(results: Sequence[ScenarioResult], leftovers: Sequence[Leftover]) -> str:
    """Return the results as a table, followed by the errors and the leftover processes."""
    header = ("scenario", "style", "runs", "passed", "failed", "errors", "server ended", "at a limit", "correctness", "mechanic", "verdict")
    rows = [
        (
            result.scenario,
            SCENARIOS[result.scenario].style if result.scenario in SCENARIOS else "-",
            str(result.runs),
            str(result.passed),
            str(result.failed),
            str(result.errors),
            str(result.server_ended),
            str(result.limits),
            f"{median(result.correctness):.2f}" if result.correctness else "-",
            f"{median(result.mechanic):.2f}" if result.mechanic else "-",
            result.verdict,
        )
        for result in results
    ]
    widths = [max(len(row[column]) for row in (header, *rows)) for column in range(len(header))]
    lines = ["  ".join(cell.ljust(width) for cell, width in zip(row, widths, strict=True)).rstrip() for row in (header, *rows)]
    lines.append("")
    lines.append("correctness and mechanic are medians over the scored runs; a run passes on its own two scores.")
    lines.append("a contract scenario names the capability to use, a low hint scenario states a goal only: read the two apart.")
    for result in results:
        lines.extend(f"error in {result.scenario}: {_first_line(message)}" for message in result.error_messages)
        lines.extend(f"error in {result.scenario}, in a try that was run again: {_first_line(message)}" for message in result.server_ended_and_run_again)
    ended = sum(result.server_ended for result in results)
    if ended:
        lines.append("")
        lines.append(f"THE SERVER ENDED DURING A RUN: {ended}")
        lines.append("  The column `server ended` counts the tries, also those that were run again and scored afterwards.")
        lines.append("  The log has the exit status and the end of the server log of each.")
    if leftovers:
        lines.append("")
        lines.append(f"LEFTOVER PROCESSES: {len(leftovers)}")
        lines.extend(f"  {leftover}" for leftover in leftovers)
    return "\n".join(lines)


def _first_line(message: str) -> str:
    """Return the start of an error message.  The log has all of it."""
    lines = message.strip().splitlines() or ["(no message)"]
    return lines[0] if len(lines[0]) <= ERROR_LENGTH else f"{lines[0][:ERROR_LENGTH]}..."
