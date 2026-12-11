"""Scenario: read a local and an attribute, change the local with `set_variable`, and read what the change does."""

import random
from typing import TYPE_CHECKING

from debug_evals.markers import resolve_markers
from debug_evals.scenarios.base import AT_A_REPORTED_STOP, FIXTURES, HOW_TO_READ, Instance, ONE_START, Scenario, listing
from debug_evals.scoring.evidence import Place, Variable, local_scope_references
from debug_evals.scoring.score import Answer, Check, best_session
from debug_evals.scoring.values import is_error_text, observed_matches, submitted_matches


if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from debug_evals.scoring.trace import Stop, Timeline, ToolCall

NAME = "inspect-and-mutate"
FIXTURE = "inspect_and_mutate"
PROGRAM = "app.py"
VARIABLE = "rate"

# As in the fixture.  A test runs the fixture and compares.
MODULUS = 9973

CODES = 6
# The values to set `rate` to.  The program never computes one of them:
# its own rate is at most 6 * 6 + 2.
NEW_RATES = range(41, 98)

PROMPT = """\
The program below, `{program}`, prices an order. Change one of its values while it runs, with the debugger, and report what the change does.

1. Start a debug session with `create_session` and exactly these arguments:
   - `script`: "{program}"
   - `cwd`: "{cwd}"
   - `runner`: []
   - `breakpoint_lines`: [{before}, {after}]

   Give no other argument. The default `python_executable` is the right interpreter here.
2. The program stops on line {before}, in `price`. Read two values there:
   - `rate_before`: the value of the local variable `{variable}`;
   - `unit_price`: the value of the attribute `unit_price` of the local variable `order`.
3. At the same stop, set the local variable `{variable}` to {new_rate} with `set_variable`.
4. Resume the program. It stops on line {after}. Read `total_after` there: the value of the local variable `total`.
5. Call `submit_result` with the three values.

{how_to_read}

{at_a_reported_stop}

{one_start}

{listing}
"""


def _draw(seed: int) -> tuple[list[int], int]:
    """Return the codes and the rate to set of a seed."""
    generator = random.Random(seed)
    return [generator.randrange(10, 100) for _ in range(CODES)], generator.choice(NEW_RATES)


def inputs(seed: int) -> dict[str, object]:
    return {"codes": _draw(seed)[0]}


def state(codes: list[int], new_rate: int) -> dict[str, int]:
    """Return what `price` holds: before the change, and after it with `rate` set to *new_rate*."""
    quantity = sum(codes) % 17 + 3
    unit_price = (codes[0] * codes[-1]) % 400 + 50
    rate = sum(code % 7 for code in codes) + 2
    return {
        "quantity": quantity,
        "unit_price": unit_price,
        "rate": rate,
        "total": (quantity * unit_price * rate + quantity) % MODULUS,
        "total_after": (quantity * unit_price * new_rate + quantity) % MODULUS,
    }


def instance(seed: int, directory: Path) -> Instance:
    codes, new_rate = _draw(seed)
    lines = resolve_markers(FIXTURES / FIXTURE / PROGRAM, ["BEFORE", "AFTER"])
    program = str(directory / PROGRAM)
    values = state(codes, new_rate)
    before, after = Place(program, line=lines["BEFORE"]), Place(program, line=lines["AFTER"])
    return Instance(
        prompt=PROMPT.format(
            program=PROGRAM,
            cwd=directory,
            before=lines["BEFORE"],
            after=lines["AFTER"],
            variable=VARIABLE,
            new_rate=new_rate,
            how_to_read=HOW_TO_READ + " For the attribute, the name is `order.unit_price`, and the variables are those of `order`.",
            at_a_reported_stop=AT_A_REPORTED_STOP,
            one_start=ONE_START,
            listing=listing(FIXTURE, [PROGRAM]),
        ),
        answers=(
            Answer(
                "rate_before",
                "integer",
                f"Value of `{VARIABLE}` at the stop on line {lines['BEFORE']}, before you changed it.",
                values["rate"],
                Variable(VARIABLE, before),
            ),
            Answer(
                "unit_price",
                "integer",
                f"Value of `order.unit_price` at the stop on line {lines['BEFORE']}.",
                values["unit_price"],
                Variable("order.unit_price", before),
            ),
            Answer(
                "total_after",
                "integer",
                f"Value of `total` at the stop on line {lines['AFTER']}, after you changed `{VARIABLE}`.",
                values["total_after"],
                Variable("total", after),
            ),
        ),
        mechanic=_mechanic(before, after, new_rate),
    )


def _changes(stop: Stop, new_rate: int) -> tuple[list[int], str]:
    """Return the positions of the calls at *stop* that set the variable to the new value, and what to say about them.

    `set_variable` answers with the value that the variable has after the
    call.  It reports success also when the debugger could not read the
    new value, and the variable then keeps the old one.  So the answer has
    to show the new value.  That proves the change while the variable is
    the program's: `rate + 22` as the value is a change like `47`.  Once
    the agent has assigned the variable, with an expression for instance,
    the new value may be there already, and the answer shows it whatever
    the call gave.  From then on the call has to give the new value itself.
    """
    scopes = local_scope_references(stop)
    attempts: list[tuple[int, ToolCall]] = [(position, call) for position, call in stop.calls if call.tool == "set_variable"]
    named = [(position, call) for position, call in attempts if call.arguments.get("name") == VARIABLE]
    in_scope = [(position, call) for position, call in named if call.arguments.get("variables_reference") in scopes]
    shown = [(position, call) for position, call in in_scope if observed_matches(new_rate, _reported(call))]
    done = [position for position, call in shown if VARIABLE not in stop.written_by(position - 1) or submitted_matches(new_rate, call.arguments.get("value"))]
    if done:
        return done, f"`{VARIABLE}` is {new_rate} after the call"
    if shown:
        given = shown[-1][1].arguments.get("value")
        return [], f"`{VARIABLE}` is {new_rate} after the call, but it was assigned before the call, and the call gave {given!r} as the value, not {new_rate}"
    if in_scope:
        return [], f"after the call the debugger reports `{VARIABLE}` as {_reported(in_scope[-1][1])!r}, not {new_rate}"
    if named:
        return [], f"`{VARIABLE}` was set in another place than the Locals scope of the stopped frame"
    return [], "no `set_variable` call for the variable at the stop" if not attempts else f"`set_variable` was called for other names than `{VARIABLE}`"


def _reported(call: ToolCall) -> object:
    body = call.data.get("body")
    return body.get("value") if isinstance(body, dict) else None


def _mechanic(before: Place, after: Place, new_rate: int) -> Callable[[Timeline], list[Check]]:
    """Return the mechanic checks: a stop, the change there, a resume, and a look at the result at the next stop."""
    total = Variable("total", after)

    def checks_of(timeline: Timeline, session_id: str | None) -> list[Check]:
        stops = timeline.stops_of(session_id)
        first = next((stop for stop in stops if before.holds(stop)), None)
        changes, change_detail = _changes(first, new_rate) if first is not None else ([], "the program did not stop on the line")
        # The first stop on the later line that a resume after the change led to.
        resumed_after = [stop for stop in stops if changes and stop.resumed_at is not None and stop.resumed_at > changes[0]]
        later = next((stop for stop in resumed_after if after.holds(stop)), None)
        reported = [text for text in total.reported_at(later) if not is_error_text(text)] if later is not None else []
        return [
            Check(f"a stop on line {before.line}", first is not None, "" if first is not None else "the program did not stop on the line"),
            Check(f"`set_variable` set `{VARIABLE}` to {new_rate} at that stop, in the Locals scope of the stopped frame", bool(changes), change_detail),
            Check(
                f"the program was resumed after the change and stopped on line {after.line}",
                later is not None,
                "" if later is not None else f"no stop on line {after.line} after the change (stops after it: {len(resumed_after)})",
            ),
            Check(
                "`total` was read at that stop",
                bool(reported),
                f"reported for `total`: {reported}" if reported else "the debugger reported nothing for `total` at the stop after the change",
            ),
        ]

    return lambda timeline: best_session(timeline, lambda session_id: checks_of(timeline, session_id))


SCENARIO = Scenario(
    name=NAME,
    style="contract",
    capability="locals, object attributes, set_variable",
    fixture=FIXTURE,
    inputs=inputs,
    instance=instance,
)
