"""The two scores of a run: correctness and mechanic.

Both are computed from the trace and the submission.  No model judges
anything.
"""

from dataclasses import dataclass
from statistics import fmean
from typing import Any, Literal, TYPE_CHECKING

from debug_evals.scoring.trace import Timeline, ToolCall, build_timeline, split_at_submission
from debug_evals.scoring.values import submitted_matches


if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

    from debug_evals.scoring.evidence import Evidence

# A run passes when both hold: every answer is right and was observed, and
# the trace shows every check.  A right answer without an observation
# scores 0.5.  That is for the reader of the report, and it does not pass:
# with a lower threshold one answer in two could be a guess, and one in
# four could be wrong.
PASSING_CORRECTNESS = 1.0
PASSING_MECHANIC = 1.0

OBSERVED = 1.0
NOT_OBSERVED = 0.5
WRONG = 0.0


@dataclass(frozen=True)
class Answer:
    """One value that the agent has to submit."""

    name: str
    # "integers" and "strings" are lists.
    kind: Literal["integer", "string", "integers", "strings"]
    description: str
    expected: Any
    evidence: Evidence
    # For a list: whether its elements may be submitted in any order.
    any_order: bool = False


@dataclass(frozen=True)
class Check:
    """One thing that the trace has to show."""

    name: str
    passed: bool
    detail: str = ""


@dataclass(frozen=True)
class RunScore:
    correctness: float
    mechanic: float
    # For each answer: OBSERVED, NOT_OBSERVED or WRONG.
    answers: dict[str, float]
    checks: list[Check]
    submitted: bool

    @property
    def passed(self) -> bool:
        return self.correctness >= PASSING_CORRECTNESS and self.mechanic >= PASSING_MECHANIC


def best_session(timeline: Timeline, checks_of: Callable[[str | None], list[Check]]) -> list[Check]:
    """Return the mechanic checks of the session that passes most of them.

    The checks of a scenario are about one course of events: a stop, what
    was done there, and where the program stopped next.  A session is
    therefore judged as a whole, and with several sessions in a run the
    best one counts.  *checks_of* gets None when no session ever stopped.
    """
    candidates = [checks_of(session_id) for session_id in timeline.sessions()] or [checks_of(None)]
    return max(candidates, key=lambda checks: sum(check.passed for check in checks))


def credited_timeline(calls: Sequence[ToolCall]) -> tuple[Timeline, Mapping[str, Any] | None]:
    """Return the timeline of the calls that count, and the submitted values."""
    credited, submission = split_at_submission(calls)
    return build_timeline(credited), submission


def score_answer(answer: Answer, submission: Mapping[str, Any] | None, timeline: Timeline) -> float:
    if submission is None or answer.name not in submission:
        return WRONG
    if not submitted_matches(answer.expected, submission[answer.name], any_order=answer.any_order):
        return WRONG
    return OBSERVED if answer.evidence.observed(answer.expected, timeline) else NOT_OBSERVED


def score_run(answers: Sequence[Answer], checks: Sequence[Check], timeline: Timeline, submission: Mapping[str, Any] | None) -> RunScore:
    per_answer = {answer.name: score_answer(answer, submission, timeline) for answer in answers}
    return RunScore(
        correctness=fmean(per_answer.values()) if per_answer else 0.0,
        mechanic=1.0 if checks and all(check.passed for check in checks) else 0.0,
        answers=per_answer,
        checks=list(checks),
        submitted=submission is not None,
    )
