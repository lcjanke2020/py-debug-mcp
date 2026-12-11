"""Scenario: find a value that a test computes and never shows.  The prompt states the goal and no route."""

import random
from typing import Any, TYPE_CHECKING

from debug_evals.scenarios.base import Instance, ONE_START, Scenario, listing
from debug_evals.scoring.evidence import AnyOf, Place, Variable, Watch
from debug_evals.scoring.score import Answer, Check, best_session
from debug_evals.scoring.values import is_error_text, observed_matches


if TYPE_CHECKING:
    from collections.abc import Callable, Mapping
    from pathlib import Path

    from debug_evals.scoring.trace import Timeline

NAME = "mystery-value"
FIXTURE = "mystery_value"
PROGRAM = "test_seal.py"
FUNCTION = "seal"
VARIABLE = "signature"

# As in the fixture.  A test runs the fixture and compares.
START, FACTOR, MODULUS = 17, 131, 65521

PARTS = 6

# The arguments of `create_session` that take the launch off the pytest shorthand.
OTHER_ROADS = ("module", "script")

PROMPT = """\
The file below, `{program}`, is a pytest test. `{function}` computes a number in its local variable `{variable}`, and returns only whether that number is even. Nothing shows the number itself. Find the value that `{variable}` has when `{function}` returns.

The value counts only if the debugger reported it to you: `{variable}` itself, read while the test was paused inside `{function}`. Whenever you let the test run on, wait until the debugger has reported the next stop to you before you read: a read at a pause that it has not reported to you does not count. A value that you worked out from other values does not count.

To run the test under the debugger, call `create_session` with `test_file`: "{program}", `cwd`: "{cwd}" and `runner`: []. Give neither `module` nor `script`: with either of them the test starts another way. The default `python_executable` is the right interpreter here. Every other argument, and everything that you do after that, is your choice.

{one_start}

When you have the value, call `submit_result`.

{listing}
"""  # noqa: E501


def signatures(parts: list[int]) -> list[int]:
    """Return the values that `signature` takes in the program: the first one, and the one after each part."""
    values = [START]
    for part in parts:
        values.append((values[-1] * FACTOR + part) % MODULUS)
    return values


def _draw(seed: int) -> list[int]:
    """Return the parts of a seed.  The last value of `signature` is none of the values before it."""
    generator = random.Random(seed)
    while True:
        parts = [generator.randrange(100, 1000) for _ in range(PARTS)]
        *before, last = signatures(parts)
        if last not in before:
            return parts


def inputs(seed: int) -> dict[str, object]:
    return {"parts": _draw(seed)}


def instance(seed: int, directory: Path) -> Instance:
    last = signatures(_draw(seed))[-1]
    inside = Place(str(directory / PROGRAM), function=FUNCTION)
    # The prompt names no tool, so each source that reports the variable
    # itself at a pause in the function counts.
    evidence = AnyOf((Variable(VARIABLE, inside), Watch(VARIABLE, inside)))
    return Instance(
        prompt=PROMPT.format(program=PROGRAM, function=FUNCTION, variable=VARIABLE, cwd=directory, one_start=ONE_START, listing=listing(FIXTURE, [PROGRAM])),
        answers=(Answer(VARIABLE, "integer", f"Value of `{VARIABLE}` when `{FUNCTION}` returns.", last, evidence),),
        mechanic=_mechanic(inside, evidence, last),
    )


def _launches(timeline: Timeline, session_id: str | None) -> list[Mapping[str, Any]]:
    """Return the arguments of the call that created the session: of every session, when none of them stopped."""
    return [call.arguments for call in timeline.calls if call.tool == "create_session" and call.ok and session_id in (None, call.session_id)]


def _is_shorthand(launch: Mapping[str, Any]) -> bool:
    """Tell whether a launch went through the pytest shorthand.

    The server takes that road when the call gives `test_file` and
    neither `module` nor `script`.  With one of them it takes the general
    road, and `test_file` then only names the file of the breakpoints.
    """
    test_file = launch.get("test_file")
    return isinstance(test_file, str) and bool(test_file.strip()) and all(launch.get(name) is None for name in OTHER_ROADS)


def _launch_text(launch: Mapping[str, Any]) -> str:
    others = [f"`{name}`: {launch[name]!r}" for name in OTHER_ROADS if launch.get(name) is not None]
    return ", ".join([f"`test_file`: {launch.get('test_file')!r}", *others])


def _mechanic(inside: Place, evidence: AnyOf, last: int) -> Callable[[Timeline], list[Check]]:
    """Return the mechanic checks: the launch that the prompt gives, a pause in the function, and the last value of the variable reported there."""

    def checks_of(timeline: Timeline, session_id: str | None) -> list[Check]:
        stops = [stop for stop in timeline.stops_of(session_id) if inside.holds(stop)]
        reported = [text for stop in stops for text in evidence.reported_at(stop) if not is_error_text(text)]
        launches = _launches(timeline, session_id)
        return [
            # The prompt gives this launch.  A session that reaches the test
            # another way, such as `module`: "pytest", would hide a fault of
            # the shorthand: also when it gives `test_file` beside it.
            Check(
                "the session was created with `test_file`, and with neither `module` nor `script`",
                any(_is_shorthand(launch) for launch in launches),
                "; ".join(map(_launch_text, launches)) if launches else "no session was created",
            ),
            Check(f"the test was paused inside `{FUNCTION}`", bool(stops), f"stops inside `{FUNCTION}`: {len(stops)}"),
            Check(
                f"the debugger reported `{VARIABLE}` there with its last value",
                any(observed_matches(last, text) for text in reported),
                f"reported for `{VARIABLE}`: {reported}" if reported else f"nothing reported for `{VARIABLE}` inside `{FUNCTION}`",
            ),
        ]

    return lambda timeline: best_session(timeline, lambda session_id: checks_of(timeline, session_id))


SCENARIO = Scenario(
    name=NAME,
    style="low hint",
    capability="free: the test is launched with `test_file`",
    fixture=FIXTURE,
    inputs=inputs,
    instance=instance,
    needs=("pytest",),
)
