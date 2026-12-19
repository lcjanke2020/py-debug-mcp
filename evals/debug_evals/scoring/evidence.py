"""Where a valid observation of an answer comes from.

An answer earns full credit only when the agent observed its value
through the debugger: from the source that the answer's rule names, while
the program was paused where the rule says.  The rules read parsed tool
answers.  They never search text, so a value that an error message
echoes, or that a constant expression spells out, is not an observation.

Nor is a value that the agent put there.  From the call in which the
agent assigned a name (`set_variable`, or `(checksum := 5)` in any text
that the debugger evaluates), what the debugger reports for that name in
that session is the agent's own value, and it counts for nothing.  A
local and an attribute of the same name are two things: `(unit_price := 5)`
leaves `order.unit_price` as it was, and `other.rate = 5` leaves the
local `rate`.

Each rule is a class with a method `observed(expected, timeline)`.
"""

import ast
import os
from dataclasses import dataclass
from typing import Any, TYPE_CHECKING

from debug_evals.scoring.values import UNREADABLE, elements_of, names_in, observed_matches, same_expression, same_file


if TYPE_CHECKING:
    from collections.abc import Iterator

    from debug_evals.scoring.trace import Stop, Timeline, ToolCall


@dataclass(frozen=True)
class Place:
    """Where the program has to be paused for an observation to count.

    The file always counts.  A field that is None restricts nothing.
    `reason` is the reason that the stop gives: `breakpoint`, `step`,
    `exception`, `goto`.
    """

    file: str
    line: int | None = None
    function: str | None = None
    reason: str | None = None

    def holds(self, stop: Stop) -> bool:
        return (
            same_file(self.file, stop.file) and self.line in (None, stop.line) and self.function in (None, stop.function) and self.reason in (None, stop.reason)
        )


@dataclass(frozen=True)
class Variable:
    """The value of a local variable, or of an attribute of one such as `order.unit_price`.

    Valid sources, at a stop in the place and for the frame of the stop:

    - `get_variables` on the Locals scope: the entry with that name.  For
      an attribute: the entry with the attribute's name, in the variables
      of the entry that the Locals scope has for its owner.  The reference
      of the scope may come from a `get_scopes` call at an earlier stop in
      the same frame, and the id of the stopped frame is such a reference
      too: the debugger answers it with the same entries.  The owner has
      to be listed at this stop;
    - `evaluate_expression` whose expression is the reference alone, or a
      tuple or list that has it as an element, such as `(checksum, peak)`;
    - for an attribute: `get_variables` on the reference that
      `evaluate_expression` gave at this stop for the owner alone
      (`data.variables_reference` of the answer to `order`).
    """

    reference: str
    place: Place

    def __post_init__(self) -> None:
        if not all(part.isidentifier() for part in self.reference.split(".")):
            raise ValueError(f"not a name or an attribute of one: {self.reference!r}")

    def reported_at(self, stop: Stop) -> Iterator[str]:
        """Yield every text that the debugger gave for the reference at this stop, from a valid source."""
        if not self.place.holds(stop):
            return
        *owners, name = self.reference.split(".")
        references = local_scope_references(stop)
        for depth, owner in enumerate(owners, start=1):
            references = _references_of(stop, references, owner) | _evaluated_references(stop, ".".join(owners[:depth]))
        own = written_forms(self.reference)
        for position, call in stop.calls:
            if stop.written_by(position) & own:
                continue
            if call.tool == "get_variables" and call.arguments.get("variables_reference") in references:
                yield from _entries_named(call, name)
            elif call.tool == "evaluate_expression" and call.arguments.get("frame_id") == stop.frame_id:
                yield from _evaluated(call, self.reference)

    def observed(self, expected: Any, timeline: Timeline) -> bool:
        return any(observed_matches(expected, text) for stop in timeline.stops for text in self.reported_at(stop))


def written_forms(reference: str) -> set[str]:
    """Return what an assignment has to name to make the value of a reference the agent's own.

    For `rate` that is the local `rate`.  For `order.unit_price` it is
    the local `order`, and the attribute `.unit_price` of any object,
    because another name may stand for the same order.  A local
    `unit_price` is another thing, and so is the attribute `rate` of
    some object.
    """
    first, *attributes = reference.split(".")
    return {first, *(f".{attribute}" for attribute in attributes)}


@dataclass(frozen=True)
class Watch:
    """The value of a watch expression.

    Valid sources, at a stop in the place: the watch values that arrive
    with the stop, and `evaluate_watches` for the frame of the stop.
    The same text given to `evaluate_expression` is not a watch.
    """

    expression: str
    place: Place

    def reported_at(self, stop: Stop) -> Iterator[str]:
        """Yield every text that the debugger gave for the watch at this stop, from a valid source."""
        if not self.place.holds(stop):
            return
        names = names_in(self.expression)
        if not names & stop.written_by(stop.reported_at):
            yield from _results_for(stop.watches, self.expression)
        for position, call in stop.calls:
            if call.tool == "evaluate_watches" and call.arguments.get("frame_id") == stop.frame_id and not names & stop.written_by(position):
                yield from _results_for(call.data.get("results"), self.expression)

    def observed(self, expected: Any, timeline: Timeline) -> bool:
        return any(observed_matches(expected, text) for stop in timeline.stops for text in self.reported_at(stop))


@dataclass(frozen=True)
class FunctionName:
    """The name of the function in which the program is paused.

    Valid sources, at a stop in the place: the function that the stop
    itself names, and the top frame of `get_stack_trace`.
    """

    place: Place

    def reported_at(self, stop: Stop) -> Iterator[str]:
        if not self.place.holds(stop):
            return
        if isinstance(stop.function, str):
            yield stop.function
        for names in stacks_at(stop, complete=False):
            yield from names[:1]

    def observed(self, expected: Any, timeline: Timeline) -> bool:
        return any(name == expected for stop in timeline.stops for name in self.reported_at(stop))


@dataclass(frozen=True)
class FrameNames:
    """The names of the frames of the stack, the top frame first.

    Valid source: `get_stack_trace` at a stop in the place.  The stop
    names one function only, so it is not a source for the stack.
    """

    place: Place

    def reported_at(self, stop: Stop) -> Iterator[list[str]]:
        if self.place.holds(stop):
            yield from stacks_at(stop)

    def observed(self, expected: Any, timeline: Timeline) -> bool:
        return any(names == list(expected) for stop in timeline.stops for names in self.reported_at(stop))


@dataclass(frozen=True)
class BreakpointLines:
    """The lines of one file that have a breakpoint.

    Valid source: `list_breakpoints`.  The answers of `create_session` and
    of `add_breakpoints` carry the same inventory and do not count,
    because the answer is about listing.  The order of the lines does
    not matter.
    """

    file: str

    def reported(self, timeline: Timeline) -> Iterator[list[int]]:
        for call in timeline.calls:
            if call.tool != "list_breakpoints" or not call.ok:
                continue
            inventory = call.data.get("breakpoints")
            for file, lines in inventory.items() if isinstance(inventory, dict) else ():
                if same_file(self.file, file) and isinstance(lines, list) and all(isinstance(line, int) for line in lines):
                    yield lines

    def observed(self, expected: Any, timeline: Timeline) -> bool:
        return any(sorted(lines) == sorted(expected) for lines in self.reported(timeline))


@dataclass(frozen=True)
class AnyOf:
    """One of several rules: for an answer whose prompt names no route.

    A scenario that states a goal only cannot ask for one tool.  The
    value then counts from each source that reports the variable itself
    while the program is paused.
    """

    rules: tuple[Variable | Watch, ...]

    def reported_at(self, stop: Stop) -> Iterator[str]:
        """Yield every text that the debugger gave at this stop, from a valid source of one of the rules."""
        for rule in self.rules:
            yield from rule.reported_at(stop)

    def observed(self, expected: Any, timeline: Timeline) -> bool:
        return any(rule.observed(expected, timeline) for rule in self.rules)


Evidence = Variable | Watch | FunctionName | FrameNames | BreakpointLines | AnyOf


def stacks_at(stop: Stop, *, complete: bool = True) -> Iterator[list[str]]:
    """Yield frame names from the top, requiring the end unless only the top matters."""
    for frames in stack_frames_at(stop, complete=complete):
        names = [name for frame in frames if isinstance(name := frame.get("name"), str)]
        if names and len(names) == len(frames):
            yield names


def stack_frames_at(stop: Stop, *, complete: bool = False) -> Iterator[list[dict[str, Any]]]:
    """Combine contiguous pages from the top of each thread's stack at this stop."""
    stacks: dict[int, dict[int, dict[str, Any]]] = {}
    totals: dict[int, int] = {}
    empty_pages: dict[int, set[int]] = {}
    for _, call in stop.calls:
        if call.tool != "get_stack_trace":
            continue
        thread = call.arguments.get("thread_id")
        start = call.arguments.get("start_frame", 0)
        if type(thread) is not int or type(start) is not int or start < 0:
            continue
        body = call.data.get("body")
        if not isinstance(body, dict):
            continue
        page = body.get("stackFrames")
        if not isinstance(page, list) or not all(isinstance(frame, dict) for frame in page):
            continue
        stack = stacks.setdefault(thread, {})
        stack.update(enumerate(page, start))
        # A short page alone does not prove that the stack ended. Without
        # a total, require an empty page immediately after the last frame.
        if type(total := body.get("totalFrames")) is int:
            totals[thread] = total
        elif not page:
            empty_pages.setdefault(thread, set()).add(start)
        frames = []
        while len(frames) in stack:
            frames.append(stack[len(frames)])
        at_end = len(frames) == totals[thread] if thread in totals else len(frames) in empty_pages.get(thread, ())
        if frames and (not complete or at_end):
            yield frames


def frame_file(frame: dict[str, Any]) -> str | None:
    """Return the real path of the source file of a stack frame."""
    source = frame.get("source")
    path = source.get("path") if isinstance(source, dict) else None
    return os.path.realpath(path) if isinstance(path, str) else None


def local_scope_references(stop: Stop) -> set[int]:
    """References of the locals of the stopped frame: those that `get_scopes` gave for that frame in this session, and the id of the frame.

    Not at this stop only.  A frame keeps its id while it lives, and the
    debugger answers `get_variables` on a reference from an earlier stop
    in that frame with the values of now.  A reference of another frame
    is no reference of this one.  The debugger refuses that of a frame
    that has ended, and it answers that of a caller with the caller's
    values, which are not those of the stopped frame.

    The debugger also answers `get_variables` for the id of a frame, with
    the entries of its Locals scope and without a `get_scopes` call
    before.  The stop names that id, so an agent can come to read the
    locals this way, and it is a read of the variables of the frame.
    """
    references: set[int] = {stop.frame_id} if isinstance(stop.frame_id, int) else set()
    for _, call in stop.scopes:
        if call.arguments.get("frame_id") != stop.frame_id:
            continue
        for scope in _body_list(call, "scopes"):
            if scope.get("name") == "Locals" and isinstance(scope.get("variablesReference"), int):
                references.add(scope["variablesReference"])
    return references


def _references_of(stop: Stop, references: set[int], name: str) -> set[int]:
    """References of the variable *name*, as `get_variables` on one of *references* gave them at this stop."""
    found: set[int] = set()
    for _, call in stop.calls:
        if call.tool != "get_variables" or call.arguments.get("variables_reference") not in references:
            continue
        for variable in _body_list(call, "variables"):
            reference = variable.get("variablesReference")
            if variable.get("name") == name and isinstance(reference, int) and reference > 0:
                found.add(reference)
    return found


def _evaluated_references(stop: Stop, reference: str) -> set[int]:
    """References that `evaluate_expression` gave at this stop for *reference* alone, in the frame of the stop.

    The answer names the object in `data.variables_reference`, and
    `get_variables` on that number lists the variables of the object, as
    it does for the entry that the Locals scope has for the same
    variable.  Any other expression may give another object, and a tuple
    gives the reference of the tuple.
    """
    wanted = ast.dump(ast.parse(reference, mode="eval").body)
    found: set[int] = set()
    for _, call in stop.calls:
        expression = call.arguments.get("expression")
        given = call.data.get("variables_reference")
        if call.tool != "evaluate_expression" or call.arguments.get("frame_id") != stop.frame_id:
            continue
        if not isinstance(expression, str) or type(given) is not int or given <= 0:
            continue
        try:
            node = ast.parse(expression.strip(), mode="eval").body
        except UNREADABLE:
            continue
        if ast.dump(node) == wanted:
            found.add(given)
    return found


def _body_list(call: ToolCall, key: str) -> list[dict[str, Any]]:
    """Return the list under `data.body.<key>` of a raw debugger answer."""
    body = call.data.get("body")
    entries = body.get(key) if isinstance(body, dict) else None
    return [entry for entry in entries if isinstance(entry, dict)] if isinstance(entries, list) else []


def _entries_named(call: ToolCall, name: str) -> Iterator[str]:
    for variable in _body_list(call, "variables"):
        if variable.get("name") == name and isinstance(variable.get("value"), str):
            yield variable["value"]


def _evaluated(call: ToolCall, reference: str) -> Iterator[str]:
    """Yield what an `evaluate_expression` call reported for *reference*.

    Only the reference itself is an observation.  Any other expression
    may compute the value or spell it out, and counts for nothing.
    """
    result = call.data.get("result")
    expression = call.arguments.get("expression")
    if not isinstance(result, str) or not isinstance(expression, str):
        return
    try:
        node = ast.parse(expression.strip(), mode="eval").body
    except UNREADABLE:
        return
    wanted = ast.dump(ast.parse(reference, mode="eval").body)
    if isinstance(node, (ast.Tuple, ast.List)):
        yield from _elements(node, result, wanted)
    elif ast.dump(node) == wanted:
        yield result


def _elements(node: ast.Tuple | ast.List, result: str, wanted: str) -> Iterator[str]:
    """Yield the elements of the answer to `(a, b)` that stand at the position of the reference.

    The answer is the repr of a tuple or a list.  It must have one
    element for each element of the expression, or the positions mean
    nothing.  Another element may be an object whose repr is no literal.
    It takes nothing from the one that is asked for, unless its repr has
    a comma outside brackets and strings: then the count is another.

    A starred element stands for any number of values, so with one in the
    expression no position is known: `(*[0, 4761, 91], checksum, peak,
    *[], *[])` has five elements and five values, and the constants are
    where the names are counted.
    """
    values = elements_of(result)
    if values is None or len(values) != len(node.elts) or any(isinstance(element, ast.Starred) for element in node.elts):
        return
    for element, value in zip(node.elts, values, strict=True):
        if ast.dump(element) == wanted:
            yield value


def _results_for(entries: object, expression: str) -> Iterator[str]:
    if not isinstance(entries, (list, tuple)):
        return
    for entry in entries:
        if isinstance(entry, dict) and same_expression(expression, entry.get("expression")) and isinstance(entry.get("result"), str):
            yield entry["result"]
