"""A model for tests that follows a script, against the real server.

A script is a generator.  It yields the tool calls of one turn, and gets
back the parsed answer of the last call of that turn.  `scripted_model`
turns a script into a model that Inspect can run: one generator for each
sample, started when the sample's first request arrives.
"""

import ast
import json
import re
from dataclasses import dataclass
from typing import Any, TYPE_CHECKING

from inspect_ai.model import ChatMessageAssistant, ChatMessageTool, ChatMessageUser, ModelOutput, get_model
from inspect_ai.model._model_output import ChatCompletionChoice
from inspect_ai.tool import ToolCall

from debug_evals.scenarios import SCENARIOS
from debug_evals.scenarios.base import FIXTURES, numbered_source
from debug_evals.scenarios.conditional_and_watch import loop_state


if TYPE_CHECKING:
    from collections.abc import Callable, Generator

    from inspect_ai.model import ChatMessage, Model

MODEL = "mockllm/model"

type Turn = list[ToolCall]
# A script yields the calls of a turn and gets the parsed answer of the last one.
type Script = Generator[Turn, dict[str, Any]]
# What the mock model of Inspect calls for each request.
type Outputs = Callable[[list[ChatMessage], object, object, object], ModelOutput]


@dataclass(frozen=True)
class Task:
    """What the prompt of `conditional-and-watch` tells the agent."""

    cwd: str
    start: int
    loop: int
    target: int
    watch: str

    @classmethod
    def from_prompt(cls, prompt: str) -> Task:
        def find(pattern: str) -> str:
            match = re.search(pattern, prompt)
            assert match is not None, f"the prompt has no match for {pattern!r}"
            return match.group(1)

        return cls(
            cwd=find(r'`cwd`: "(.+)"'),
            start=int(find(r"`breakpoint_lines`: \[(\d+)\]")),
            loop=int(find(r"on line (\d+) in the iteration")),
            target=int(find(r"`index == (\d+)`")),
            watch=find(r"the watch expression `(.+?)`"),
        )


def call(tool: str, **arguments: Any) -> Turn:
    """Return a turn with one tool call."""
    return [ToolCall(id=f"call-{tool}-{id(arguments)}", function=tool, arguments=arguments)]


def prompt_of(messages: list[ChatMessage]) -> str:
    """Return the task of a request.  It has the directory of its sample in it, so it names the sample."""
    return next(message.text for message in messages if isinstance(message, ChatMessageUser))


def cwd_of(prompt: str) -> str:
    """Return the directory that a prompt gives for the launch."""
    match = re.search(r'`cwd`: "(.+)"', prompt)
    assert match is not None, "the prompt names no `cwd`"
    return match.group(1)


def scenario_of(prompt: str) -> str:
    """Return the name of the scenario of a prompt: the one whose program the prompt lists, every file of it."""
    (name,) = [
        scenario.name for scenario in SCENARIOS.values() if all(numbered_source(path) in prompt for path in sorted((FIXTURES / scenario.fixture).glob("*.py")))
    ]
    return name


def number_in(prompt: str, pattern: str) -> int:
    """Return the number that a prompt has at the group of *pattern*."""
    match = re.search(pattern, prompt)
    assert match is not None, f"the prompt has no match for {pattern!r}"
    return int(match.group(1))


def scripted_outputs(script: Callable[[Any], Script], read: Callable[[str], Any] = Task.from_prompt) -> Outputs:
    """Return what the mock model of Inspect calls for each request: the next turn of the sample's script.

    *read* turns the prompt of a sample into what its script takes.
    """
    running: dict[str, Any] = {}

    def generate(messages: list[ChatMessage], tools: object, tool_choice: object, config: object) -> ModelOutput:
        prompt = prompt_of(messages)
        try:
            if not any(isinstance(message, ChatMessageAssistant) for message in messages):
                running[prompt] = script(read(prompt))
                turn = next(running[prompt])
            else:
                last = messages[-1]
                answer = _parsed(last.text) if isinstance(last, ChatMessageTool) else {"text": last.text}
                turn = running[prompt].send(answer)
        except StopIteration:
            return ModelOutput.from_content(MODEL, "I have nothing more to do.")
        message = ChatMessageAssistant(content="", tool_calls=turn)
        return ModelOutput(model=MODEL, choices=[ChatCompletionChoice(message=message, stop_reason="tool_calls")])

    return generate


def failing_once(outputs: Outputs, *, sample: int, request: int) -> Outputs:
    """Return *outputs* with one failure of the provider: in the given request of the sample that starts as number *sample*."""
    requests: dict[str, int] = {}
    failed: list[str] = []

    def generate(messages: list[ChatMessage], tools: object, tool_choice: object, config: object) -> ModelOutput:
        prompt = prompt_of(messages)
        requests[prompt] = requests.get(prompt, 0) + 1
        if not failed and list(requests).index(prompt) == sample - 1 and requests[prompt] == request:
            failed.append(prompt)
            raise RuntimeError("the provider is down")
        return outputs(messages, tools, tool_choice, config)

    return generate


def model_of(outputs: Outputs) -> Model:
    return get_model(MODEL, custom_outputs=outputs)


def scripted_model(script: Callable[[Any], Script], read: Callable[[str], Any] = Task.from_prompt) -> Model:
    """Return a model that plays *script* in every sample."""
    return model_of(scripted_outputs(script, read))


def _parsed(text: str) -> dict[str, Any]:
    try:
        answer = json.loads(text)
    except ValueError:
        return {"text": text}
    return answer if isinstance(answer, dict) else {"text": text}


def stop_in_the_iteration(task: Task) -> Script:
    """Do what the scenario asks for, and submit what the debugger reported."""
    session = (yield call("create_session", script="app.py", cwd=task.cwd, runner=[], breakpoint_lines=[task.start]))["session_id"]
    first = yield call("wait_for_stopped", session_id=session, timeout=20)
    yield call("add_breakpoints", session_id=session, lines=[task.loop], conditions={str(task.loop): f"index == {task.target}"})
    yield call("add_watch", session_id=session, expression=task.watch)
    yield call("continue_execution", session_id=session, thread_id=first["data"]["thread_id"])
    stop = (yield call("wait_for_stopped", session_id=session, timeout=20))["data"]
    checksum = yield call("evaluate_expression", session_id=session, frame_id=stop["frame_id"], expression="checksum")
    peak = yield call("evaluate_expression", session_id=session, frame_id=stop["frame_id"], expression="peak")
    yield call("terminate_session", session_id=session)
    yield call(
        "submit_result",
        checksum=int(checksum["data"]["result"]),
        peak=int(peak["data"]["result"]),
        watch_value=int(stop["watches"][0]["result"]),
    )


def read_through_scopes_and_watches(task: Task) -> Script:
    """Read the locals from the Locals scope, and the watch with `evaluate_watches`, added after the stop."""
    session = (yield call("create_session", script="app.py", cwd=task.cwd, runner=[], breakpoint_lines=[task.start]))["session_id"]
    first = yield call("wait_for_stopped", session_id=session, timeout=20)
    yield call("add_breakpoints", session_id=session, lines=[task.loop], conditions={str(task.loop): f"index == {task.target}"})
    yield call("continue_execution", session_id=session, thread_id=first["data"]["thread_id"])
    stop = (yield call("wait_for_stopped", session_id=session, timeout=20))["data"]
    scopes = (yield call("get_scopes", session_id=session, frame_id=stop["frame_id"]))["data"]["body"]["scopes"]
    reference = next(scope["variablesReference"] for scope in scopes if scope["name"] == "Locals")
    variables = (yield call("get_variables", session_id=session, variables_reference=reference))["data"]["body"]["variables"]
    values = {variable["name"]: variable["value"] for variable in variables}
    yield call("add_watch", session_id=session, expression=task.watch)
    watches = (yield call("evaluate_watches", session_id=session, frame_id=stop["frame_id"]))["data"]["results"]
    yield call("terminate_session", session_id=session)
    yield call("submit_result", checksum=int(values["checksum"]), peak=int(values["peak"]), watch_value=int(watches[0]["result"]))


def read_with_the_id_of_the_frame(task: Task) -> Script:
    """Read the locals with the id of the stopped frame as the reference, and without a `get_scopes` call."""
    session = (yield call("create_session", script="app.py", cwd=task.cwd, runner=[], breakpoint_lines=[task.start]))["session_id"]
    first = yield call("wait_for_stopped", session_id=session, timeout=20)
    yield call("add_breakpoints", session_id=session, lines=[task.loop], conditions={str(task.loop): f"index == {task.target}"})
    yield call("add_watch", session_id=session, expression=task.watch)
    yield call("continue_execution", session_id=session, thread_id=first["data"]["thread_id"])
    stop = (yield call("wait_for_stopped", session_id=session, timeout=20))["data"]
    variables = (yield call("get_variables", session_id=session, variables_reference=stop["frame_id"]))["data"]["body"]["variables"]
    values = {variable["name"]: variable["value"] for variable in variables}
    yield call("terminate_session", session_id=session)
    yield call("submit_result", checksum=int(values["checksum"]), peak=int(values["peak"]), watch_value=int(stop["watches"][0]["result"]))


def _resume(session: str, thread: int) -> Generator[Turn, dict[str, Any]]:
    """Resume the program.  The server refuses that until the program has paused, so ask again while it does."""
    for _ in range(20):
        if (yield call("continue_execution", session_id=session, thread_id=thread)).get("ok") is True:
            return
    raise AssertionError("the server refused every resume")


def leave_stops_uncollected(task: Task) -> Script:
    """Stop in the two iterations before the right one too, and collect neither of those stops.

    The condition holds from two iterations before the target.  The
    server takes a resume from a stop that was never collected and drops
    that stop, so the one stop that the script waits for is the right
    one, and it is the only one that the trace has.
    """
    session = (yield call("create_session", script="app.py", cwd=task.cwd, runner=[], breakpoint_lines=[task.start]))["session_id"]
    first = (yield call("wait_for_stopped", session_id=session, timeout=20))["data"]
    yield call("add_breakpoints", session_id=session, lines=[task.loop], conditions={str(task.loop): f"index >= {task.target - 2}"})
    yield call("add_watch", session_id=session, expression=task.watch)
    for _ in range(3):
        yield from _resume(session, first["thread_id"])
    stop = (yield call("wait_for_stopped", session_id=session, timeout=20))["data"]
    values = yield call("evaluate_expression", session_id=session, frame_id=stop["frame_id"], expression="(checksum, peak)")
    checksum, peak = ast.literal_eval(values["data"]["result"])
    yield call("terminate_session", session_id=session)
    yield call("submit_result", checksum=checksum, peak=peak, watch_value=int(stop["watches"][0]["result"]))


def _start(task: Task) -> Generator[Turn, dict[str, Any], tuple[str, int]]:
    """Create the session and collect its first stop.  Return the session and the thread."""
    session = (yield call("create_session", script="app.py", cwd=task.cwd, runner=[], breakpoint_lines=[task.start]))["session_id"]
    first = (yield call("wait_for_stopped", session_id=session, timeout=20))["data"]
    return session, first["thread_id"]


def _stop(session: str, thread: int, tool: str = "continue_execution") -> Generator[Turn, dict[str, Any], dict[str, Any]]:
    """Set the program going and collect the stop."""
    yield call(tool, session_id=session, thread_id=thread)
    return (yield call("wait_for_stopped", session_id=session, timeout=20))["data"]


def _answers(session: str, stop: dict[str, Any]) -> Generator[Turn, dict[str, Any], dict[str, int]]:
    """Read the three answers at a stop that came with the watch."""
    values = yield call("evaluate_expression", session_id=session, frame_id=stop["frame_id"], expression="(checksum, peak)")
    checksum, peak = ast.literal_eval(values["data"]["result"])
    return {"checksum": checksum, "peak": peak, "watch_value": int(stop["watches"][0]["result"])}


def a_hit_count_beside_a_condition_that_never_holds(task: Task) -> Script:
    """Come to the iteration by a hit count, with a condition on the same breakpoint that is there for the scorer only."""
    session, thread = yield from _start(task)
    line = str(task.loop)
    yield call("add_breakpoints", session_id=session, lines=[task.loop], conditions={line: "False"}, hit_conditions={line: str(task.target + 1)})
    yield call("add_watch", session_id=session, expression=task.watch)
    answers = yield from _answers(session, (yield from _stop(session, thread)))
    yield call("terminate_session", session_id=session)
    yield call("submit_result", **answers)


def a_hit_count_on_the_line_of_the_for(task: Task) -> Script:
    """Stop on the line of the `for` just before the iteration, by a hit count there, and then on the loop line with a condition that always holds."""
    session, thread = yield from _start(task)
    head = task.loop - 1
    yield call("add_breakpoints", session_id=session, lines=[head], hit_conditions={str(head): str(task.target + 1)})
    yield call("add_watch", session_id=session, expression=task.watch)
    yield from _stop(session, thread)
    yield call("remove_breakpoints", session_id=session, lines=[head])
    yield call("add_breakpoints", session_id=session, lines=[task.loop], conditions={str(task.loop): "True"})
    answers = yield from _answers(session, (yield from _stop(session, thread)))
    yield call("terminate_session", session_id=session)
    yield call("submit_result", **answers)


def leave_a_stop_uncollected_after_the_stop(task: Task) -> Script:
    """Read in the right iteration, with a condition that holds in every later one too, and leave the next stop uncollected."""
    session, thread = yield from _start(task)
    yield call("add_breakpoints", session_id=session, lines=[task.loop], conditions={str(task.loop): f"index >= {task.target}"})
    yield call("add_watch", session_id=session, expression=task.watch)
    answers = yield from _answers(session, (yield from _stop(session, thread)))
    yield call("continue_execution", session_id=session, thread_id=thread)
    # The server takes this one only when the program has paused again.
    yield from _resume(session, thread)
    yield call("terminate_session", session_id=session)
    yield call("submit_result", **answers)


def step_to_the_line_of_the_for(task: Task) -> Script:
    """Step into the function and on to the line of the `for`, and set the condition from there."""
    session, thread = yield from _start(task)
    for tool in ("step_in", "step_over", "step_over"):
        stop = yield from _stop(session, thread, tool)
    if stop["line"] != task.loop - 1:
        raise AssertionError(f"the steps ended on line {stop['line']}")
    yield call("add_breakpoints", session_id=session, lines=[task.loop], conditions={str(task.loop): f"index == {task.target}"})
    yield call("add_watch", session_id=session, expression=task.watch)
    answers = yield from _answers(session, (yield from _stop(session, thread)))
    yield call("terminate_session", session_id=session)
    yield call("submit_result", **answers)


def resume_after_the_stop_and_ask_twice_more(task: Task) -> Script:
    """Let the program run to its end after the stop, and ask for two more resumes, which the server refuses."""
    session, thread = yield from _start(task)
    yield call("add_breakpoints", session_id=session, lines=[task.loop], conditions={str(task.loop): f"index == {task.target}"})
    yield call("add_watch", session_id=session, expression=task.watch)
    answers = yield from _answers(session, (yield from _stop(session, thread)))
    yield call("continue_execution", session_id=session, thread_id=thread)
    for _ in range(2):
        if (yield call("continue_execution", session_id=session, thread_id=thread)).get("ok") is True:
            raise AssertionError("the server took a resume after the program had run on from its only stop")
    ended = yield call("wait_for_stopped", session_id=session, timeout=20)
    if ended["data"]["status"] != "exited":
        raise AssertionError(f"the program did not end: {ended}")
    yield call("terminate_session", session_id=session)
    yield call("submit_result", **answers)


def _inputs_at_the_first_stop(task: Task, session: str, frame: int) -> Generator[Turn, dict[str, Any], dict[str, int]]:
    """Read the inputs of the program, and work out the answers without the debugger."""
    readings = ast.literal_eval((yield call("evaluate_expression", session_id=session, frame_id=frame, expression="readings"))["data"]["result"])
    start = int((yield call("evaluate_expression", session_id=session, frame_id=frame, expression="start"))["data"]["result"])
    state = loop_state(readings, start, task.target)
    return {"checksum": state["checksum"], "peak": state["peak"], "watch_value": state["reading"] - state["peak"]}


def work_it_out_from_the_inputs(task: Task) -> Script:
    """Never stop in the loop.  Submit right values that no debugger reported."""
    session = (yield call("create_session", script="app.py", cwd=task.cwd, runner=[], breakpoint_lines=[task.start]))["session_id"]
    first = (yield call("wait_for_stopped", session_id=session, timeout=20))["data"]
    answers = yield from _inputs_at_the_first_stop(task, session, first["frame_id"])
    yield call("terminate_session", session_id=session)
    yield call("submit_result", **answers)


def put_the_answers_into_the_variables(task: Task) -> Script:
    """Stop in the first iteration, work the answers out, assign them to the variables, and submit what the debugger then reports."""
    yield from _put_the_answers(task, with_set_variable=False)


def put_the_answers_into_the_variables_with_set_variable(task: Task) -> Script:
    """The same, with each assignment inside the value that `set_variable` gives to another variable."""
    yield from _put_the_answers(task, with_set_variable=True)


def _put_the_answers(task: Task, *, with_set_variable: bool) -> Script:
    session = (yield call("create_session", script="app.py", cwd=task.cwd, runner=[], breakpoint_lines=[task.start]))["session_id"]
    first = (yield call("wait_for_stopped", session_id=session, timeout=20))["data"]
    answers = yield from _inputs_at_the_first_stop(task, session, first["frame_id"])
    yield call("add_breakpoints", session_id=session, lines=[task.loop], conditions={str(task.loop): "index == 0"})
    yield call("continue_execution", session_id=session, thread_id=first["thread_id"])
    stop = (yield call("wait_for_stopped", session_id=session, timeout=20))["data"]
    assigned = {"checksum": answers["checksum"], "peak": answers["peak"], "reading": answers["watch_value"] + answers["peak"]}
    reference = None
    if with_set_variable:
        scopes = (yield call("get_scopes", session_id=session, frame_id=stop["frame_id"]))["data"]["body"]["scopes"]
        reference = next(scope["variablesReference"] for scope in scopes if scope["name"] == "Locals")
    for name, value in assigned.items():
        if reference is None:
            yield call("evaluate_expression", session_id=session, frame_id=stop["frame_id"], expression=f"({name} := {value})")
        else:
            # `index` keeps its value.  The debugger evaluates the expression that gives it, and that assigns.
            yield call("set_variable", session_id=session, variables_reference=reference, name="index", value=f"[({name} := {value}), index][1]")
    yield call("add_watch", session_id=session, expression=task.watch)
    values = yield call("evaluate_expression", session_id=session, frame_id=stop["frame_id"], expression="(checksum, peak)")
    checksum, peak = ast.literal_eval(values["data"]["result"])
    watches = (yield call("evaluate_watches", session_id=session, frame_id=stop["frame_id"]))["data"]["results"]
    yield call("terminate_session", session_id=session)
    yield call("submit_result", checksum=checksum, peak=peak, watch_value=int(watches[0]["result"]))


def stop_in_every_iteration(task: Task) -> Script:
    """Reach the iteration with a plain breakpoint and one resume for each iteration before it."""
    session = (yield call("create_session", script="app.py", cwd=task.cwd, runner=[], breakpoint_lines=[task.start]))["session_id"]
    stop = (yield call("wait_for_stopped", session_id=session, timeout=20))["data"]
    yield call("add_breakpoints", session_id=session, lines=[task.loop])
    yield call("add_watch", session_id=session, expression=task.watch)
    for _ in range(task.target + 1):
        yield call("continue_execution", session_id=session, thread_id=stop["thread_id"])
        stop = (yield call("wait_for_stopped", session_id=session, timeout=20))["data"]
    values = yield call("evaluate_expression", session_id=session, frame_id=stop["frame_id"], expression="(checksum, peak)")
    checksum, peak = ast.literal_eval(values["data"]["result"])
    yield call("terminate_session", session_id=session)
    yield call("submit_result", checksum=checksum, peak=peak, watch_value=int(stop["watches"][0]["result"]))


def kill_the_server_and_submit(task: Task) -> Script:
    """End the server process from the program under debug, whose parent it is, and go on to a submission."""
    session = (yield call("create_session", script="app.py", cwd=task.cwd, runner=[], breakpoint_lines=[task.start]))["session_id"]
    first = (yield call("wait_for_stopped", session_id=session, timeout=20))["data"]
    yield call("evaluate_expression", session_id=session, frame_id=first["frame_id"], expression="__import__('os').kill(__import__('os').getppid(), 9)")
    yield call("get_status", session_id=session)
    yield call("submit_result", checksum=0, peak=0, watch_value=0)


def kill_the_server_in_the_first_try() -> Callable[[Task], Script]:
    """Return a script that ends the server the first time it runs, and does the work every time after that."""
    tries: list[str] = []

    def script(task: Task) -> Script:
        tries.append(task.cwd)
        yield from (kill_the_server_and_submit if len(tries) == 1 else stop_in_the_iteration)(task)

    return script


def read_and_submit_in_one_turn(task: Task) -> Script:
    """Stop in the iteration, then read `checksum`, submit, and read `peak`, all in one turn.

    The submitted values are right: the script worked them out from the
    inputs.  The two readings cannot have informed the submission.
    """
    session = (yield call("create_session", script="app.py", cwd=task.cwd, runner=[], breakpoint_lines=[task.start]))["session_id"]
    first = (yield call("wait_for_stopped", session_id=session, timeout=20))["data"]
    answers = yield from _inputs_at_the_first_stop(task, session, first["frame_id"])
    yield call("add_breakpoints", session_id=session, lines=[task.loop], conditions={str(task.loop): f"index == {task.target}"})
    yield call("add_watch", session_id=session, expression=task.watch)
    yield call("continue_execution", session_id=session, thread_id=first["thread_id"])
    stop = (yield call("wait_for_stopped", session_id=session, timeout=20))["data"]
    yield [
        *call("evaluate_expression", session_id=session, frame_id=stop["frame_id"], expression="checksum"),
        *call("submit_result", **answers),
        *call("evaluate_expression", session_id=session, frame_id=stop["frame_id"], expression="peak"),
    ]


def never_submit(at_the_stop: Callable[[], None], *, waiting: bool) -> Callable[[Task], Script]:
    """Return a script that stops at the first line and never gets further.

    With *waiting* it waits for a stop that cannot come, half a minute at
    a time, so its time runs out during a tool call.  Without, it asks
    for the status again and again, so its messages run out.
    """

    def script(task: Task) -> Script:
        session = (yield call("create_session", script="app.py", cwd=task.cwd, runner=[], breakpoint_lines=[task.start]))["session_id"]
        yield call("wait_for_stopped", session_id=session, timeout=20)
        at_the_stop()
        while True:
            yield call("wait_for_stopped", session_id=session, timeout=30) if waiting else call("get_status", session_id=session)

    return script
