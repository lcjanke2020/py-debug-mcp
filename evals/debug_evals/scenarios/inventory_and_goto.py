"""Scenario: set breakpoints in two files, list them, and jump over a line with `goto`."""

import os
import random
from typing import Any, TYPE_CHECKING

from debug_evals.markers import resolve_markers
from debug_evals.scenarios.base import AT_A_REPORTED_STOP, FIXTURES, HOW_TO_READ, Instance, ONE_START, Scenario, listing
from debug_evals.scoring.evidence import BreakpointLines, Place, Variable
from debug_evals.scoring.score import Answer, Check, best_session
from debug_evals.scoring.trace import RESUME_TOOLS
from debug_evals.scoring.values import is_error_text, same_file


if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from debug_evals.scoring.trace import Stop, Timeline, ToolCall

NAME = "inventory-and-goto"
FIXTURE = "inventory_and_goto"
PROGRAM = "app.py"
HELPER = "ledger.py"

# As in the fixture.  A test runs the fixture and compares.
MODULUS = 9973

ENTRIES = 6

PROMPT = """\
The program below has two files. `{program}` settles a ledger, and takes a fee on line {fee}. Make the program skip that line with the debugger, and report what it computes without the fee. On the way, set breakpoints in both files and list them.

1. Start a debug session with `create_session` and exactly these arguments:
   - `script`: "{program}"
   - `cwd`: "{cwd}"
   - `runner`: []
   - `breakpoint_lines`: [{fee}]

   Give no other argument. The default `python_executable` is the right interpreter here.
2. The program stops on line {fee} of `{program}`, before the fee is taken. Add two breakpoints: one on line {done} of `{program}`, and one on line {mix} of `{helper}`.
3. Call `list_breakpoints`, and take two values from its answer:
   - `app_breakpoints`: the lines that have a breakpoint in `{program}`;
   - `ledger_breakpoints`: the lines that have a breakpoint in `{helper}`.
4. Jump over line {fee} with `goto_targets` and `goto`, so that the program goes on from line {stamp} of `{program}` and line {fee} never runs. Then resume the program.
5. The program stops on line {mix} of `{helper}`. Read `amount` there: the value of the parameter `amount` of `stamp`. Resume the program.
6. The program stops on line {done} of `{program}`. Read `receipt` there: the value of the local variable `receipt`.
7. Call `submit_result` with the four values.

{how_to_read}

{at_a_reported_stop}

{one_start}

{listing}
"""  # noqa: E501


def _draw(seed: int) -> list[int]:
    generator = random.Random(seed)
    return [generator.randrange(10, 100) for _ in range(ENTRIES)]


def inputs(seed: int) -> dict[str, object]:
    return {"entries": _draw(seed)}


def state(entries: list[int]) -> dict[str, int]:
    """Return what `settle` computes: as the program runs, and with the line of the fee skipped."""
    balance = sum(entry * position for position, entry in enumerate(entries, start=1))
    fee = balance % 37 + 5
    return {
        "balance": balance,
        "fee": fee,
        "receipt": ((balance - fee) * 31 + len(entries)) % MODULUS,
        "receipt_without_the_fee": (balance * 31 + len(entries)) % MODULUS,
    }


def instance(seed: int, directory: Path) -> Instance:
    values = state(_draw(seed))
    lines = resolve_markers(FIXTURES / FIXTURE / PROGRAM, ["FEE", "STAMP", "DONE"])
    mix = resolve_markers(FIXTURES / FIXTURE / HELPER, ["MIX"])["MIX"]
    program, helper = str(directory / PROGRAM), str(directory / HELPER)
    return Instance(
        prompt=PROMPT.format(
            program=PROGRAM,
            helper=HELPER,
            cwd=directory,
            fee=lines["FEE"],
            stamp=lines["STAMP"],
            done=lines["DONE"],
            mix=mix,
            how_to_read=HOW_TO_READ,
            at_a_reported_stop=AT_A_REPORTED_STOP,
            one_start=ONE_START,
            listing=listing(FIXTURE, [PROGRAM, HELPER]),
        ),
        answers=(
            Answer(
                "app_breakpoints",
                "integers",
                f"Lines with a breakpoint in `{PROGRAM}`, from the answer of `list_breakpoints`.",
                [lines["FEE"], lines["DONE"]],
                BreakpointLines(program),
                any_order=True,
            ),
            Answer(
                "ledger_breakpoints",
                "integers",
                f"Lines with a breakpoint in `{HELPER}`, from the answer of `list_breakpoints`.",
                [mix],
                BreakpointLines(helper),
                any_order=True,
            ),
            Answer(
                "amount",
                "integer",
                f"Value of the parameter `amount` at the stop on line {mix} of `{HELPER}`, after the jump.",
                values["balance"],
                Variable("amount", Place(helper, line=mix, function="stamp")),
            ),
            Answer(
                "receipt",
                "integer",
                f"Value of `receipt` at the stop on line {lines['DONE']} of `{PROGRAM}`, after the jump.",
                values["receipt_without_the_fee"],
                Variable("receipt", Place(program, line=lines["DONE"])),
            ),
        ),
        mechanic=_mechanic(program, helper, lines["FEE"], lines["STAMP"], lines["DONE"], mix),
    )


def _verified_files(calls: list[ToolCall], session_id: str | None) -> set[str]:
    """Return the real paths of the files in which the debugger verified a breakpoint of the session."""
    files: set[str] = set()
    for call in calls:
        if not call.ok or call.session_id != session_id or call.tool not in ("create_session", "add_breakpoints"):
            continue
        results = call.data.get("results")
        for result in results if isinstance(results, list) else []:
            if isinstance(result, dict) and result.get("verified") is True and isinstance(result.get("file"), str):
                files.add(os.path.realpath(result["file"]))
    return files


def _listed(call: ToolCall) -> dict[str, list[int]]:
    """Return what a `list_breakpoints` answer has: for each file, by its real path, the lines in their order."""
    inventory = call.data.get("breakpoints")
    if not isinstance(inventory, dict):
        return {}
    return {
        os.path.realpath(file): sorted(line for line in lines if isinstance(line, int))
        for file, lines in inventory.items()
        if isinstance(file, str) and isinstance(lines, list)
    }


def _targets(call: ToolCall, line: int) -> set[int]:
    """Return the ids of the targets that a `goto_targets` answer has for *line*."""
    body = call.data.get("body")
    targets: Any = body.get("targets") if isinstance(body, dict) else None
    found: set[int] = set()
    for target in targets if isinstance(targets, list) else []:
        if isinstance(target, dict) and target.get("line") == line and isinstance(target.get("id"), int):
            found.add(target["id"])
    return found


def _offered(calls: list[ToolCall], session_id: str | None, line: int, before: int) -> set[int]:
    """Return the ids of the targets that `goto_targets` had given for *line* of the program before the call at position *before*."""
    offered: set[int] = set()
    for call in calls[:before]:
        file = call.arguments.get("file")
        # To the server, no file and an empty one are both the first file of the session.
        in_the_program = file in (None, "") or (isinstance(file, str) and os.path.basename(file) == PROGRAM)
        if call.ok and call.session_id == session_id and call.tool == "goto_targets" and in_the_program:
            offered |= _targets(call, line)
    return offered


def _jump(calls: list[ToolCall], session_id: str | None, arrival: Stop | None, fee: int, stamp: int) -> tuple[int | None, str]:
    """Return the position of the `goto` that took the program over the fee, and what to say about it.

    *arrival* is the first stop on the line of the fee.  The program runs
    that line once, so the fee is not taken then, unless a `goto` came
    before: after a jump back the program can be on the line a second
    time.  From that stop on, only a `goto` moves the program without
    running a line.  So what counts is where the last
    `goto` had put the program when it was first resumed or stepped: on
    the line after the fee, or somewhere else.  The server takes a `goto`
    wherever the program is paused, so one that comes after that resume or
    step shows nothing: the fee may be taken by then, whether or not the
    agent collected the new pause.
    """
    moved = arrival is not None and any(call.ok and call.session_id == session_id and call.tool == "goto" for call in calls[: arrival.reported_at])
    if arrival is None or moved:
        return None, f"the program did not stop on line {fee}" if arrival is None else f"`goto` was called before the program first stopped on line {fee}"
    own = [(position, call) for position, call in enumerate(calls) if position > arrival.reported_at and call.ok and call.session_id == session_id]
    left = next((position for position, call in own if call.tool in RESUME_TOOLS), len(calls))
    jumps = [(position, call) for position, call in own if call.tool == "goto"]
    in_time = [(position, call) for position, call in jumps if position < left]
    if not jumps:
        offered = _offered(calls, session_id, stamp, len(calls))
        return None, "no `goto` call" if offered else f"no `goto_targets` call that gave a target for line {stamp}, and no `goto` call"
    if not in_time:
        return None, f"the program had run on from the stop on line {fee} when `goto` was called"
    position, last = in_time[-1]
    if last.arguments.get("target_id") in _offered(calls, session_id, stamp, position):
        return position, f"`goto` to target {last.arguments.get('target_id')}"
    if any(call.arguments.get("target_id") in _offered(calls, session_id, stamp, earlier) for earlier, call in in_time):
        return None, f"after the `goto` to line {stamp} another `goto` moved the program before it ran on"
    return None, f"`goto` was called {len(in_time)} times before the program ran on, never with a target that `goto_targets` had given for line {stamp}"


def _mechanic(program: str, helper: str, fee: int, stamp: int, done: int, mix: int) -> Callable[[Timeline], list[Check]]:
    """Return the mechanic checks: breakpoints in both files, the listing, the jump, and the value read after it."""
    before_the_fee = Place(program, line=fee)
    receipt = Variable("receipt", Place(program, line=done))
    both = {os.path.realpath(program), os.path.realpath(helper)}
    # What the listing has once the breakpoints of the prompt are set.  The
    # prompt asks for both lists from one answer.
    wanted = {os.path.realpath(program): sorted([fee, done]), os.path.realpath(helper): [mix]}

    def checks_of(timeline: Timeline, session_id: str | None) -> list[Check]:
        calls = timeline.calls
        verified = _verified_files(calls, session_id)
        listings = [call for call in calls if call.tool == "list_breakpoints" and call.ok and call.session_id == session_id]
        stops = timeline.stops_of(session_id)
        arrival = next((stop for stop in stops if before_the_fee.holds(stop)), None)
        jump, jump_detail = _jump(calls, session_id, arrival, fee, stamp)
        # A stop that the jump itself led to says where the program went.  An
        # agent may also resume at once, and then no stop reports the jump.
        landed = [stop for stop in stops if jump is not None and stop.resumed_at == jump]
        if jump is not None and landed and not (landed[0].line == stamp and same_file(program, landed[0].file)):
            jump, jump_detail = None, f"after the `goto` the program was on line {landed[0].line}, not on line {stamp}"
        later = [stop for stop in stops if jump is not None and stop.reported_at > jump]
        reported = [text for stop in later for text in receipt.reported_at(stop) if not is_error_text(text)]
        return [
            Check(
                f"the debugger verified a breakpoint in `{PROGRAM}` and one in `{HELPER}`",
                both <= verified,
                f"files with a verified breakpoint: {sorted(os.path.basename(file) for file in verified)}",
            ),
            Check(
                f"one `list_breakpoints` answer has the lines {fee} and {done} of `{PROGRAM}` and the line {mix} of `{HELPER}`",
                any(all(_listed(call).get(file) == lines for file, lines in wanted.items()) for call in listings),
                f"`list_breakpoints` calls: {len(listings)}",
            ),
            Check(
                f"when the program ran on from its stop on line {fee}, `goto` had put it on a target that `goto_targets` gave for line {stamp} of `{PROGRAM}`",
                jump is not None,
                jump_detail,
            ),
            Check(
                f"`receipt` was read at a stop on line {done} after the jump",
                bool(reported),
                f"reported for `receipt`: {reported}" if reported else f"stops after the jump: {len(later)}; nothing reported for `receipt` on line {done}",
            ),
        ]

    return lambda timeline: best_session(timeline, lambda session_id: checks_of(timeline, session_id))


SCENARIO = Scenario(
    name=NAME,
    style="contract",
    capability="breakpoints in two files, list_breakpoints, goto_targets, goto",
    fixture=FIXTURE,
    inputs=inputs,
    instance=instance,
)
