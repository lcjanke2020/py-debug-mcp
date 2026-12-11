"""Scenario: stop where an exception is raised that the program catches, and read what raised it."""

import ast
import random
from functools import cache
from typing import TYPE_CHECKING

from debug_evals.markers import resolve_markers
from debug_evals.scenarios.base import AT_A_REPORTED_STOP, FIXTURES, HOW_TO_READ, Instance, ONE_START, Scenario, listing
from debug_evals.scoring.breakpoints import lines_ever_set
from debug_evals.scoring.evidence import FunctionName, Place, Variable
from debug_evals.scoring.score import Answer, Check, best_session
from debug_evals.scoring.values import is_error_text


if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from debug_evals.scoring.trace import Timeline, ToolCall

NAME = "raised-exception"
FIXTURE = "raised_exception"
PROGRAM = "app.py"
FILTER = "raised"

# As in the fixture.  A test runs the fixture and compares.
FLOOR, CEILING, GAP = 100, 900, 7
CHECKS = ("check_floor", "check_ceiling", "check_gap")

READINGS = 8

PROMPT = """\
The program below, `{program}`, checks a list of readings. One reading fails its check: a function raises `ValueError`. `admit_all` catches the exception, so the program ends normally and prints nothing about it. Find with the debugger where the exception is raised, and for which value.

1. Start a debug session with `create_session` and exactly these arguments:
   - `script`: "{program}"
   - `cwd`: "{cwd}"
   - `runner`: []
   - `breakpoint_lines`: [{start}]

   Give no other argument. The default `python_executable` is the right interpreter here.
2. The program stops on line {start}, before any reading is checked. Make the debugger stop on raised exceptions: call `set_exception_breakpoints` with the filter `{filter}`. Then resume the program. Do not set line breakpoints in the check functions.
3. The program stops where the exception is raised. Report from that stop:
   - `raising_function`: the name of the function in which the program is paused;
   - `value`: the value of the parameter `value` of that function.
4. Call `submit_result` with the two values.

With this filter the debugger stops again for the same exception in each function that the exception passes through on its way to the handler. Report from the first of these stops.

{how_to_read}

{at_a_reported_stop}

{one_start}

{listing}
"""  # noqa: E501


def _offending_values(check: str) -> list[int]:
    """Return values that the dispatch in `admit` sends to *check* and that the check rejects."""
    return [value for value in range(30, 1000) if rejected_by(value) == check]


def rejected_by(value: int) -> str | None:
    """Return the check that rejects *value* in the program, or None if the value passes."""
    check = CHECKS[value % len(CHECKS)]
    fails = {"check_floor": value < FLOOR, "check_ceiling": value > CEILING, "check_gap": value % GAP == 0}[check]
    return check if fails else None


def _draw(seed: int) -> tuple[list[int], int, str]:
    """Return the readings of a seed, the position of the one that is rejected, and the check that rejects it."""
    generator = random.Random(seed)
    passing = [value for value in range(FLOOR, CEILING + 1) if rejected_by(value) is None]
    adjusted = [generator.choice(passing) for _ in range(READINGS)]
    offender, check = generator.randrange(2, READINGS), generator.choice(CHECKS)
    adjusted[offender] = generator.choice(_offending_values(check))
    return [value - index * 3 for index, value in enumerate(adjusted)], offender, check


def inputs(seed: int) -> dict[str, object]:
    return {"readings": _draw(seed)[0]}


def raise_state(readings: list[int]) -> dict[str, object]:
    """Return what raises in the program on these readings: the check, the value that it was given, and the position of the reading."""
    rejections = [(index, reading + index * 3) for index, reading in enumerate(readings) if rejected_by(reading + index * 3) is not None]
    if len(rejections) != 1:
        raise ValueError(f"{len(rejections)} readings are rejected, not one")
    index, value = rejections[0]
    return {"function": rejected_by(value), "value": value, "index": index}


@cache
def raise_lines() -> dict[str, int]:
    """Return the line of the `raise` statement of each check of the fixture."""
    tree = ast.parse((FIXTURES / FIXTURE / PROGRAM).read_text(encoding="utf-8"))
    functions = [node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name in CHECKS]
    return {function.name: next(node.lineno for node in ast.walk(function) if isinstance(node, ast.Raise)) for function in functions}


@cache
def check_lines() -> frozenset[int]:
    """Return the lines of the check functions of the fixture: each from its `def` to the end of its body."""
    tree = ast.parse((FIXTURES / FIXTURE / PROGRAM).read_text(encoding="utf-8"))
    functions = [node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name in CHECKS]
    return frozenset(line for function in functions for line in range(function.lineno, (function.end_lineno or function.lineno) + 1))


def instance(seed: int, directory: Path) -> Instance:
    state = raise_state(_draw(seed)[0])
    function = str(state["function"])
    start = resolve_markers(FIXTURES / FIXTURE / PROGRAM, ["START"])["START"]
    program = str(directory / PROGRAM)
    # The program is on this line only when the check fails: under an
    # exception stop, or at a line breakpoint.  Either way what the debugger
    # shows there is what raises.  The mechanic asks for the exception stop.
    at_the_raise = Place(program, line=raise_lines()[function], function=function)
    value = Variable("value", at_the_raise)
    return Instance(
        prompt=PROMPT.format(
            program=PROGRAM,
            cwd=directory,
            start=start,
            filter=FILTER,
            how_to_read=HOW_TO_READ,
            at_a_reported_stop=AT_A_REPORTED_STOP,
            one_start=ONE_START,
            listing=listing(FIXTURE, [PROGRAM]),
        ),
        answers=(
            Answer(
                "raising_function",
                "string",
                "Name of the function in which the program is paused when the exception is raised.",
                function,
                FunctionName(at_the_raise),
            ),
            Answer("value", "integer", "Value of the parameter `value` of that function at that stop.", state["value"], value),
        ),
        mechanic=_mechanic(program, function, value),
    )


def filters_before(calls: list[ToolCall], session_id: str | None, before: int) -> list[str] | None:
    """Return the exception filters of a session before the call at position *before*, or None if none were ever set."""
    filters = None
    for call in calls[:before]:
        if call.tool == "set_exception_breakpoints" and call.ok and call.session_id == session_id:
            given = call.arguments.get("filters")
            filters = [text for text in given if isinstance(text, str)] if isinstance(given, list) else []
    return filters


def _mechanic(program: str, function: str, value: Variable) -> Callable[[Timeline], list[Check]]:
    """Return the mechanic checks.

    The filter set before the resume, a stop for the exception in the
    function that raises, no line breakpoint in a check, and the value
    read at the stop for the exception.
    """
    anywhere = Place(program, reason="exception")

    def checks_of(timeline: Timeline, session_id: str | None) -> list[Check]:
        stops = [stop for stop in timeline.stops_of(session_id) if anywhere.holds(stop)]
        # An exception stops the program in every function that it passes
        # through.  The first of these stops is where it is raised.
        first = stops[0] if stops else None
        filters = filters_before(timeline.calls, session_id, first.resumed_at) if first is not None and first.resumed_at is not None else None
        if first is None:
            filter_detail = "the program did not stop for an exception"
        elif filters is None:
            filter_detail = "no filter was set before the resume"
        else:
            filter_detail = f"filters at the resume: {filters}"
        # The prompt forbids these.  With one on the line of a `raise` the
        # program stops there before the exception, and the answers can be
        # read without the filter having done anything.
        in_the_checks = sorted(lines_ever_set(timeline.calls, session_id, program) & check_lines())
        # The answers count on the line of the `raise` whatever stopped the
        # program there, and a run can be there before the exception: with
        # a breakpoint at the call and two steps, for instance.  The prompt
        # asks for the report from the stop for the exception.
        read = [text for text in value.reported_at(first) if not is_error_text(text)] if first is not None else []
        return [
            Check(f"the filter `{FILTER}` was set when the program was resumed towards the stop", filters is not None and FILTER in filters, filter_detail),
            Check(
                f"the first stop with the reason `exception` is in `{function}`",
                first is not None and first.function == function,
                f"stops for an exception: {[stop.function for stop in stops]}" if stops else "the program did not stop for an exception",
            ),
            Check(
                "no line breakpoint was set in a check function",
                not in_the_checks,
                f"line breakpoints in the check functions, on the lines {in_the_checks}" if in_the_checks else "",
            ),
            Check(
                "`value` was read at the first stop with the reason `exception`",
                bool(read),
                f"reported for `value` at that stop: {read}" if read else "the debugger reported nothing for `value` at that stop",
            ),
        ]

    return lambda timeline: best_session(timeline, lambda session_id: checks_of(timeline, session_id))


SCENARIO = Scenario(
    name=NAME,
    style="contract",
    capability="set_exception_breakpoints with the raised filter",
    fixture=FIXTURE,
    inputs=inputs,
    instance=instance,
)
