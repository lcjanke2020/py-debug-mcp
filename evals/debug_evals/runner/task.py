"""The Inspect task: a server, a directory and an agent for each sample, and the scorer."""

import hashlib
import json
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, TYPE_CHECKING

import anyio
from anyio import to_thread
from inspect_ai import Task
from inspect_ai.agent import AgentPrompt, AgentSubmit, as_solver, react
from inspect_ai.dataset import Sample
from inspect_ai.log import transcript
from inspect_ai.scorer import Score, Scorer, Target, grouped, mean, scorer
from inspect_ai.solver import Generate, Solver, TaskState, solver
from inspect_ai.tool import ToolDef, ToolParam, ToolParams, mcp_connection, mcp_server_sse, mcp_tools

from debug_evals import scenarios
from debug_evals.runner.inspect_trace import calls_from_events
from debug_evals.runner.server import ServerEndedError, ServerProcess
from debug_evals.runner.workdir import prepare
from debug_evals.scoring.score import NOT_OBSERVED, OBSERVED, RunScore, credited_timeline, score_run
from debug_evals.scoring.trace import SUBMIT_TOOL


if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from debug_evals.runner.processes import Leftover
    from debug_evals.scenarios.base import Instance, Scenario
    from debug_evals.scoring.score import Answer

SCORER_NAME = "debugger_scorer"
STORE_KEY = "debug_evals"

SYSTEM_PROMPT = """\
You debug Python programs with the debugger tools that you have. You have no other access to the machine: you cannot read files or run commands.

Call one tool at a time, and read its answer before the next call, because the answer usually decides what to do next.

When you have what the task asks for, call `submit_result` with the values. That ends the task."""

SUBMIT_DESCRIPTION = "Submit the values that the task asks for. Call it once, when you have all of them. It ends the task."


@dataclass
class Run:
    """What the samples of one run share."""

    # The interpreter of the environment that has `py-debug-mcp`.  It runs
    # the server.  The program under debug runs with it too: it is the
    # `python` of the server's PATH, which is what `create_session` uses
    # when it is given no interpreter.
    server_python: str
    base_seed: int
    run_id: str = field(default_factory=lambda: f"run-{uuid.uuid4().hex[:12]}")
    # Processes that a sample left behind.  The samples add to it; the
    # caller reads it after the run.
    leftovers: list[Leftover] = field(default_factory=list)


def sample_seed(base_seed: int, scenario: str, epoch: int) -> int:
    """Return the seed of one run of a scenario.  The same base seed gives the same inputs again."""
    digest = hashlib.sha256(f"{base_seed}:{scenario}:{epoch}".encode()).digest()
    return int.from_bytes(digest[:6])


def submit_tool(answers: Sequence[Answer]) -> ToolDef:
    """Return the `submit_result` tool for the answers of a scenario.

    It answers in the form of the server's tools, so that the trace has
    one form of answer.
    """

    async def submit_result(**values: Any) -> str:
        return json.dumps({"ok": True, "data": values})

    return ToolDef(
        tool=submit_result,
        name=SUBMIT_TOOL,
        description=SUBMIT_DESCRIPTION,
        parameters=ToolParams(
            properties={answer.name: _parameter(answer) for answer in answers},
            required=[answer.name for answer in answers],
        ),
    )


def _parameter(answer: Answer) -> ToolParam:
    """Return the parameter of `submit_result` for an answer.  A list is an array of its element type."""
    if answer.kind in ("integers", "strings"):
        return ToolParam(type="array", items=ToolParam(type="integer" if answer.kind == "integers" else "string"), description=answer.description)
    return ToolParam(type=answer.kind, description=answer.description)


@solver
def debug_session(run: Run) -> Solver:
    """Give the agent a server of its own and the prompt of its scenario, and clean up whatever happens."""

    async def solve(state: TaskState, generate: Generate) -> TaskState:
        scenario = scenarios.get(str(state.sample_id))
        seed = sample_seed(run.base_seed, scenario.name, state.epoch)
        directory = await to_thread.run_sync(prepare, scenario, seed)
        marker = f"{run.run_id}/{scenario.name}/{state.epoch}/{uuid.uuid4().hex[:8]}"
        server = ServerProcess(run.server_python, directory.program, directory.server_log, marker)
        record: dict[str, Any] = {"scenario": scenario.name, "seed": seed, "directory": str(directory.program)}
        started = False
        try:
            await to_thread.run_sync(server.start)
            started = True
            instance = scenario.instance(seed, directory.program)
            state.store.set(STORE_KEY, record)
            state.user_prompt.text = instance.prompt

            # The port is known only now, so the connection is made here and
            # not when the task is defined.
            tools = [mcp_tools(mcp_server_sse(name="py-debug-mcp", url=server.url))]
            agent = react(
                prompt=AgentPrompt(instructions=SYSTEM_PROMPT, handoff_prompt=None, assistant_prompt=None, submit_prompt=None),
                tools=tools,
                submit=AgentSubmit(tool=submit_tool(instance.answers), keep_in_messages=True),
            )
            async with mcp_connection(tools):
                return await as_solver(agent)(state, generate)
        except Exception as error:
            # Without its server the connection fails, or a call does, and the
            # sample ends here with that error and without a score.  The cause
            # is the server, and the report looks for it by this error, also
            # in a try that is run again.  A server that never answered has
            # its own error already, from `start`.
            with anyio.CancelScope(shield=True):
                ended = await to_thread.run_sync(server.ended_by_itself) if started else None
            if ended is None:
                raise
            raise ServerEndedError(ended) from error
        finally:
            # A sample that ran into its time limit is cancelled here.  The
            # cleanup must still run to its end.
            with anyio.CancelScope(shield=True):
                # Asked before the server is stopped, and kept for the scorer:
                # the agent's side of such a run ends like any other, with a
                # submission or at a limit.
                if state.store.get(STORE_KEY) is not None:
                    state.store.set(STORE_KEY, {**record, "server_ended": await to_thread.run_sync(server.ended_by_itself)})
                run.leftovers.extend(await to_thread.run_sync(server.stop))
                await to_thread.run_sync(directory.remove)

    return solve


def _by_scenario() -> list:
    """The mean of each scenario on its own, and none over all of them.

    A mean over the samples of a log would mix the scenarios and the two
    prompt styles, and a reader of the log could take it for a result.
    """
    return [grouped(mean(), "scenario", all=False)]


@scorer(metrics={"correctness": _by_scenario(), "mechanic": _by_scenario(), "passed": _by_scenario()}, name=SCORER_NAME)
def debugger_scorer() -> Scorer:
    """Score a sample from its tool calls and its submission.  No model takes part."""

    async def score(state: TaskState, target: Target) -> Score:
        record = state.store.get(STORE_KEY)
        if record is None:
            raise RuntimeError("the sample has no record of its scenario: the agent was never started")
        if record.get("server_ended"):
            # An error and not a score: a failed run would be laid at the model's door.
            raise ServerEndedError(record["server_ended"])
        instance = scenarios.get(record["scenario"]).instance(record["seed"], Path(record["directory"]))
        calls = calls_from_events(transcript().events)
        timeline, submission = credited_timeline(calls)
        result = score_run(instance.answers, instance.mechanic(timeline), timeline, submission)
        return Score(
            value={"correctness": result.correctness, "mechanic": result.mechanic, "passed": 1.0 if result.passed else 0.0},
            answer=json.dumps(submission) if submission is not None else None,
            explanation=explain(instance, result, submission),
            metadata={
                "seed": record["seed"],
                "expected": {answer.name: answer.expected for answer in instance.answers},
                "answers": result.answers,
                "checks": [{"name": check.name, "passed": check.passed, "detail": check.detail} for check in result.checks],
                "submitted": result.submitted,
                "tool_calls": len(calls),
            },
        )

    return score


def explain(instance: Instance, result: RunScore, submission: Mapping[str, Any] | None) -> str:
    """Return the scores of a run as text for the log viewer."""
    credit = {OBSERVED: "right, observed", NOT_OBSERVED: "right, NOT observed"}
    lines = [f"correctness {result.correctness:.2f}, mechanic {result.mechanic:.0f}: {'passed' if result.passed else 'failed'}"]
    if submission is None:
        lines.append("no submission")
    for answer in instance.answers:
        submitted = submission.get(answer.name) if submission is not None else None
        lines.append(f"  {answer.name}: {credit.get(result.answers[answer.name], 'wrong')} (submitted {submitted!r}, expected {answer.expected!r})")
    lines.extend(f"  [{'x' if check.passed else ' '}] {check.name}: {check.detail}" for check in result.checks)
    return "\n".join(lines)


def debugger_task(run: Run, chosen: Sequence[Scenario]) -> Task:
    """Return the task with one sample for each scenario.  The solver writes the prompt, which depends on the run."""
    return Task(
        name="py-debug-mcp",
        dataset=[
            Sample(
                id=scenario.name,
                input=f"(the prompt of {scenario.name} is written when its run starts)",
                metadata={"scenario": scenario.name, "style": scenario.style},
            )
            for scenario in chosen
        ],
        solver=debug_session(run),
        scorer=debugger_scorer(),
    )
