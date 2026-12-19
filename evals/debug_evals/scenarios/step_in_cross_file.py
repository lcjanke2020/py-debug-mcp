"""Scenario: step into a function of another file, and read its arguments and the stack there."""

import itertools
import random
from typing import TYPE_CHECKING

from debug_evals.markers import resolve_markers
from debug_evals.scenarios.base import AT_A_REPORTED_STOP, FIXTURES, HOW_TO_READ, Instance, ONE_START, Scenario, listing
from debug_evals.scoring.breakpoints import functions_ever_set, lines_ever_set
from debug_evals.scoring.evidence import FrameNames, Place, Variable, frame_file, stack_frames_at
from debug_evals.scoring.score import Answer, Check, best_session
from debug_evals.scoring.values import same_file


if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from debug_evals.scoring.trace import Stop, Timeline

NAME = "step-in-cross-file"
FIXTURE = "step_in_cross_file"
PROGRAM = "app.py"
HELPER = "rules.py"

# As in the fixture.  A test runs the fixture and compares.
RULES = ("widen", "narrow", "wrap")

SAMPLES = 5

PROMPT = """\
The program below has two files. `{program}` picks one of the functions of `{helper}` at run time and calls it on line {call} of `{program}`. Find out with the debugger which function is called, with which arguments, and through which chain of calls.

1. Start a debug session with `create_session` and exactly these arguments:
   - `script`: "{program}"
   - `cwd`: "{cwd}"
   - `runner`: []
   - `breakpoint_lines`: [{call}]

   Give no other argument. The default `python_executable` is the right interpreter here.
2. The program stops on line {call} of `{program}`, before the call. Step into the call with `step_in`. Do not set a breakpoint in `{helper}`.
3. The program is then paused in the function of `{helper}` that was called. Report from that stop:
   - `amount` and `steps`: the values of the two parameters of that function;
   - `frames`: the names of all frames of the stack as `get_stack_trace` gives them, from the frame where the program is paused down to `<module>`.
4. Call `submit_result` with the three values.

{how_to_read}

{at_a_reported_stop}

{one_start}

{listing}
"""  # noqa: E501


def _draw(seed: int) -> list[int]:
    generator = random.Random(seed)
    return [generator.randrange(10, 100) for _ in range(SAMPLES)]


def inputs(seed: int) -> dict[str, object]:
    return {"samples": _draw(seed)}


def call_state(samples: list[int]) -> dict[str, object]:
    """Return what the call on the marked line is: the function, its arguments, and the stack inside it."""
    spread = max(samples) - min(samples)
    callee = RULES[sum(samples) % len(RULES)]
    route = ["direct", "checked"] if samples[0] % 2 else ["direct"]
    return {
        "callee": callee,
        "amount": (sum(samples) % 89 + 11) * 3 + spread,
        "steps": spread % 7 + 2,
        "frames": [callee, "apply", *route, "main", "<module>"],
    }


def instance(seed: int, directory: Path) -> Instance:
    state = call_state(_draw(seed))
    call = resolve_markers(FIXTURES / FIXTURE / PROGRAM, ["CALL"])["CALL"]
    program, helper = str(directory / PROGRAM), str(directory / HELPER)
    inside = Place(helper, function=str(state["callee"]))
    where = f"at the stop in `{HELPER}` after the step"
    return Instance(
        prompt=PROMPT.format(
            program=PROGRAM,
            helper=HELPER,
            cwd=directory,
            call=call,
            how_to_read=HOW_TO_READ,
            at_a_reported_stop=AT_A_REPORTED_STOP,
            one_start=ONE_START,
            listing=listing(FIXTURE, [PROGRAM, HELPER]),
        ),
        answers=(
            Answer("amount", "integer", f"Value of the parameter `amount` {where}.", state["amount"], Variable("amount", inside)),
            Answer("steps", "integer", f"Value of the parameter `steps` {where}.", state["steps"], Variable("steps", inside)),
            Answer(
                "frames",
                "strings",
                f"Names of all frames of the stack {where}, the frame where the program is paused first and `<module>` last.",
                state["frames"],
                FrameNames(inside),
            ),
        ),
        mechanic=_mechanic(Place(program, line=call), helper),
    )


def _mechanic(call_site: Place, helper: str) -> Callable[[Timeline], list[Check]]:
    """Return the mechanic checks: a stop at the call, `step_in` into the other file, a stack trace read there, and no breakpoint in the other file."""

    def entered_by_step_in(timeline: Timeline, stops: list[Stop]) -> tuple[Stop | None, str]:
        """Return the stop in the helper that `step_in` at the call site led to, or why there is none."""
        detail = f"no stop in `{HELPER}`"
        for previous, stop in itertools.pairwise(stops):
            if not same_file(helper, stop.file) or stop.resumed_at is None:
                continue
            resume = timeline.calls[stop.resumed_at].tool
            if not call_site.holds(previous):
                detail = f"the stop in `{HELPER}` did not follow the stop at the call"
            elif resume != "step_in":
                detail = f"`{resume}` led to the stop in `{HELPER}`, not `step_in`"
            elif stop.reason != "step":
                detail = f"the stop in `{HELPER}` has the reason `{stop.reason}`, not `step`"
            else:
                return stop, f"paused in `{stop.function}`"
        return None, detail

    def checks_of(timeline: Timeline, session_id: str | None) -> list[Check]:
        stops = timeline.stops_of(session_id)
        at_call = [stop for stop in stops if call_site.holds(stop)]
        entered, entered_detail = entered_by_step_in(timeline, stops)
        tops = [frame_file(frames[0]) for frames in stack_frames_at(entered) if frames] if entered is not None else []
        # The prompt forbids these.  A step that lands on one has the reason
        # `breakpoint`, and that run fails by the check of the step.  A step
        # into another function of the file does not land on it, and such a
        # run did what the prompt forbids all the same.
        in_the_helper = sorted(lines_ever_set(timeline.calls, session_id, helper))
        functions = sorted(functions_ever_set(timeline.calls, session_id).intersection(RULES))
        violations = []
        if in_the_helper:
            violations.append(f"breakpoints in `{HELPER}`, on the lines {in_the_helper}")
        if functions:
            violations.append(f"function breakpoints in `{HELPER}` on {', '.join(functions)}")
        return [
            Check(
                f"a stop on line {call_site.line} of `{PROGRAM}`, at a breakpoint",
                any(stop.reason == "breakpoint" for stop in at_call),
                f"stops on the line: {len(at_call)} (reasons: {', '.join(str(stop.reason) for stop in at_call) or 'none'})",
            ),
            Check(f"`step_in` from that stop led to a stop with the reason `step` in `{HELPER}`", entered is not None, entered_detail),
            Check(
                f"a stack trace was read at that stop, with its top frame in `{HELPER}`",
                any(same_file(helper, top) for top in tops),
                f"stack traces read at the stop: {len(tops)}" if entered is not None else "there was no such stop",
            ),
            Check(
                f"no breakpoint was set in `{HELPER}`",
                not violations,
                " and ".join(violations),
            ),
        ]

    return lambda timeline: best_session(timeline, lambda session_id: checks_of(timeline, session_id))


SCENARIO = Scenario(
    name=NAME,
    style="contract",
    capability="step_in into another file, stack trace",
    fixture=FIXTURE,
    inputs=inputs,
    instance=instance,
)
