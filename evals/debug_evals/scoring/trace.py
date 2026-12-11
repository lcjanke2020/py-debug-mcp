"""The record of a run that the scorers read.

A trace is the list of the tool calls of one run, in the order in which
they were made, each with its arguments and its parsed answer.  The
scorers work on this record alone, never on the text of the conversation.

`Timeline` puts the calls in relation to the pauses of the program: which
resume led to a stop, and which calls were made while the program was
paused there.  "Observed at a stop" and "set before the resume" are
statements about that relation.
"""

import json
from dataclasses import dataclass, field
from typing import Any, TYPE_CHECKING

from debug_evals.scoring.values import assigned_names, same_file


if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

SUBMIT_TOOL = "submit_result"

# A successful call to one of these sets a paused program running.
RESUME_TOOLS = frozenset({"continue_execution", "step_over", "step_in", "step_out"})


@dataclass(frozen=True)
class ToolCall:
    """One tool call of a run.

    `answer` is the parsed answer of a call that succeeded, and None for a
    call that failed, for whatever reason.  `turn` names the model turn
    that issued the call; the calls of one turn share it.
    """

    tool: str
    arguments: Mapping[str, Any]
    answer: Mapping[str, Any] | None = None
    error: str | None = None
    turn: str | None = None

    @property
    def ok(self) -> bool:
        return self.answer is not None

    @property
    def data(self) -> Mapping[str, Any]:
        """The `data` of a successful answer; an empty mapping when there is none."""
        data = self.answer.get("data") if self.answer is not None else None
        return data if isinstance(data, dict) else {}

    @property
    def session_id(self) -> str | None:
        """The session that the call is about.  `create_session` has it in its answer."""
        source = self.answer if self.tool == "create_session" else self.arguments
        session_id = source.get("session_id") if source is not None else None
        return session_id if isinstance(session_id, str) else None


def parse_answer(text: str) -> Mapping[str, Any] | None:
    """Return the answer of a tool from its JSON text, or None if it is not a success."""
    try:
        answer = json.loads(text)
    except ValueError:
        return None
    if not isinstance(answer, dict) or answer.get("ok") is not True:
        return None
    return answer


def split_at_submission(calls: Sequence[ToolCall]) -> tuple[list[ToolCall], Mapping[str, Any] | None]:
    """Return the calls that can have informed the submission, and the submitted values.

    The first successful `submit_result` ends the run.  A call that the
    model issued in the same turn was issued before the model had seen
    any answer of that turn, and a later call came after the answer was
    given.  Neither can count as an observation, although the runner may
    have executed them.

    Without a submission all calls are returned, and None.
    """
    for index, call in enumerate(calls):
        if call.tool != SUBMIT_TOOL or not call.ok:
            continue
        if call.turn is None:
            return list(calls[:index]), call.arguments
        return [earlier for earlier in calls[:index] if earlier.turn != call.turn], call.arguments
    return list(calls), None


@dataclass(frozen=True)
class Stop:
    """One pause of the program."""

    session_id: str
    reason: str | None
    file: str | None
    line: int | None
    function: str | None
    frame_id: int | None
    # Watch values that arrived with the stop: `{"expression": ..., "result": ...}`.
    watches: tuple[Mapping[str, Any], ...]
    # Position in the trace of the `wait_for_stopped` call that reported the stop.
    reported_at: int
    # Position of the call that set the program running before this stop.
    # None for the first stop of a session.
    resumed_at: int | None
    # The successful calls made while the program was paused here, with their positions.
    calls: list[tuple[int, ToolCall]] = field(default_factory=list)
    # What the agent itself assigned in this session, in the whole run: the
    # position of the call, and the name (see `written_names`).
    writes: list[tuple[int, str]] = field(default_factory=list)
    # The successful `get_scopes` calls of this session, in the whole run,
    # with their positions.  The debugger keeps the frame id and the scope
    # references of a frame from one stop in it to the next.
    scopes: list[tuple[int, ToolCall]] = field(default_factory=list)

    def is_at(self, file: str, line: int) -> bool:
        return self.line == line and same_file(file, self.file)

    def written_by(self, position: int) -> set[str]:
        """Return what the agent had assigned in this session when the call at *position* was done: locals by name, attributes with a dot before the name."""
        return {name for index, name in self.writes if index <= position}


@dataclass(frozen=True)
class UnseenStop:
    """A pause of the program that no `wait_for_stopped` reported.

    The server refuses a call that sets the program running while the
    program runs.  When such a call succeeded although the agent had
    collected no stop since the call before it, the program was paused
    all the same: at a stop that the trace does not show, so nothing says
    where it was.
    """

    session_id: str
    # Position of the call that set the program running again from there.
    left_at: int
    # Whether it was the first pause of its session, which is at a
    # breakpoint that the session was created with.
    first: bool


@dataclass(frozen=True)
class Timeline:
    calls: list[ToolCall]
    stops: list[Stop]
    unseen: list[UnseenStop] = field(default_factory=list)

    def sessions(self) -> list[str]:
        """The sessions that stopped at least once, in the order of their first stop."""
        return list(dict.fromkeys(stop.session_id for stop in self.stops))

    def stops_at(self, file: str, line: int, session_id: str | None = None) -> list[Stop]:
        return [stop for stop in self.stops if stop.is_at(file, line) and session_id in (None, stop.session_id)]

    def stops_of(self, session_id: str | None) -> list[Stop]:
        """The stops of one session, in their order."""
        return [stop for stop in self.stops if stop.session_id == session_id]


def build_timeline(calls: Sequence[ToolCall]) -> Timeline:
    """Relate the calls of a trace to the pauses of the program.

    A call that failed changed nothing and observed nothing, so it has no
    place in the timeline.
    """
    stops: list[Stop] = []
    movement = _Movement()
    paused: dict[str, Stop] = {}
    last_resume: dict[str, int] = {}
    writes: dict[str, list[tuple[int, str]]] = {}
    scopes: dict[str, list[tuple[int, ToolCall]]] = {}

    for index, call in enumerate(calls):
        session_id = call.session_id
        if session_id is None:
            continue
        writes.setdefault(session_id, []).extend((index, name) for name in sorted(written_names(call)))
        if not call.ok or call.tool == "create_session":
            continue
        if call.tool == "wait_for_stopped":
            # "exited" and "timeout" need nothing: a program is running when
            # it ends, so no pause is open, and a timeout changes nothing.
            if call.data.get("status") == "stopped":
                stop = _stop(session_id, call, index, last_resume.get(session_id), writes[session_id], scopes.setdefault(session_id, []))
                stops.append(stop)
                paused[session_id] = stop
                movement.stopped(session_id)
        elif call.tool in RESUME_TOOLS or call.tool == "goto":
            movement.set_running(session_id, index, from_a_collected_stop=session_id in paused, jump=call.tool == "goto")
            # After `goto` the program is paused at another line; the next
            # `wait_for_stopped` reports that position as a new stop.
            paused.pop(session_id, None)
            last_resume[session_id] = index
        elif call.tool == "terminate_session":
            paused.pop(session_id, None)
        elif session_id in paused:
            paused[session_id].calls.append((index, call))
            if call.tool == "get_scopes":
                scopes[session_id].append((index, call))

    return Timeline(calls=list(calls), stops=stops, unseen=movement.unseen)


class _Movement:
    """Finds the stops that the agent left without collecting them."""

    def __init__(self) -> None:
        self.unseen: list[UnseenStop] = []
        # The sessions whose program has paused or moved before, and those
        # whose program is paused where a `goto` put it.
        self._under_way: set[str] = set()
        self._after_jump: set[str] = set()

    def stopped(self, session_id: str) -> None:
        """Take note that the agent collected a stop."""
        self._under_way.add(session_id)
        self._after_jump.discard(session_id)

    def set_running(self, session_id: str, position: int, *, from_a_collected_stop: bool, jump: bool) -> None:
        """Take note of a successful call that set the program running, or that moved it with `goto`.

        The server accepted the call, so the program was paused.  After a
        `goto` it is paused where the jump put it.  Anywhere else, a
        pause that the agent did not collect is one that the trace does
        not have.
        """
        if not from_a_collected_stop and session_id not in self._after_jump:
            self.unseen.append(UnseenStop(session_id, left_at=position, first=session_id not in self._under_way))
        self._under_way.add(session_id)
        if jump:
            self._after_jump.add(session_id)
        else:
            self._after_jump.discard(session_id)


def written_names(call: ToolCall) -> set[str]:
    """Return the names to which the call may have given a value of the agent's own.

    A local is given by its name, and an attribute of an object with a
    dot before it, as `assigned_names` gives them.  `set_variable` names
    its variable, which is a local or an attribute by the place that the
    call gives: both forms are returned.  Every text that the debugger
    evaluates can assign too: an expression such as `(total := 5)`, given
    to `evaluate_expression`, as the value of `set_variable`, as a watch,
    as the condition of a breakpoint, or between the braces of a log
    message.  A watch and a breakpoint count from the call that set them,
    whenever the debugger evaluates them.

    An expression that failed may have assigned before it failed, and so
    may the value of a `set_variable` that failed.  Any other call that
    failed changed nothing.
    """
    arguments = call.arguments
    if call.tool == "evaluate_expression":
        return assigned_names(arguments.get("expression"))
    if call.tool == "set_variable":
        # The debugger evaluates the value in the frame: with the value
        # `(peak := 99) or index` it assigns `peak` as well.
        name = arguments.get("name")
        return assigned_names(arguments.get("value")) | ({name, f".{name}"} if call.ok and isinstance(name, str) else set())
    if not call.ok:
        return set()
    if call.tool == "add_watch":
        return assigned_names(arguments.get("expression"))
    if call.tool == "add_breakpoints":
        names: set[str] = set()
        for argument in ("conditions", "hit_conditions", "log_messages"):
            texts = arguments.get(argument)
            for text in texts.values() if isinstance(texts, dict) else ():
                names |= assigned_names(text, template=argument == "log_messages")
        return names
    return set()


def _stop(session_id: str, call: ToolCall, index: int, resumed_at: int | None, writes: list[tuple[int, str]], scopes: list[tuple[int, ToolCall]]) -> Stop:
    data = call.data
    watches = data.get("watches")
    return Stop(
        session_id=session_id,
        reason=data.get("reason"),
        file=data.get("file"),
        line=data.get("line"),
        function=data.get("function"),
        frame_id=data.get("frame_id"),
        watches=tuple(entry for entry in watches if isinstance(entry, dict)) if isinstance(watches, list) else (),
        reported_at=index,
        resumed_at=resumed_at,
        writes=writes,
        scopes=scopes,
    )
