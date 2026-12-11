"""Run the evals: `python -m debug_evals --model <provider>/<model>`."""

import argparse
import os
import random
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from inspect_ai import Epochs, eval as inspect_eval

# What Inspect raises when a run cannot start: no key for the provider, or
# no SDK for it.  Inspect does not export the class; its version is pinned.
from inspect_ai._util.error import PrerequisiteError
from rich.console import Console

from debug_evals import scenarios
from debug_evals.runner.processes import kill_leftovers, wait_until_gone
from debug_evals.runner.report import INCOMPLETE, format_report, results_from_log
from debug_evals.runner.server import server_environment
from debug_evals.runner.task import Run, debugger_task


if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from inspect_ai.log import EvalLog
    from inspect_ai.model import Model

    from debug_evals.runner.processes import Leftover
    from debug_evals.runner.report import ScenarioResult
    from debug_evals.scenarios.base import Scenario

EVALS = Path(__file__).resolve().parent.parent
REPOSITORY = EVALS.parent

SERVER_PYTHON_VARIABLE = "PY_DEBUG_MCP_PYTHON"

# The debugger needs about 40 ms for a request, and a model some seconds
# for a turn.  A run that needs more than this is lost.
TIME_LIMIT = 300
MESSAGE_LIMIT = 80
TOKEN_LIMIT = 400_000

EXIT_OK = 0
EXIT_INCOMPLETE = 1
# Also what argparse uses for wrong arguments: the run did not start.
EXIT_NOT_STARTED = 2
EXIT_LEFTOVER = 3
EXIT_SERVER_ENDED = 4


@dataclass(frozen=True)
class Outcome:
    log: EvalLog
    results: list[ScenarioResult]
    leftovers: list[Leftover]
    seed: int

    @property
    def exit_code(self) -> int:
        """Say whether the run can be relied on.  A scenario that failed is a result, and is not an error.

        A server that ended during a run is not hidden by a second try that
        was scored: the evals are about the server.
        """
        if self.leftovers:
            return EXIT_LEFTOVER
        if any(result.server_ended for result in self.results):
            return EXIT_SERVER_ENDED
        if self.log.status != "success" or any(result.errors or result.verdict == INCOMPLETE for result in self.results):
            return EXIT_INCOMPLETE
        return EXIT_OK


def default_server_python() -> str:
    return os.environ.get(SERVER_PYTHON_VARIABLE) or str(REPOSITORY / ".venv" / "bin" / "python")


def absolute_python(python: str) -> str:
    """Return the interpreter as a path that names the same file from every directory.

    The server is started in the directory of its sample, where a path
    that is relative to the directory of the command names another file,
    or none.  A name without a directory is looked up as a shell does it,
    and what is found is relative when the entry of the path is.  A link
    is kept: the interpreter of a virtual environment is one, and Python
    finds the environment through it.
    """
    found = python if os.path.dirname(python) else shutil.which(python)
    return os.path.abspath(found) if found else python


def run_eval(
    model: str | Model,
    *,
    server_python: str,
    scenario_names: Sequence[str] | None = None,
    epochs: int = 3,
    seed: int | None = None,
    log_dir: str | None = None,
    time_limit: int = TIME_LIMIT,
    message_limit: int = MESSAGE_LIMIT,
    token_limit: int = TOKEN_LIMIT,
    retries: int = 0,
    reasoning_effort: str | None = None,
    display: str | None = None,
) -> Outcome:
    """Run the chosen scenarios and return the log, the result of each scenario and the processes left behind."""
    chosen = chosen_scenarios(scenario_names)
    run = Run(server_python=absolute_python(server_python), base_seed=random.SystemRandom().randrange(2**32) if seed is None else seed)
    options = {} if reasoning_effort is None else {"reasoning_effort": reasoning_effort}
    try:
        logs = inspect_eval(
            debugger_task(run, chosen),
            model=model,
            epochs=Epochs(epochs),
            # An error in one sample does not end the run.  The sample has
            # no score then, and the report counts it apart.
            fail_on_error=False,
            retry_on_error=retries,
            time_limit=time_limit,
            message_limit=message_limit,
            token_limit=token_limit,
            log_dir=log_dir or str(EVALS / "logs"),
            display=display,  # type: ignore[arg-type]
            metadata={"base_seed": run.base_seed, "run_id": run.run_id},
            **options,  # type: ignore[arg-type]
        )
    finally:
        # Each sample has checked for itself.  This looks once more, for
        # every process of the run, and outside the eval framework.
        run.leftovers.extend(kill_leftovers(wait_until_gone(f"{run.run_id}/", 0, prefix=True)))
    return Outcome(log=logs[0], results=results_from_log(logs[0]), leftovers=list(run.leftovers), seed=run.base_seed)


def chosen_scenarios(names: Sequence[str] | None) -> list[Scenario]:
    """Return the scenarios with these names, or all of them.  A scenario that is named twice is there once: it is one sample of the task."""
    return [scenarios.get(name) for name in dict.fromkeys(names)] if names else list(scenarios.SCENARIOS.values())


WHICH_PYTHON = "import sys; print(sys.prefix, sys.version)"


def check_server_python(python: str, needs: Sequence[str] = ()) -> str | None:
    """Return why the interpreter cannot run the server and the programs of the scenarios, or None if it can.

    *needs* are the modules that the chosen scenarios need besides the server.

    It is asked in the environment that the server gets.  With the
    environment of the shell, a `PYTHONPATH` there could supply a module
    that the server will not find.

    A debug session that names no interpreter starts its program with the
    command `python`, which is looked up on the path of the server.  That
    has to be an interpreter of the same environment.  A directory that
    has `python3` and no `python` leaves the name to the next entry of
    the path: every session then fails to start, or runs the program with
    another Python, and the run reads as a failure of the model.
    """
    modules = ", ".join(["debugpy", "py_debug_mcp", *needs])
    environment = server_environment(python, "check")
    this, problem = _ask(python, f"import {modules}; {WHICH_PYTHON}", environment)
    if problem is not None:
        return problem
    launcher = shutil.which("python", path=environment["PATH"])
    other, problem = ("", "no such command") if launcher is None else _ask(launcher, WHICH_PYTHON, environment)
    if other == this:
        return None
    found = "nothing" if launcher is None else launcher if problem is None else f"{launcher}, which fails ({problem})"
    return (
        f"a debug session starts its program with the command `python`, and on the path of the server that is {found}, not this interpreter. "
        "Give an interpreter that has a `python` beside it, such as the one of a virtual environment"
    )


def _ask(python: str, code: str, environment: dict[str, str]) -> tuple[str, str | None]:
    """Run a line of Python with an interpreter.  Return what it printed, and why it failed if it did."""
    try:
        result = subprocess.run([python, "-c", code], env=environment, capture_output=True, text=True, timeout=60, check=False)
    except (OSError, subprocess.TimeoutExpired) as error:
        return "", str(error)
    if result.returncode == 0:
        return result.stdout.strip(), None
    # The last line of a traceback names the error.  A program that is no Python may say nothing.
    said = result.stderr.strip().splitlines()
    return "", said[-1] if said else f"it ended with status {result.returncode} and said nothing"


def whole_number(minimum: int) -> Callable[[str], int]:
    """Return what reads an argument that is a whole number, and refuses one below *minimum*.

    Inspect takes no runs as an error of its own, and a limit of zero as
    a sample that never starts.  Both are a wrong argument, and are
    refused as one before anything runs.
    """

    def read(text: str) -> int:
        try:
            number = int(text)
        except ValueError:
            raise argparse.ArgumentTypeError(f"{text!r} is not a whole number") from None
        if number < minimum:
            raise argparse.ArgumentTypeError(f"{number} is less than {minimum}")
        return number

    return read


def parse_arguments(arguments: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="debug-evals", description="Run the agent evals of py-debug-mcp.")
    parser.add_argument("--model", required=True, help="model in the notation of Inspect, for example openai/<model>")
    parser.add_argument("--scenario", action="append", choices=sorted(scenarios.SCENARIOS), help="scenario to run; may be given more than once (default: all)")
    parser.add_argument("--epochs", type=whole_number(1), default=3, help="runs of each scenario (default: 3, which is what a verdict needs)")
    parser.add_argument("--seed", type=int, help="base seed of the inputs (default: a new one, which the report prints)")
    parser.add_argument(
        "--server-python",
        default=default_server_python(),
        help=f"interpreter of the environment that has py-debug-mcp (default: ${SERVER_PYTHON_VARIABLE}, or .venv/bin/python of the repository)",
    )
    parser.add_argument("--log-dir", help="directory for the logs of Inspect (default: evals/logs)")
    parser.add_argument("--time-limit", type=whole_number(1), default=TIME_LIMIT, help=f"seconds for one run (default: {TIME_LIMIT})")
    parser.add_argument("--message-limit", type=whole_number(1), default=MESSAGE_LIMIT, help=f"messages in one run (default: {MESSAGE_LIMIT})")
    parser.add_argument("--token-limit", type=whole_number(1), default=TOKEN_LIMIT, help=f"tokens for one run (default: {TOKEN_LIMIT})")
    parser.add_argument(
        "--retries", type=whole_number(0), default=2, help="times to run a sample again after an error, such as a provider failure (default: 2)"
    )
    parser.add_argument("--reasoning-effort", help="reasoning setting for models that have one")
    return parser.parse_args(arguments)


def main(arguments: Sequence[str] | None = None) -> None:
    options = parse_arguments(arguments)
    server_python = absolute_python(options.server_python)
    needs = sorted({module for scenario in chosen_scenarios(options.scenario) for module in scenario.needs})
    problem = check_server_python(server_python, needs)
    if problem is not None:
        print(
            f"{server_python} cannot run the server and the programs of the scenarios: {problem}\nRun `uv sync` in the repository, or give --server-python.",
            file=sys.stderr,
        )
        sys.exit(EXIT_NOT_STARTED)
    try:
        outcome = run_eval(
            options.model,
            server_python=server_python,
            scenario_names=options.scenario,
            epochs=options.epochs,
            seed=options.seed,
            log_dir=options.log_dir,
            time_limit=options.time_limit,
            message_limit=options.message_limit,
            token_limit=options.token_limit,
            retries=options.retries,
            reasoning_effort=options.reasoning_effort,
        )
    except PrerequisiteError as error:
        Console(stderr=True).print(error.message)
        sys.exit(EXIT_NOT_STARTED)
    print()
    print(f"model: {options.model}   reasoning effort: {options.reasoning_effort or 'default'}   base seed: {outcome.seed}")
    print(f"log: {outcome.log.location}")
    print()
    print(format_report(outcome.results, outcome.leftovers))
    sys.exit(outcome.exit_code)
