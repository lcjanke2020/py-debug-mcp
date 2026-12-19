"""Hand-written traces, in the form in which the server answers.

`TraceBuilder` records the calls of an imagined run.  Each method adds
one call with the answer that the server gives for it.  The forms were
taken from the real server; the whole-run tests keep them honest.
"""

import os
from typing import Any

from debug_evals.scoring.trace import ToolCall


FRAME = 2
# The frame of the function that calls the one under study.  A frame has an id of its own.
OUTER_FRAME = 1
LOCALS = 5
GLOBALS = 6


class TraceBuilder:
    def __init__(self, program: str, session: str = "session-1") -> None:
        # The file that the session was created for.  It is the file of
        # every call that names none.
        self.program = program
        self.session = session
        self.calls: list[ToolCall] = []
        # The frame of the last stop: what a call is about when it names no frame.
        self.frame = FRAME
        self._breakpoints: dict[str, list[int]] = {}
        self._watches: list[str] = []
        self._filters: list[str] = []
        self._turn = 0

    def _add(self, tool: str, arguments: dict[str, Any], answer: dict[str, Any] | None, *, error: str | None = None, same_turn: bool = False) -> None:
        if not same_turn:
            self._turn += 1
        self.calls.append(ToolCall(tool=tool, arguments=arguments, answer=answer, error=error, turn=f"{self.session}-turn-{self._turn}"))

    def _ok(self, tool: str, arguments: dict[str, Any], data: dict[str, Any] | None = None, *, same_turn: bool = False) -> None:
        answer: dict[str, Any] = {"ok": True} if data is None else {"ok": True, "data": data}
        self._add(tool, {"session_id": self.session, **arguments}, answer, same_turn=same_turn)

    def _inventory(self, file: str, unverified: frozenset[int] = frozenset()) -> dict[str, Any]:
        return {
            "breakpoints": {name: list(lines) for name, lines in self._breakpoints.items() if lines},
            "results": [{"file": file, "line": line, "verified": line not in unverified, "bound_line": line} for line in self._breakpoints.get(file, [])],
        }

    # --- the session ---

    def create(self, lines: list[int], **launch: Any) -> None:
        """Create the session.  Without *launch* arguments the program is launched as a script."""
        self._breakpoints[self.program] = sorted(lines)
        arguments = {**(launch or {"script": os.path.basename(self.program)}), "cwd": os.path.dirname(self.program), "runner": [], "breakpoint_lines": lines}
        self._add("create_session", arguments, {"ok": True, "session_id": self.session, "data": self._inventory(self.program)})

    def terminate(self) -> None:
        self._ok("terminate_session", {})

    # --- running and stopping ---

    def stopped(
        self,
        line: int,
        *,
        reason: str = "breakpoint",
        function: str = "main",
        file: str | None = None,
        frame_id: int = FRAME,
        watches: dict[str, str] | None = None,
    ) -> None:
        self.frame = frame_id
        data: dict[str, Any] = {
            "status": "stopped",
            "reason": reason,
            "thread_id": 1,
            "frame_id": frame_id,
            "primary_frame_id": FRAME,
            "file": file or self.program,
            "line": line,
            "function": function,
        }
        if watches is not None:
            data["watches"] = [{"expression": expression, "result": result} for expression, result in watches.items()]
        self._ok("wait_for_stopped", {"timeout": 30}, data)

    def exited(self) -> None:
        self._ok("wait_for_stopped", {"timeout": 30}, {"status": "exited", "return_code": 0})

    def resume(self, tool: str = "continue_execution") -> None:
        self._ok(tool, {"thread_id": 1})

    def goto_targets(self, line: int, *, target_id: int = 0, file: str | None = None) -> None:
        arguments: dict[str, Any] = {"line": line} if file is None else {"line": line, "file": file}
        label = f"{file or self.program}:{line}"
        self._ok("goto_targets", arguments, {"body": {"targets": [{"id": target_id, "label": label, "line": line}]}})

    def goto(self, target_id: int = 0) -> None:
        self._ok("goto", {"thread_id": 1, "target_id": target_id})

    # --- breakpoints ---

    def add_breakpoints(
        self,
        lines: list[int],
        *,
        conditions: dict[str, str] | None = None,
        hit_conditions: dict[str, str] | None = None,
        file: str | None = None,
        verified: bool = True,
    ) -> None:
        """Add breakpoints.  With *verified* false the debugger takes the lines and does not verify them."""
        target = file or self.program
        self._breakpoints[target] = sorted({*self._breakpoints.get(target, []), *lines})
        arguments: dict[str, Any] = {"lines": lines}
        if conditions is not None:
            arguments["conditions"] = conditions
        if hit_conditions is not None:
            arguments["hit_conditions"] = hit_conditions
        if file is not None:
            arguments["file"] = file
        self._ok("add_breakpoints", arguments, self._inventory(target, frozenset() if verified else frozenset(lines)))

    def remove_breakpoints(self, lines: list[int]) -> None:
        self._breakpoints[self.program] = [line for line in self._breakpoints.get(self.program, []) if line not in lines]
        self._ok("remove_breakpoints", {"lines": lines}, self._inventory(self.program))

    def list_breakpoints(self, inventory: dict[str, list[int]] | None = None) -> None:
        """List the breakpoints.  *inventory* replaces what the trace holds, for an answer that the trace could not have."""
        held = {name: list(lines) for name, lines in self._breakpoints.items() if lines}
        self._ok("list_breakpoints", {}, {"breakpoints": held if inventory is None else inventory})

    def set_function_breakpoints(self, names: list[str]) -> None:
        self._ok("set_function_breakpoints", {"names": names}, {"results": [{"name": name, "verified": True} for name in names]})

    def exception_breakpoints(self, filters: list[str]) -> None:
        self._filters = list(filters)
        self._ok("set_exception_breakpoints", {"filters": filters}, {"success": True, "command": "setExceptionBreakpoints"})

    # --- looking ---

    def add_watch(self, expression: str) -> None:
        self._watches.append(expression)
        self._ok("add_watch", {"expression": expression}, {"watches": list(self._watches)})

    def evaluate(self, expression: str, result: str, *, frame_id: int | None = None, same_turn: bool = False, reference: int | None = None) -> None:
        """Evaluate an expression.  With *reference* the answer names an object whose variables `get_variables` lists."""
        frame = self.frame if frame_id is None else frame_id
        data: dict[str, Any] = {"result": result} if reference is None else {"result": result, "type": "object", "variables_reference": reference}
        self._ok("evaluate_expression", {"expression": expression, "frame_id": frame}, data, same_turn=same_turn)

    def scopes(self, *, frame_id: int | None = None) -> None:
        scopes = [{"name": "Locals", "variablesReference": LOCALS, "expensive": False}, {"name": "Globals", "variablesReference": GLOBALS, "expensive": False}]
        self._ok("get_scopes", {"frame_id": self.frame if frame_id is None else frame_id}, {"body": {"scopes": scopes}})

    def variables(self, reference: int, values: dict[str, str | tuple[str, int]]) -> None:
        """List the variables of a reference.  A value given as `(text, reference)` is an object with variables of its own."""
        variables = []
        for name, value in values.items():
            text, child = value if isinstance(value, tuple) else (value, 0)
            variables.append({"name": name, "value": text, "type": "int" if child == 0 else "object", "evaluateName": name, "variablesReference": child})
        self._ok("get_variables", {"variables_reference": reference}, {"body": {"variables": variables}})

    def set_variable(self, name: str, value: str | int, *, reference: int = LOCALS, reported: str | None = None) -> None:
        """Set a variable.  The debugger answers with the value that the variable has afterwards."""
        body = {"value": str(value) if reported is None else reported, "type": "int", "variablesReference": 0}
        self._ok("set_variable", {"variables_reference": reference, "name": name, "value": value}, {"success": True, "command": "setVariable", "body": body})

    def evaluate_watches(self, results: dict[str, str], *, frame_id: int | None = None) -> None:
        frame = self.frame if frame_id is None else frame_id
        self._ok("evaluate_watches", {"frame_id": frame}, {"results": [{"expression": expression, "result": result} for expression, result in results.items()]})

    def stack(self, frames: list[tuple[str, str]], *, start_frame: int = 0, frame_count: int = 20, thread_id: int = 1) -> None:
        """Read one page of a stack given as (function, file) pairs, top frame first."""
        entries = [
            {"id": FRAME + position, "name": name, "line": 1, "column": 1, "source": {"path": file, "sourceReference": 0}}
            for position, (name, file) in enumerate(frames)
        ]
        page = entries[start_frame : start_frame + frame_count]
        arguments = {"thread_id": thread_id, "start_frame": start_frame, "frame_count": frame_count}
        self._ok("get_stack_trace", arguments, {"body": {"stackFrames": page, "totalFrames": len(entries)}})

    # --- failing and submitting ---

    def failed(self, tool: str, arguments: dict[str, Any], error: str) -> None:
        self._add(tool, {"session_id": self.session, **arguments}, None, error=error)

    def submit(self, values: dict[str, Any], *, same_turn: bool = False) -> None:
        self._add("submit_result", dict(values), {"ok": True, "data": dict(values)}, same_turn=same_turn)
