"""The breakpoints of a session at a given moment of a trace.

"The condition was set before the resume" is a statement about the state
of the breakpoints when the resume was called, and not about the text of
one call: a breakpoint can be removed again, and options given later
replace the ones before.  This module replays the breakpoint calls of a
session, as the server applies them, up to a position in the trace.
"""

import os
from typing import Any, TYPE_CHECKING


if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from debug_evals.scoring.trace import ToolCall

# Argument of `add_breakpoints`, and the name of the option that it sets.
OPTION_ARGUMENTS = (("conditions", "condition"), ("hit_conditions", "hit_condition"), ("log_messages", "log_message"))

# For each file, by real path: the lines with a breakpoint, each with its options.
BreakpointState = dict[str, dict[int, dict[str, str]]]


def breakpoint_state(calls: Sequence[ToolCall], session_id: str, before: int) -> BreakpointState:
    """Return the breakpoints of a session as they stood before the call at position *before*.

    The lines come from the inventory that every breakpoint call returns,
    so they are the lines that the server holds.  The options follow the
    server's rule: options given for a line replace all options that the
    line had, a line that is added again without options keeps them, and
    a line that is removed loses them.
    """
    state: BreakpointState = {}
    for call in calls[:before]:
        if not call.ok or call.session_id != session_id:
            continue
        if call.tool not in ("create_session", "add_breakpoints", "remove_breakpoints"):
            continue
        inventory = _inventory(call.data.get("breakpoints"))
        state = {file: {line: state.get(file, {}).get(line, {}) for line in lines} for file, lines in inventory.items()}
        if call.tool != "add_breakpoints":
            continue
        changed = state.get(_changed_file(call), {})
        for line, options in _given_options(call.arguments).items():
            if line in changed:
                changed[line] = options
    return state


def lines_ever_set(calls: Sequence[ToolCall], session_id: str | None, file: str) -> set[int]:
    """Return every line of *file* on which the session had a breakpoint at some moment.

    The lines come from the inventories that the breakpoint calls
    returned, so a breakpoint that was removed again is among them.
    """
    real = os.path.realpath(file)
    lines: set[int] = set()
    for call in calls:
        if call.ok and call.session_id == session_id and call.tool in ("create_session", "add_breakpoints", "remove_breakpoints"):
            lines.update(_inventory(call.data.get("breakpoints")).get(real, []))
    return lines


def functions_ever_set(calls: Sequence[ToolCall], session_id: str | None) -> set[str]:
    """Include every successful selection, even if later replaced or cleared."""
    names: set[str] = set()
    for call in calls:
        if not call.ok or call.session_id != session_id:
            continue
        if call.tool == "set_function_breakpoints":
            results = call.data.get("results")
            requested = call.arguments.get("names")
            if isinstance(requested, list):
                names.update(name for name in requested if isinstance(name, str))
        elif call.tool == "create_session":
            results = call.data.get("function_results")
        else:
            continue
        if isinstance(results, list):
            names.update(item["name"] for item in results if isinstance(item, dict) and isinstance(item.get("name"), str))
    return names


def options_at(state: BreakpointState, file: str, line: int) -> dict[str, str] | None:
    """Return the options of the breakpoint on a line, or None if the line has no breakpoint."""
    return state.get(os.path.realpath(file), {}).get(line)


def _inventory(breakpoints: object) -> dict[str, list[int]]:
    if not isinstance(breakpoints, dict):
        return {}
    return {
        os.path.realpath(file): [line for line in lines if isinstance(line, int)]
        for file, lines in breakpoints.items()
        if isinstance(file, str) and isinstance(lines, list)
    }


def _changed_file(call: ToolCall) -> str:
    """Return the real path of the file whose breakpoints the call changed, as the server resolved it."""
    results = call.data.get("results")
    if isinstance(results, list):
        for result in results:
            if isinstance(result, dict) and isinstance(result.get("file"), str):
                return os.path.realpath(result["file"])
    return ""


def _given_options(arguments: Mapping[str, Any]) -> dict[int, dict[str, str]]:
    given: dict[int, dict[str, str]] = {}
    for argument, option in OPTION_ARGUMENTS:
        entries = arguments.get(argument)
        if not isinstance(entries, dict):
            continue
        for key, text in entries.items():
            line = _line_of(key)
            if line is not None and isinstance(text, str):
                given.setdefault(line, {})[option] = text
    return given


def _line_of(key: object) -> int | None:
    """Return the line that the key of an option names, read as the server reads it: with `int`, so " 22 " is line 22."""
    try:
        return int(str(key))
    except ValueError:
        return None
