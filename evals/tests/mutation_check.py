"""Change one scoring rule at a time, and check that the tests which need no server notice.

    uv run python -m tests.mutation_check        (in `evals/`)

An entry names a rule, the file that states it, the text that states it,
and the text of a wrong rule.  The check works on a copy of `debug_evals/`
and `tests/`, so the checkout stays as it is.  It fails when a wrong rule
passes the tests.  It also fails when the text of a rule is no longer in
its file: the entry then has to follow the code.

This is not a test.  It runs the tests once for each entry, which takes
three to four minutes.  Run it after a change to a scoring rule, and give a
new rule its entries.
"""
# ruff: noqa: E501
# The texts are lines of code, and each entry stays on one line.

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path


EVALS = Path(__file__).resolve().parent.parent

E = "debug_evals/scoring/evidence.py"
V = "debug_evals/scoring/values.py"
S = "debug_evals/scoring/score.py"
T = "debug_evals/scoring/trace.py"
B = "debug_evals/scoring/breakpoints.py"
CW = "debug_evals/scenarios/conditional_and_watch.py"
IM = "debug_evals/scenarios/inspect_and_mutate.py"
ST = "debug_evals/scenarios/step_in_cross_file.py"
RE = "debug_evals/scenarios/raised_exception.py"
IG = "debug_evals/scenarios/inventory_and_goto.py"
MV = "debug_evals/scenarios/mystery_value.py"

# (the wrong rule, the file, the text of the rule, the text of the wrong rule)
MUTATIONS = [
    # evidence rules
    ("place ignores the line", E, "self.line in (None, stop.line) and ", ""),
    ("place ignores the function", E, "self.function in (None, stop.function) and ", ""),
    ("place ignores the reason", E, " and self.reason in (None, stop.reason)", ""),
    ("place ignores the file", E, "            same_file(self.file, stop.file) and ", "            "),
    (
        "an attribute is read from any entry of that name",
        E,
        '        for depth, owner in enumerate(owners, start=1):\n            references = _references_of(stop, references, owner) | _evaluated_references(stop, ".".join(owners[:depth]))\n',
        "",
    ),
    (
        "the owner is found in any scope",
        E,
        'if call.tool != "get_variables" or call.arguments.get("variables_reference") not in references:\n            continue\n        for variable in _body_list(call, "variables"):\n            reference',
        'if call.tool != "get_variables":\n            continue\n        for variable in _body_list(call, "variables"):\n            reference',
    ),
    ("function name from any frame of the stack", E, "            yield from names[:1]", "            yield from names"),
    (
        "the stop is a source for the stack",
        E,
        "        if self.place.holds(stop):\n            yield from stacks_at(stop)",
        "        if self.place.holds(stop):\n            yield [stop.function] if isinstance(stop.function, str) else []\n            yield from stacks_at(stop)",
    ),
    ("frames in any order", E, "return any(names == list(expected) for stop", "return any(sorted(names) == sorted(expected) for stop"),
    ("a prefix of the frames is enough", E, "return any(names == list(expected) for stop", "return any(names[: len(expected)] == list(expected) for stop"),
    ("a page prefix counts as the complete stack", E, "if frames and (not complete or at_end):", "if frames:"),
    ("an empty page at any offset proves the end", E, "len(frames) in empty_pages.get(thread, ())", "thread in empty_pages"),
    ("stack traces of any stop", E, "        if self.place.holds(stop):\n            yield from stacks_at(stop)", "        yield from stacks_at(stop)"),
    (
        "add_breakpoints is a listing",
        E,
        'if call.tool != "list_breakpoints" or not call.ok:',
        'if call.tool not in ("list_breakpoints", "add_breakpoints", "create_session") or not call.ok:',
    ),
    ("lines of any file", E, "if same_file(self.file, file) and isinstance(lines, list)", "if isinstance(lines, list)"),
    ("a subset of the lines is enough", E, "return any(sorted(lines) == sorted(expected) for lines", "return any(set(lines) <= set(expected) for lines"),
    (
        "any-of needs all",
        E,
        "return any(rule.observed(expected, timeline) for rule in self.rules)",
        "return all(rule.observed(expected, timeline) for rule in self.rules)",
    ),
    (
        "attribute expressions match by their last name",
        E,
        "    elif ast.dump(node) == wanted:\n        yield result",
        "    elif ast.dump(node) == wanted or (isinstance(node, ast.Name) and node.id == reference.split('.')[-1]):\n        yield result",
    ),
    # lists of values
    (
        "lists of another length match",
        V,
        "    if not isinstance(values, (list, tuple)) or len(values) != len(expected):\n        return False\n    if not any_order:",
        "    if not isinstance(values, (list, tuple)):\n        return False\n    if not any_order:",
    ),
    ("order never matters", V, "    if not any_order:\n        return all(", "    if False:\n        return all("),
    ("order always matters", V, "    if not any_order:\n        return all(", "    if True:\n        return all("),
    ("duplicates match one element twice", V, "        del left[found]\n", ""),
    # inspect-and-mutate
    (
        "the argument decides, not the answer",
        IM,
        "shown = [(position, call) for position, call in in_scope if observed_matches(new_rate, _reported(call))]",
        "shown = in_scope",
    ),
    (
        "the answer decides, whatever the call gave and whatever was assigned before",
        IM,
        'done = [position for position, call in shown if VARIABLE not in stop.written_by(position - 1) or submitted_matches(new_rate, call.arguments.get("value"))]',
        "done = [position for position, call in shown]",
    ),
    (
        "the call has to give the value as a literal, also for a variable that was never assigned",
        IM,
        'done = [position for position, call in shown if VARIABLE not in stop.written_by(position - 1) or submitted_matches(new_rate, call.arguments.get("value"))]',
        'done = [position for position, call in shown if submitted_matches(new_rate, call.arguments.get("value"))]',
    ),
    (
        "the call itself counts as an earlier assignment",
        IM,
        "if VARIABLE not in stop.written_by(position - 1) or submitted_matches",
        "if VARIABLE not in stop.written_by(position) or submitted_matches",
    ),
    (
        "set_variable in any scope",
        IM,
        'in_scope = [(position, call) for position, call in named if call.arguments.get("variables_reference") in scopes]',
        "in_scope = named",
    ),
    ("set_variable on any name", IM, 'named = [(position, call) for position, call in attempts if call.arguments.get("name") == VARIABLE]', "named = attempts"),
    (
        "a stop before the change counts as the later stop",
        IM,
        "resumed_after = [stop for stop in stops if changes and stop.resumed_at is not None and stop.resumed_at > changes[0]]",
        "resumed_after = [stop for stop in stops if changes]",
    ),
    ("the later stop on any line", IM, "later = next((stop for stop in resumed_after if after.holds(stop)), None)", "later = next(iter(resumed_after), None)"),
    (
        "an error text is a reading of total",
        IM,
        "reported = [text for text in total.reported_at(later) if not is_error_text(text)] if later is not None else []",
        "reported = list(total.reported_at(later)) if later is not None else []",
    ),
    # step-in-cross-file
    (
        "any resume into the helper",
        ST,
        '            elif resume != "step_in":\n                detail = f"`{resume}` led to the stop in `{HELPER}`, not `step_in`"\n',
        "",
    ),
    (
        "any reason of the stop in the helper",
        ST,
        '            elif stop.reason != "step":\n                detail = f"the stop in `{HELPER}` has the reason `{stop.reason}`, not `step`"\n',
        "",
    ),
    (
        "the step from any stop",
        ST,
        '            if not call_site.holds(previous):\n                detail = f"the stop in `{HELPER}` did not follow the stop at the call"\n            elif resume',
        "            if False:\n                pass\n            elif resume",
    ),
    ("a stop at the call for any reason", ST, 'any(stop.reason == "breakpoint" for stop in at_call),', "bool(at_call),"),
    ("a stack trace with any top frame", ST, "any(same_file(helper, top) for top in tops),", "bool(tops),"),
    ("breakpoints in the helper are allowed", ST, "                not violations,\n", "                True,\n"),
    (
        "function breakpoints in the helper are allowed",
        ST,
        "functions = sorted(functions_ever_set(timeline.calls, session_id).intersection(RULES))",
        "functions = []",
    ),
    (
        "a breakpoint in the helper counts only before the step",
        ST,
        "in_the_helper = sorted(lines_ever_set(timeline.calls, session_id, helper))",
        "in_the_helper = sorted(lines_ever_set(timeline.calls[: entered.reported_at] if entered else timeline.calls, session_id, helper))",
    ),
    (
        "the breakpoints of the program count as breakpoints in the helper",
        ST,
        "in_the_helper = sorted(lines_ever_set(timeline.calls, session_id, helper))",
        "in_the_helper = sorted(lines_ever_set(timeline.calls, session_id, program))",
    ),
    # raised-exception
    (
        "filters set after the resume count",
        RE,
        '    for call in calls[:before]:\n        if call.tool == "set_exception_breakpoints"',
        '    for call in calls:\n        if call.tool == "set_exception_breakpoints"',
    ),
    (
        "filters of another session count",
        RE,
        'if call.tool == "set_exception_breakpoints" and call.ok and call.session_id == session_id:',
        'if call.tool == "set_exception_breakpoints" and call.ok:',
    ),
    (
        "failed filter calls count",
        RE,
        'if call.tool == "set_exception_breakpoints" and call.ok and call.session_id == session_id:',
        'if call.tool == "set_exception_breakpoints" and call.session_id == session_id:',
    ),
    ("any filter will do", RE, "filters is not None and FILTER in filters, filter_detail", "filters is not None, filter_detail"),
    (
        "an earlier filter stays after it was cleared",
        RE,
        "            filters = [text for text in given if isinstance(text, str)] if isinstance(given, list) else []",
        "            filters = [*(filters or []), *([text for text in given if isinstance(text, str)] if isinstance(given, list) else [])]",
    ),
    ("any exception stop, not the first", RE, "first is not None and first.function == function,", "any(stop.function == function for stop in stops),"),
    ("a stop for any reason is an exception stop", RE, '    anywhere = Place(program, reason="exception")', "    anywhere = Place(program)"),
    ("line breakpoints in the check functions are allowed", RE, "                not in_the_checks,\n", "                True,\n"),
    ("the value need not be read at the stop for the exception", RE, "                bool(read),\n", "                True,\n"),
    (
        "the value read at any stop on the line of the raise counts",
        RE,
        "read = [text for text in value.reported_at(first) if not is_error_text(text)] if first is not None else []",
        "read = [text for stop in timeline.stops_of(session_id) for text in value.reported_at(stop) if not is_error_text(text)]",
    ),
    (
        "an error text is a reading of the value",
        RE,
        "read = [text for text in value.reported_at(first) if not is_error_text(text)] if first is not None else []",
        "read = list(value.reported_at(first)) if first is not None else []",
    ),
    (
        "only the lines of the raise statements are lines of a check",
        RE,
        "in_the_checks = sorted(lines_ever_set(timeline.calls, session_id, program) & check_lines())",
        "in_the_checks = sorted(lines_ever_set(timeline.calls, session_id, program) & set(raise_lines().values()))",
    ),
    (
        "a check ends on the line of its def",
        RE,
        "for line in range(function.lineno, (function.end_lineno or function.lineno) + 1))",
        "for line in range(function.lineno, function.lineno + 1))",
    ),
    (
        "a line breakpoint that was removed again was never set",
        B,
        '            lines.update(_inventory(call.data.get("breakpoints")).get(real, []))\n',
        '            lines = set(_inventory(call.data.get("breakpoints")).get(real, []))\n',
    ),
    (
        "a line breakpoint given at the launch was never set",
        B,
        'if call.ok and call.session_id == session_id and call.tool in ("create_session", "add_breakpoints", "remove_breakpoints"):\n            lines.update',
        'if call.ok and call.session_id == session_id and call.tool in ("add_breakpoints", "remove_breakpoints"):\n            lines.update',
    ),
    (
        "the line breakpoints of another session count",
        B,
        'if call.ok and call.session_id == session_id and call.tool in ("create_session", "add_breakpoints", "remove_breakpoints"):\n            lines.update',
        'if call.ok and call.tool in ("create_session", "add_breakpoints", "remove_breakpoints"):\n            lines.update',
    ),
    (
        "the values count anywhere in the function",
        RE,
        "at_the_raise = Place(program, line=raise_lines()[function], function=function)",
        "at_the_raise = Place(program, function=function)",
    ),
    # inventory-and-goto
    ("unverified breakpoints count", IG, 'result.get("verified") is True and ', ""),
    ("one file with a breakpoint is enough", IG, "                both <= verified,", "                bool(both & verified),"),
    (
        "a listing with one file is enough",
        IG,
        "any(all(_listed(call).get(file) == lines for file, lines in wanted.items()) for call in listings),",
        "bool(listings),",
    ),
    (
        "the two lists may come from two listings",
        IG,
        "any(all(_listed(call).get(file) == lines for file, lines in wanted.items()) for call in listings),",
        "all(any(_listed(call).get(file) == lines for call in listings) for file, lines in wanted.items()),",
    ),
    (
        "a listing with more lines than the prompt asks for has both lists",
        IG,
        "any(all(_listed(call).get(file) == lines for file, lines in wanted.items()) for call in listings),",
        "any(all(set(lines) <= set(_listed(call).get(file, [])) for file, lines in wanted.items()) for call in listings),",
    ),
    (
        "a jump made after the program ran on counts",
        IG,
        "in_time = [(position, call) for position, call in jumps if position < left]",
        "in_time = jumps",
    ),
    (
        "a jump counts as running on",
        IG,
        "left = next((position for position, call in own if call.tool in RESUME_TOOLS), len(calls))",
        'left = next((position for position, call in own if call.tool in RESUME_TOOLS or call.tool == "goto"), len(calls))',
    ),
    (
        "a continue before the jump is not running on",
        IG,
        "left = next((position for position, call in own if call.tool in RESUME_TOOLS), len(calls))",
        'left = next((position for position, call in own if call.tool in RESUME_TOOLS - {"continue_execution"}), len(calls))',
    ),
    (
        "a step that the debugger refused counts as running on",
        IG,
        "left = next((position for position, call in own if call.tool in RESUME_TOOLS), len(calls))",
        "left = next((p for p, call in enumerate(calls) if p > arrival.reported_at and call.session_id == session_id and call.tool in RESUME_TOOLS), len(calls))",
    ),
    ("the first jump decides, not the last", IG, "    position, last = in_time[-1]\n", "    position, last = in_time[0]\n"),
    (
        "any jump to the line decides, whatever came after it",
        IG,
        '    if last.arguments.get("target_id") in _offered(calls, session_id, stamp, position):\n        return position,',
        '    if any(call.arguments.get("target_id") in _offered(calls, session_id, stamp, earlier) for earlier, call in in_time):\n        return position,',
    ),
    (
        "a goto to any target",
        IG,
        '    if last.arguments.get("target_id") in _offered(calls, session_id, stamp, position):\n        return position,',
        "    if True:\n        return position,",
    ),
    (
        "targets that were given after the goto count",
        IG,
        '    if last.arguments.get("target_id") in _offered(calls, session_id, stamp, position):\n        return position,',
        '    if last.arguments.get("target_id") in _offered(calls, session_id, stamp, len(calls)):\n        return position,',
    ),
    ("a goto before the first stop on the line changes nothing", IG, "    if arrival is None or moved:\n", "    if arrival is None:\n"),
    (
        "only a stop that a goto made is a second arrival",
        IG,
        "    if arrival is None or moved:\n",
        '    if arrival is None or arrival.reason == "goto":\n',
    ),
    (
        "the goto of another session before the first stop on the line counts",
        IG,
        'moved = arrival is not None and any(call.ok and call.session_id == session_id and call.tool == "goto" for call in calls[: arrival.reported_at])',
        'moved = arrival is not None and any(call.ok and call.tool == "goto" for call in calls[: arrival.reported_at])',
    ),
    (
        "the first stop anywhere is the arrival",
        IG,
        "arrival = next((stop for stop in stops if before_the_fee.holds(stop)), None)",
        "arrival = next(iter(stops), None)",
    ),
    (
        "the goto of another session counts",
        IG,
        "if position > arrival.reported_at and call.ok and call.session_id == session_id]",
        "if position > arrival.reported_at and call.ok]",
    ),
    (
        "the targets of another session count",
        IG,
        'if call.ok and call.session_id == session_id and call.tool == "goto_targets" and in_the_program:',
        'if call.ok and call.tool == "goto_targets" and in_the_program:',
    ),
    (
        "targets of any line",
        IG,
        'if isinstance(target, dict) and target.get("line") == line and isinstance(target.get("id"), int):',
        'if isinstance(target, dict) and isinstance(target.get("id"), int):',
    ),
    (
        "targets of any file",
        IG,
        'in_the_program = file in (None, "") or (isinstance(file, str) and os.path.basename(file) == PROGRAM)',
        "in_the_program = True",
    ),
    (
        "an empty file is not the program",
        IG,
        'in_the_program = file in (None, "") or (isinstance(file, str) and os.path.basename(file) == PROGRAM)',
        "in_the_program = file is None or (isinstance(file, str) and os.path.basename(file) == PROGRAM)",
    ),
    (
        "a failed goto counts",
        IG,
        "if position > arrival.reported_at and call.ok and call.session_id == session_id]",
        "if position > arrival.reported_at and call.session_id == session_id]",
    ),
    (
        "where the jump landed is not checked",
        IG,
        "if jump is not None and landed and not (landed[0].line == stamp and same_file(program, landed[0].file)):",
        "if False:",
    ),
    (
        "receipt read before the jump counts",
        IG,
        "later = [stop for stop in stops if jump is not None and stop.reported_at > jump]",
        "later = [stop for stop in stops if jump is not None]",
    ),
    (
        "the receipt on any line",
        IG,
        '    receipt = Variable("receipt", Place(program, line=done))\n    both',
        '    receipt = Variable("receipt", Place(program))\n    both',
    ),
    ("the amount in any function", IG, 'Variable("amount", Place(helper, line=mix, function="stamp")),', 'Variable("amount", Place(program)),'),
    # mystery-value
    ("any reported value of the variable will do", MV, "any(observed_matches(last, text) for text in reported),", "bool(reported),"),
    ("a pause anywhere in the file", MV, "    inside = Place(str(directory / PROGRAM), function=FUNCTION)", "    inside = Place(str(directory / PROGRAM))"),
    (
        "only the plain evaluation counts, not a watch",
        MV,
        "evidence = AnyOf((Variable(VARIABLE, inside), Watch(VARIABLE, inside)))",
        "evidence = AnyOf((Variable(VARIABLE, inside),))",
    ),
    ("only a watch counts", MV, "evidence = AnyOf((Variable(VARIABLE, inside), Watch(VARIABLE, inside)))", "evidence = AnyOf((Watch(VARIABLE, inside),))"),
    # the launch of mystery-value
    ("any launch will do", MV, "any(_is_shorthand(launch) for launch in launches),", "True,"),
    (
        "an empty test_file will do",
        MV,
        "return isinstance(test_file, str) and bool(test_file.strip()) and all(",
        "return isinstance(test_file, str) and all(",
    ),
    (
        "test_file beside module or script will do",
        MV,
        " and all(launch.get(name) is None for name in OTHER_ROADS)\n\n\ndef _launch_text",
        "\n\n\ndef _launch_text",
    ),
    ("test_file beside script will do", MV, 'OTHER_ROADS = ("module", "script")', 'OTHER_ROADS = ("module",)'),
    ("test_file beside module will do", MV, 'OTHER_ROADS = ("module", "script")', 'OTHER_ROADS = ("script",)'),
    ("test_file of any session", MV, "call.ok and session_id in (None, call.session_id)]", "call.ok]"),
    ("a failed create_session counts", MV, 'call.tool == "create_session" and call.ok and session_id', 'call.tool == "create_session" and session_id'),
    # the pass rule
    ("the old threshold", S, "PASSING_CORRECTNESS = 1.0", "PASSING_CORRECTNESS = 0.75"),
    ("a threshold of 0.9", S, "PASSING_CORRECTNESS = 1.0", "PASSING_CORRECTNESS = 0.9"),
    (
        "the mechanic does not decide",
        S,
        "return self.correctness >= PASSING_CORRECTNESS and self.mechanic >= PASSING_MECHANIC",
        "return self.correctness >= PASSING_CORRECTNESS",
    ),
    # values that the agent assigned
    ("an assigned variable still counts", E, "            if stop.written_by(position) & own:\n                continue\n", ""),
    (
        "an assigned owner still counts",
        E,
        '    return {first, *(f".{attribute}" for attribute in attributes)}',
        '    return {f".{attribute}" for attribute in attributes} or {first}',
    ),
    ("an assigned attribute still counts", E, '    return {first, *(f".{attribute}" for attribute in attributes)}', "    return {first}"),
    (
        "a local with the name of an attribute makes the attribute the agent's own",
        E,
        '    return {first, *(f".{attribute}" for attribute in attributes)}',
        '    return {first, *attributes, *(f".{attribute}" for attribute in attributes)}',
    ),
    (
        "an attribute with the name of a local makes the local the agent's own",
        E,
        '    return {first, *(f".{attribute}" for attribute in attributes)}',
        '    return {first, f".{first}", *(f".{attribute}" for attribute in attributes)}',
    ),
    ("a watch on an assigned name counts at the stop", E, "if not names & stop.written_by(stop.reported_at):", "if True:"),
    ("a watch on an assigned name counts from evaluate_watches", E, " and not names & stop.written_by(position):", ":"),
    ("the assigning call itself is before the assignment", T, "if index <= position", "if index < position"),
    ("an assignment counts whenever it was made", T, "if index <= position", "if True"),
    (
        "a failed expression assigned nothing",
        T,
        '    if call.tool == "evaluate_expression":\n        return assigned_names(arguments.get("expression"))\n',
        '    if call.tool == "evaluate_expression":\n        return assigned_names(arguments.get("expression")) if call.ok else set()\n',
    ),
    (
        "a failed set_variable assigned",
        T,
        '({name, f".{name}"} if call.ok and isinstance(name, str) else set())',
        '({name, f".{name}"} if isinstance(name, str) else set())',
    ),
    ("set_variable in an object leaves a local of that name", T, '({name, f".{name}"} if call.ok', '({f".{name}"} if call.ok'),
    ("set_variable of a local leaves an attribute of that name", T, '({name, f".{name}"} if call.ok', "({name} if call.ok"),
    ("set_variable assigns nothing", T, 'if call.tool == "set_variable":', 'if call.tool == "set_variable_":'),
    ("a watch assigns nothing", T, 'if call.tool == "add_watch":', 'if call.tool == "add_watch_":'),
    (
        "a condition assigns nothing",
        T,
        'for argument in ("conditions", "hit_conditions", "log_messages"):',
        'for argument in ("hit_conditions", "log_messages"):',
    ),
    (
        "a hit condition assigns nothing",
        T,
        'for argument in ("conditions", "hit_conditions", "log_messages"):',
        'for argument in ("conditions", "log_messages"):',
    ),
    (
        "a log message assigns nothing",
        T,
        'for argument in ("conditions", "hit_conditions", "log_messages"):',
        'for argument in ("conditions", "hit_conditions"):',
    ),
    ("a log message is read as an expression", T, 'template=argument == "log_messages"', "template=False"),
    ("the assignments of every session", T, "writes.setdefault(session_id, []).extend", 'writes.setdefault("all", []).extend'),
    (
        "del assigns nothing",
        V,
        "        if isinstance(node.ctx, (ast.Store, ast.Del)) and id(node) not in self._inside:\n            self.names.add(node.id)",
        "        if isinstance(node.ctx, ast.Store) and id(node) not in self._inside:\n            self.names.add(node.id)",
    ),
    ("a store to an attribute assigns nothing", V, '        if isinstance(node.ctx, (ast.Store, ast.Del)):\n            self.names.add(f".{node.attr}")\n', ""),
    ("a store to an attribute assigns the local of that name", V, '            self.names.add(f".{node.attr}")\n', "            self.names.add(node.attr)\n"),
    (
        "a watch reads no attributes",
        V,
        'if isinstance(node, ast.Name)} | {f".{node.attr}" for node in ast.walk(tree) if isinstance(node, ast.Attribute)}',
        "if isinstance(node, ast.Name)}",
    ),
    (
        "a watch reads an attribute as a local of that name",
        V,
        'if isinstance(node, ast.Name)} | {f".{node.attr}" for node in ast.walk(tree) if isinstance(node, ast.Attribute)}',
        "if isinstance(node, ast.Name)} | {node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute)}",
    ),
    ("the variable of a comprehension is an assignment", V, "(ast.Store, ast.Del)) and id(node) not in self._inside:", "(ast.Store, ast.Del)):"),
    (
        "an assignment in the source of a comprehension is none",
        V,
        "self._inside.update(id(name) for name in _loop_variables(node.target))",
        "self._inside.update(id(name) for name in ast.walk(node) if isinstance(name, ast.Name))",
    ),
    (
        "an attribute as the variable of a comprehension assigns nothing",
        V,
        "        self._inside.update(id(name) for name in _loop_variables(node.target))\n        self.generic_visit(node)\n",
        "        self._inside.update(id(name) for name in _loop_variables(node.target))\n        self.visit(node.iter)\n        for condition in node.ifs:\n            self.visit(condition)\n",
    ),
    # the elements of a tuple or a list
    ("a comma inside a bracket ends an element", V, 'elif character == "," and depth == 0:', 'elif character == ",":'),
    ("a comma inside a string ends an element", V, '        elif character in "\'\\"":\n            quote = character\n', ""),
    ("a text whose bracket does not close has elements", V, "    return None if quote or depth else commas", "    return commas"),
    (
        "a text that only begins like a tuple has elements",
        V,
        'if len(text) < 2 or (text[0], text[-1]) not in (("(", ")"), ("[", "]")):',
        'if len(text) < 2 or text[0] not in "([":',
    ),
    (
        "an object in a tuple takes the other elements with it",
        E,
        "    values = elements_of(result)\n",
        "    values = elements_of(result) if result.count('(') == 1 and '<' not in result else None\n",
    ),
    (
        "an element is read from another place than its own",
        E,
        "    for element, value in zip(node.elts, values, strict=True):",
        "    for element, value in zip(node.elts, reversed(values), strict=True):",
    ),
    # the Locals scope of a frame
    (
        "only the scopes listed at this stop count",
        E,
        '    for _, call in stop.scopes:\n        if call.arguments.get("frame_id") != stop.frame_id:',
        '    for _, call in stop.calls:\n        if call.tool != "get_scopes" or call.arguments.get("frame_id") != stop.frame_id:',
    ),
    (
        "the scopes of any frame count",
        E,
        '        if call.arguments.get("frame_id") != stop.frame_id:\n            continue\n        for scope in _body_list(call, "scopes"):',
        '        for scope in _body_list(call, "scopes"):',
    ),
    (
        "the Globals scope counts",
        E,
        'if scope.get("name") == "Locals" and isinstance(scope.get("variablesReference"), int):',
        'if isinstance(scope.get("variablesReference"), int):',
    ),
    # conditional-and-watch: the way to the stop
    ("pauses in the loop before the stop are ignored", CW, " and not earlier and not later,", " and not later,"),
    ("stops left uncollected after the stop are ignored", CW, " and not earlier and not later,", " and not earlier,"),
    (
        "every uncollected stop counts as one before the stop",
        CW,
        "before = sum(1 for unseen in left if unseen.left_at < target.reported_at)",
        "before = len(left)",
    ),
    (
        "a first stop on the line of the for is never allowed",
        CW,
        "if earlier and earlier[0].line == head and not _chooses(",
        "if earlier and earlier[0].line == -1 and not _chooses(",
    ),
    (
        "every stop on the line of the for is allowed",
        CW,
        "            del earlier[0]\n",
        "            earlier = [stop for stop in earlier if stop.line != head]\n",
    ),
    (
        "a stop on the line of the for is allowed whatever its breakpoint",
        CW,
        " and not _chooses(options_at(_breakpoints_before(timeline, earlier[0]), self.program, head)):",
        ":",
    ),
    ("a hit count on the line of the for does not choose the time", CW, 'for option in ("condition", "hit_condition"))', 'for option in ("condition",))'),
    ("a condition on the line of the for does not choose the time", CW, 'for option in ("condition", "hit_condition"))', 'for option in ("hit_condition",))'),
    (
        "the breakpoints are read as they stand at the end of the run",
        CW,
        "    return breakpoint_state(timeline.calls, stop.session_id, position)\n",
        "    return breakpoint_state(timeline.calls, stop.session_id, len(timeline.calls))\n",
    ),
    (
        "the first pause of a session is never known",
        CW,
        "            created is not None and options_at(breakpoint_state(",
        "            created is None and options_at(breakpoint_state(",
    ),
    ("the first pause of a session is always known", CW, "and not (unseen.first and first_is_on_the_start_line)]", "and not unseen.first]"),
    ("uncollected stops of every session count", CW, "if unseen.session_id == session_id and not (unseen.first", "if not (unseen.first"),
    ("stops in the loop after the stop count as stops before it", CW, "            and stop.reported_at < target.reported_at\n", ""),
    ("a stop in another file is a stop in the loop", CW, "            and same_file(self.program, stop.file)\n", ""),
    # conditional-and-watch: the condition, and the inputs
    ("a hit count beside a condition is accepted", CW, '        if options.get("hit_condition", "").strip():\n', "        if False:\n"),
    (
        "a seed keeps answers that another iteration has too",
        CW,
        "        if not any(answers_at(readings, start, index) == answers_at(readings, start, target) for index in range(READINGS) if index != target):\n",
        "        if True:\n",
    ),
    (
        "every seed takes a second draw",
        CW,
        "    generator = random.Random(seed)\n    while True:\n",
        "    generator = random.Random(seed)\n    generator.random()\n    while True:\n",
    ),
    # stops that were not collected
    (
        "a resume after a jump leaves a stop uncollected",
        T,
        "        if jump:\n            self._after_jump.add(session_id)\n",
        "        if False:\n            self._after_jump.add(session_id)\n",
    ),
    (
        "a resume that the server refused leaves a stop uncollected",
        T,
        '        if not call.ok or call.tool == "create_session":\n',
        '        if call.tool == "create_session":\n',
    ),
    # what a call assigns
    ("the value of set_variable assigns nothing", T, 'assigned_names(arguments.get("value")) | (', "("),
    (
        "what the body of a lambda assigns counts in the frame",
        V,
        "    def visit_Lambda(self, node: ast.Lambda) -> None:\n        self.visit(node.args)",
        "    def visit_Lambda(self, node: ast.Lambda) -> None:\n        self.generic_visit(node)",
    ),
    (
        "a capture of a case pattern assigns nothing",
        V,
        "    def visit_MatchAs(self, node: ast.MatchAs) -> None:\n        if node.name is not None:\n            self.names.add(node.name)\n",
        "    def visit_MatchAs(self, node: ast.MatchAs) -> None:\n",
    ),
    ("an import assigns nothing", V, '        if node.name != "*":\n', '        if node.name == "never":\n'),
    (
        "a def assigns nothing",
        V,
        "    def visit_FunctionDef(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:\n        self.names.add(node.name)\n",
        "    def visit_FunctionDef(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:\n",
    ),
    (
        "a class statement assigns nothing",
        V,
        "    def visit_ClassDef(self, node: ast.ClassDef) -> None:\n        self.names.add(node.name)\n",
        "    def visit_ClassDef(self, node: ast.ClassDef) -> None:\n",
    ),
    (
        "except ... as assigns nothing",
        V,
        "    def visit_ExceptHandler(self, node: ast.ExceptHandler) -> None:\n        if node.name is not None:\n            self.names.add(node.name)\n",
        "    def visit_ExceptHandler(self, node: ast.ExceptHandler) -> None:\n",
    ),
    (
        "an annotation without a value assigns",
        V,
        "        if node.value is not None:\n            self.generic_visit(node)\n",
        "        if True:\n            self.generic_visit(node)\n",
    ),
    (
        "what an annotated target is made of is not read",
        V,
        "        for part in (*ast.iter_child_nodes(node.target), node.annotation):\n",
        "        for part in (node.annotation,):\n",
    ),
    # what is read, and under which key
    ("a tuple with a starred element is read", E, " or any(isinstance(element, ast.Starred) for element in node.elts)", ""),
    (
        "the id of the stopped frame is no reference to its locals",
        E,
        "references: set[int] = {stop.frame_id} if isinstance(stop.frame_id, int) else set()",
        "references: set[int] = set()",
    ),
    (
        "text that Python cannot build as a literal is an error",
        V,
        "UNREADABLE = (ValueError, SyntaxError, TypeError, ",
        "UNREADABLE = (ValueError, SyntaxError, ",
    ),
    (
        "the key of a breakpoint option has to be decimal digits",
        B,
        "        return int(str(key))\n",
        "        return int(str(key)) if str(key).isdecimal() else None\n",
    ),
]

# The tests of the scoring rules.  Those of them that start the real server
# are skipped here: the copy is given no Python that could run it.
TESTS = [
    "tests/test_evidence.py",
    "tests/test_values.py",
    "tests/test_trace.py",
    "tests/test_breakpoints.py",
    "tests/test_score.py",
    "tests/test_conditional_and_watch.py",
    "tests/test_inspect_and_mutate.py",
    "tests/test_step_in_cross_file.py",
    "tests/test_raised_exception.py",
    "tests/test_inventory_and_goto.py",
    "tests/test_mystery_value.py",
]


def run_tests(root: Path) -> subprocess.CompletedProcess[str]:
    environment = {**os.environ, "PY_DEBUG_MCP_PYTHON": str(root / "no-such-python")}
    # With CI set, a missing server Python is a failure and not a skip.
    environment.pop("CI", None)
    return subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-x", "-p", "no:cacheprovider", *TESTS], cwd=root, capture_output=True, text=True, env=environment, check=False
    )


def first_failure(result: subprocess.CompletedProcess[str]) -> str:
    failed = [line.split("::", 1)[-1] for line in result.stdout.splitlines() if line.startswith("FAILED")]
    return failed[0][:100] if failed else (result.stdout.strip().splitlines() or ["no output"])[-1][:100]


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="mutation-check-") as directory:
        root = Path(directory)
        for name in ("debug_evals", "tests"):
            shutil.copytree(EVALS / name, root / name, ignore=shutil.ignore_patterns("__pycache__"))
        shutil.copy(EVALS / "pyproject.toml", root)

        unchanged = run_tests(root)
        if unchanged.returncode != 0:
            print(f"the tests fail before any change: {first_failure(unchanged)}")
            return 1

        missed: list[str] = []
        for name, file, rule, wrong_rule in MUTATIONS:
            path = root / file
            original = path.read_text(encoding="utf-8")
            if original.count(rule) != 1:
                print(f"NOT FOUND  {name}: the text of the rule is in {file} {original.count(rule)} times")
                missed.append(name)
                continue
            path.write_text(original.replace(rule, wrong_rule), encoding="utf-8")
            try:
                result = run_tests(root)
            finally:
                path.write_text(original, encoding="utf-8")
            if result.returncode == 0:
                print(f"MISSED     {name}")
                missed.append(name)
            else:
                print(f"noticed    {name}: {first_failure(result)}")

    print(f"\n{len(MUTATIONS) - len(missed)} of {len(MUTATIONS)} wrong rules are noticed by the tests.")
    for name in missed:
        print(f"  not noticed: {name}")
    return 1 if missed else 0


if __name__ == "__main__":
    sys.exit(main())
