"""What a scenario is, and what the scenarios share."""

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, TYPE_CHECKING


if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from debug_evals.scoring.score import Answer, Check
    from debug_evals.scoring.trace import Timeline

FIXTURES = Path(__file__).resolve().parent.parent / "fixtures"

# The file that the runner writes into the copy of a fixture, and that the
# fixture reads and deletes when it starts.
INPUTS_FILE = "inputs.json"


# What a contract prompt says about reading a variable.  The scorer has
# this rule, and a model that was never told it would fail by it: with a
# dictionary of the values, for instance, to save a turn.
HOW_TO_READ = (
    "A value counts when the debugger reported the variable itself: in the variables of the frame, or as the result of evaluating its name alone. "
    "A tuple of such names, like `(first, second)`, is fine. "
    "The result of any other expression, such as a dictionary, a formatted string or a calculation, does not count."
)


# What a contract prompt says about the pause.  The scorer knows where the
# program is paused only from the answer of `wait_for_stopped`.  The server
# answers a read at a pause that was never collected all the same, so a
# model that was never told this rule would fail by it.
AT_A_REPORTED_STOP = (
    "What you read counts only at a stop that `wait_for_stopped` reported to you. "
    "Call `wait_for_stopped` after `create_session` and after every call that resumes or steps the program, and read only after it has answered."
)


@dataclass(frozen=True)
class Instance:
    """A scenario with the inputs of one run."""

    prompt: str
    answers: tuple[Answer, ...]
    # What the trace has to show.  The result is never empty.
    mechanic: Callable[[Timeline], list[Check]]


@dataclass(frozen=True)
class Scenario:
    name: str
    # "contract": the prompt names the capability to use, so a failure points
    # at a tool description or at the shape of an answer.  "low hint": the
    # prompt states a goal only.  A report never mixes the two.
    style: Literal["contract", "low hint"]
    capability: str
    # Directory under `fixtures/`.  The runner copies it for each run.
    fixture: str
    # Seed -> the content of the inputs file.
    inputs: Callable[[int], dict[str, Any]]
    # Seed and the directory of the fixture copy -> the instance for that
    # run.  The expected values are computed here and stay in the runner.
    # A prompt names no path of the machine but that directory: the model's
    # provider reads every prompt.
    instance: Callable[[int, Path], Instance]
    # Modules that the program of the scenario imports and that Python does
    # not bring.  The interpreter of the server must have them.
    needs: tuple[str, ...] = ()


# What every prompt says about starting the program again.
ONE_START = "The program reads its input from a file when it starts, and deletes that file. It can therefore be started only once."


def listing(fixture: str, files: Sequence[str]) -> str:
    """Return the files of a fixture for a prompt: each under its name, with line numbers."""
    return "\n\n".join(f"`{name}`:\n\n```\n{numbered_source(FIXTURES / fixture / name)}\n```" for name in files)


def numbered_source(path: Path) -> str:
    """Return the text of a source file with a line number before each line."""
    lines = path.read_text(encoding="utf-8").splitlines()
    width = len(str(len(lines)))
    return "\n".join(f"{number:>{width}} | {line}".rstrip() for number, line in enumerate(lines, start=1))
