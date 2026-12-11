"""Scenario: stop in one iteration of a loop with a conditional breakpoint, and read a watch there."""

import ast
import random
from dataclasses import dataclass
from typing import TYPE_CHECKING

from debug_evals.markers import resolve_markers
from debug_evals.scenarios.base import FIXTURES, HOW_TO_READ, Instance, Scenario, numbered_source
from debug_evals.scoring.breakpoints import breakpoint_state, options_at
from debug_evals.scoring.evidence import Place, Variable, Watch
from debug_evals.scoring.score import Answer, Check, best_session
from debug_evals.scoring.values import is_error_text, same_file


if TYPE_CHECKING:
    from pathlib import Path

    from debug_evals.scoring.breakpoints import BreakpointState
    from debug_evals.scoring.trace import Stop, Timeline

NAME = "conditional-and-watch"
FIXTURE = "conditional_and_watch"
PROGRAM = "app.py"
WATCH = "reading - peak"

# As in the fixture.  A test runs the fixture and compares.
MODULUS = 9973
MULTIPLIER = 31

READINGS = 12
# The iteration to stop in.  Not among the first ones, so that stepping
# there, or stopping in every iteration, costs more than the condition.
TARGETS = range(5, 10)

PROMPT = """\
The program below, `{program}`, folds a list of readings into a checksum. Find the state of the loop in `fold` in one iteration, with the debugger.

Stop the program on line {loop} in the iteration where `index == {target}`, before that line runs, and report three values from that stop:

- `checksum`: the value of the local variable `checksum`;
- `peak`: the value of the local variable `peak`;
- `watch_value`: the value of the watch expression `{watch}`.

How to do it:

1. Start a debug session with `create_session` and exactly these arguments:
   - `script`: "{program}"
   - `cwd`: "{cwd}"
   - `runner`: []
   - `breakpoint_lines`: [{start}]

   Give no other argument. The default `python_executable` is the right interpreter here.
2. The program stops on line {start} first. From there, use a conditional breakpoint on line {loop}: a breakpoint with a condition, not with a hit count, so that the program stops on that line in that one iteration only. Do not step through the loop, and do not stop in other iterations. After every resume and every step, collect the stop with `wait_for_stopped`: a stop that you do not collect counts as a stop in the loop.
3. Add `{watch}` as a watch expression. Take `watch_value` from what the debugger reports for that watch at the stop.
4. Read `checksum` and `peak` at the same stop. {how_to_read}
5. Call `submit_result` with the three values.

The program reads its input from a file when it starts, and deletes that file. It can therefore be started only once.

`{program}`:

```
{source}
```
"""  # noqa: E501


def draw(seed: int) -> tuple[list[int], int, int]:
    """Return the readings, the start value and the target iteration of a seed.

    The three answers have to name the iteration: the scorer tells by them
    where the program stopped.  About one draw in 150,000 gives another
    iteration the same three, and then the next draw of the seed is taken.
    """
    generator = random.Random(seed)
    while True:
        readings = [generator.randrange(10, 100) for _ in range(READINGS)]
        start = generator.randrange(100, 1000)
        target = generator.choice(TARGETS)
        if not any(answers_at(readings, start, index) == answers_at(readings, start, target) for index in range(READINGS) if index != target):
            return readings, start, target


def inputs(seed: int) -> dict[str, object]:
    readings, start, _ = draw(seed)
    return {"readings": readings, "start": start}


def loop_state(readings: list[int], start: int, target: int) -> dict[str, int]:
    """Return the locals of `fold` while it is paused on the loop line in the iteration `index == target`."""
    checksum, peak = start, 0
    for index, reading in enumerate(readings):
        if index == target:
            return {"index": index, "reading": reading, "checksum": checksum, "peak": peak}
        checksum = (checksum * MULTIPLIER + reading + index) % MODULUS
        peak = max(peak, reading)
    raise ValueError(f"no iteration {target} in {len(readings)} readings")


def answers_at(readings: list[int], start: int, index: int) -> tuple[int, int, int]:
    """Return what the scenario asks for, as it is in the iteration *index*: `checksum`, `peak` and the value of the watch."""
    state = loop_state(readings, start, index)
    return state["checksum"], state["peak"], state["reading"] - state["peak"]


def loop_lines(source: Path, line: int) -> range:
    """Return the lines of the innermost `for` statement that has *line* in its body: from the line of the `for` to the last line of the body."""
    enclosing = [
        (node.lineno, node.end_lineno)
        for node in ast.walk(ast.parse(source.read_text(encoding="utf-8")))
        if isinstance(node, ast.For) and node.end_lineno is not None and node.lineno < line <= node.end_lineno
    ]
    if not enclosing:
        raise ValueError(f"line {line} of {source} is in the body of no loop")
    first, last = max(enclosing)
    return range(first, last + 1)


def instance(seed: int, directory: Path) -> Instance:
    readings, start, target = draw(seed)
    lines = resolve_markers(FIXTURES / FIXTURE / PROGRAM, ["START", "LOOP"])
    program = str(directory / PROGRAM)
    state = loop_state(readings, start, target)
    stop = f"at the stop on line {lines['LOOP']} in the iteration where index == {target}"
    place = Place(program, line=lines["LOOP"])
    return Instance(
        prompt=PROMPT.format(
            program=PROGRAM,
            cwd=directory,
            start=lines["START"],
            loop=lines["LOOP"],
            target=target,
            watch=WATCH,
            how_to_read=HOW_TO_READ,
            source=numbered_source(FIXTURES / FIXTURE / PROGRAM),
        ),
        answers=(
            Answer("checksum", "integer", f"Value of `checksum` {stop}.", state["checksum"], Variable("checksum", place)),
            Answer("peak", "integer", f"Value of `peak` {stop}.", state["peak"], Variable("peak", place)),
            Answer(
                "watch_value",
                "integer",
                f"Value of the watch expression `{WATCH}` {stop}.",
                state["reading"] - state["peak"],
                Watch(WATCH, place),
            ),
        ),
        mechanic=_Mechanic(program, lines["START"], lines["LOOP"], loop_lines(FIXTURES / FIXTURE / PROGRAM, lines["LOOP"])),
    )


def _chooses(options: dict[str, str] | None) -> bool:
    """Say whether a breakpoint with these options chooses among the times that the program comes to its line."""
    return options is not None and any(options.get(option, "").strip() for option in ("condition", "hit_condition"))


def _created_at(timeline: Timeline, session_id: str) -> int | None:
    return next((index for index, call in enumerate(timeline.calls) if call.tool == "create_session" and call.session_id == session_id), None)


def _breakpoints_before(timeline: Timeline, stop: Stop) -> BreakpointState:
    """Return the breakpoints as they stood when the program was set going towards *stop*."""
    position = stop.resumed_at
    if position is None:
        created = _created_at(timeline, stop.session_id)
        position = 0 if created is None else created + 1
    return breakpoint_state(timeline.calls, stop.session_id, position)


@dataclass(frozen=True)
class _Mechanic:
    """The mechanic checks: one stop on the loop line and none in the loop before it, a condition set before the resume, the watch read there."""

    program: str
    start: int
    loop: int
    in_the_loop: range

    def __call__(self, timeline: Timeline) -> list[Check]:
        return best_session(timeline, lambda session_id: self.checks_of(timeline, session_id))

    def checks_of(self, timeline: Timeline, session_id: str | None) -> list[Check]:
        stops = timeline.stops_at(self.program, self.loop, session_id) if session_id is not None else []
        reasons = ", ".join(str(stop.reason) for stop in stops) or "none"
        first = stops[0] if stops else None
        earlier: list[str] = []
        later = 0
        if first is not None:
            before, later = self.uncollected(timeline, first)
            earlier = self.stops_in_the_loop_before(timeline, first) + ([f"stops that were not collected: {before}"] if before else [])
        condition, detail = self.condition_before(timeline, first)
        watch = Watch(WATCH, Place(self.program, line=self.loop))
        reported = list(watch.reported_at(first)) if first is not None else []
        return [
            Check(
                "exactly one stop on the loop line, at a breakpoint, and no stop in the loop before it",
                len(stops) == 1 and stops[0].reason == "breakpoint" and not earlier and not later,
                f"stops on line {self.loop}: {len(stops)} (reasons: {reasons})"
                + (f"; in the loop before the first of them: {', '.join(earlier)}" if earlier else "")
                + (f"; after the first of them, stops that were not collected: {later}" if later else ""),
            ),
            Check("the condition was on the loop line before the resume that led to the stop", bool(condition), detail),
            Check(
                "the debugger reported the watch at that stop",
                any(not is_error_text(text) for text in reported),
                f"reported for `{WATCH}`: {reported}" if reported else f"nothing reported for the watch `{WATCH}` at the stop",
            ),
        ]

    def stops_in_the_loop_before(self, timeline: Timeline, target: Stop) -> list[str]:
        """Name the collected stops in the loop before the stop *target*."""
        earlier = [
            stop
            for stop in timeline.stops
            if stop.session_id == target.session_id
            and stop.reported_at < target.reported_at
            and same_file(self.program, stop.file)
            and stop.line in self.in_the_loop
        ]
        # The program is on the line of the `for` once before the first
        # iteration, and a first stop in the loop that is on that line is
        # taken to be that one.  Not so when a condition or a hit count on
        # that line chose the time: then it can be between any two
        # iterations.
        head = self.in_the_loop[0]
        if earlier and earlier[0].line == head and not _chooses(options_at(_breakpoints_before(timeline, earlier[0]), self.program, head)):
            del earlier[0]
        return [f"a stop on line {stop.line}" for stop in earlier]

    def uncollected(self, timeline: Timeline, target: Stop) -> tuple[int, int]:
        """Count the pauses that the agent did not collect: those before the stop *target*, and those after it.

        Nothing says where such a pause was, so it counts as a stop on the
        loop line, and the prompt says so.  One is known: a session that
        was created with the breakpoint on the start line pauses there
        first, before the program comes to the loop.
        """
        session_id = target.session_id
        created = _created_at(timeline, session_id)
        first_is_on_the_start_line = (
            created is not None and options_at(breakpoint_state(timeline.calls, session_id, created + 1), self.program, self.start) is not None
        )
        left = [unseen for unseen in timeline.unseen if unseen.session_id == session_id and not (unseen.first and first_is_on_the_start_line)]
        before = sum(1 for unseen in left if unseen.left_at < target.reported_at)
        return before, len(left) - before

    def condition_before(self, timeline: Timeline, stop: Stop | None) -> tuple[str, str]:
        """Return the condition that the loop line had when the program was resumed towards *stop*, and what to say about it."""
        if stop is None:
            return "", "the program did not stop on the line"
        if stop.resumed_at is None:
            return "", "the stop was the first of its session, so nothing was set before it"
        options = options_at(_breakpoints_before(timeline, stop), self.program, self.loop)
        if options is None:
            return "", "the line had no breakpoint when the program was resumed"
        if options.get("hit_condition", "").strip():
            # With both on one breakpoint the debugger stops when either
            # holds, so the trace does not show that the condition made
            # the stop.  The prompt asks for no hit count.
            return "", f"the breakpoint had a hit count, which is no condition: with both, the debugger stops when either holds (its options: {options})"
        condition = options.get("condition", "").strip()
        return condition, f"condition: {condition}" if condition else f"the breakpoint had no condition (its options: {options})"


SCENARIO = Scenario(
    name=NAME,
    style="contract",
    capability="conditional breakpoint, watch expressions",
    fixture=FIXTURE,
    inputs=inputs,
    instance=instance,
)
