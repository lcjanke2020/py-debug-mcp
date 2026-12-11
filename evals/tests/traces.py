"""Hand-written traces of `conditional-and-watch`: the values of one seed, and the parts that its tests share."""

from pathlib import Path
from typing import Any

from debug_evals.markers import resolve_markers
from debug_evals.scenarios import conditional_and_watch
from debug_evals.scenarios.base import FIXTURES
from tests.builder import OUTER_FRAME, TraceBuilder


SEED = 20261209
DIRECTORY = Path("/work/program")
PROGRAM = str(DIRECTORY / conditional_and_watch.PROGRAM)
OTHER_FILE = str(DIRECTORY / "other.py")
WATCH = conditional_and_watch.WATCH

LINES = resolve_markers(FIXTURES / conditional_and_watch.FIXTURE / conditional_and_watch.PROGRAM, ["START", "LOOP"])
START, LOOP = LINES["START"], LINES["LOOP"]

INSTANCE = conditional_and_watch.instance(SEED, DIRECTORY)
EXPECTED: dict[str, int] = {answer.name: answer.expected for answer in INSTANCE.answers}
READINGS, START_VALUE, TARGET = conditional_and_watch.draw(SEED)
STATE = conditional_and_watch.loop_state(READINGS, START_VALUE, TARGET)
CONDITION = f"index == {TARGET}"


class Trace(TraceBuilder):
    def __init__(self, session: str = "session-1") -> None:
        super().__init__(PROGRAM, session)

    def stopped(self, line: int, *, function: str = "fold", **details: Any) -> None:
        super().stopped(line, function=function, **details)

    def add_watch(self, expression: str = WATCH) -> None:
        super().add_watch(expression)

    # --- the parts of a run that most tests share ---

    def stop_at_the_start(self) -> None:
        self.create([START])
        self.stopped(START, function="main", frame_id=OUTER_FRAME)

    def stop_in_the_iteration(self, *, condition: str = CONDITION, watch: bool = True) -> None:
        """Set the condition, resume, and stop on the loop line with the watch value in the stop."""
        self.add_breakpoints([LOOP], conditions={str(LOOP): condition})
        if watch:
            self.add_watch()
        self.resume()
        self.stopped(LOOP, watches={WATCH: str(EXPECTED["watch_value"])} if watch else None)

    def read_the_locals(self) -> None:
        self.evaluate("checksum", str(EXPECTED["checksum"]))
        self.evaluate("peak", str(EXPECTED["peak"]))

    def submit_the_expected(self) -> None:
        self.submit(EXPECTED)


def good_run() -> Trace:
    """The run that the scenario asks for, up to the submission."""
    trace = Trace()
    trace.stop_at_the_start()
    trace.stop_in_the_iteration()
    trace.read_the_locals()
    return trace
