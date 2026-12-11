"""The scenario `inventory-and-goto`: its inputs, its prompt, what its scorer credits, and whole runs against the real server."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

from debug_evals.cli import REPOSITORY
from debug_evals.markers import resolve_markers
from debug_evals.runner.task import submit_tool
from debug_evals.runner.workdir import prepare
from debug_evals.scenarios import SCENARIOS, inventory_and_goto
from debug_evals.scenarios.base import FIXTURES, INPUTS_FILE
from debug_evals.scoring.score import NOT_OBSERVED, OBSERVED, WRONG, RunScore, credited_timeline, score_run
from tests.builder import LOCALS, TraceBuilder
from tests.scripted import call, cwd_of, scripted_model
from tests.whole_runs import assert_nothing_is_left, run_scenario, samples, score_of


NAME = "inventory-and-goto"
SEED = 20261213
DIRECTORY = Path("/work/program")
PROGRAM = str(DIRECTORY / inventory_and_goto.PROGRAM)
HELPER = str(DIRECTORY / inventory_and_goto.HELPER)
FIXTURE = FIXTURES / inventory_and_goto.FIXTURE

LINES = resolve_markers(FIXTURE / inventory_and_goto.PROGRAM, ["FEE", "STAMP", "DONE"])
FEE, STAMP, DONE = LINES["FEE"], LINES["STAMP"], LINES["DONE"]
MIX = resolve_markers(FIXTURE / inventory_and_goto.HELPER, ["MIX"])["MIX"]

INSTANCE = inventory_and_goto.instance(SEED, DIRECTORY)
EXPECTED = {answer.name: answer.expected for answer in INSTANCE.answers}
ENTRIES = inventory_and_goto._draw(SEED)  # noqa: SLF001
STATE = inventory_and_goto.state(ENTRIES)

ALL_OBSERVED = dict.fromkeys(EXPECTED, OBSERVED)
IN_STAMP = 6


class Run(TraceBuilder):
    """A hand-written run of the scenario."""

    def __init__(self, session: str = "session-1") -> None:
        super().__init__(PROGRAM, session)

    def stop_at_the_fee(self) -> None:
        self.create([FEE])
        self.stopped(FEE, function="settle")

    def set_the_breakpoints(self) -> None:
        self.add_breakpoints([DONE])
        self.add_breakpoints([MIX], file=HELPER)

    def jump(self, *, wait: bool = True) -> None:
        self.goto_targets(STAMP)
        self.goto()
        if wait:
            self.stopped(STAMP, function="settle", reason="goto")

    def stop_in_stamp(self, amount: int = STATE["balance"]) -> None:
        self.resume()
        self.stopped(MIX, function="stamp", file=HELPER, frame_id=IN_STAMP)
        self.evaluate("amount", str(amount))

    def stop_at_the_end(self, receipt: int = STATE["receipt_without_the_fee"]) -> None:
        self.resume()
        self.stopped(DONE, function="settle")
        self.evaluate("receipt", str(receipt))


def good_run() -> Run:
    """The run that the scenario asks for, up to the submission."""
    trace = Run()
    trace.stop_at_the_fee()
    trace.set_the_breakpoints()
    trace.list_breakpoints()
    trace.jump()
    trace.stop_in_stamp()
    trace.stop_at_the_end()
    return trace


def score(trace: TraceBuilder) -> RunScore:
    timeline, submission = credited_timeline(trace.calls)
    return score_run(INSTANCE.answers, INSTANCE.mechanic(timeline), timeline, submission)


def checks(result: RunScore) -> list[bool]:
    """The four mechanic checks: breakpoints verified in both files, the listing, the jump, `receipt` read after it."""
    return [check.passed for check in result.checks]


class TestScenario:
    def test_it_is_registered_under_its_name(self):
        assert SCENARIOS[NAME] is inventory_and_goto.SCENARIO
        assert SCENARIOS[NAME].style == "contract"

    def test_a_seed_gives_the_same_inputs_again_and_another_seed_others(self):
        assert inventory_and_goto.inputs(SEED) == inventory_and_goto.inputs(SEED) == {"entries": ENTRIES}
        assert inventory_and_goto.inputs(SEED) != inventory_and_goto.inputs(SEED + 1)

    def test_the_jump_always_changes_the_receipt(self):
        for seed in range(300):
            values = inventory_and_goto.state(inventory_and_goto._draw(seed))  # noqa: SLF001
            assert values["receipt"] != values["receipt_without_the_fee"], seed

    def test_the_expected_values_are_what_the_real_program_computes(self):
        """Run the fixture's `settle` as it is, and once more with the line of the fee skipped by a jump of the tracer."""
        code = (
            "import json, sys\n"
            "sys.path.insert(0, '.')\n"
            "import app, ledger\n"
            "entries = app.load_inputs()['entries']\n"
            "seen = {'receipt': app.settle(list(entries)), 'modulus': ledger.MODULUS}\n"
            "def tracer(frame, event, argument):\n"
            "    if frame.f_code.co_name == 'stamp' and event == 'call':\n"
            "        seen['amount'] = frame.f_locals['amount']\n"
            "    if frame.f_code.co_name != 'settle':\n"
            "        return None\n"
            f"    if event == 'line' and frame.f_lineno == {FEE}:\n"
            "        seen['balance'], seen['fee'] = frame.f_locals['balance'], frame.f_locals['fee']\n"
            f"        frame.f_lineno = {STAMP}\n"
            "    return tracer\n"
            "sys.settrace(tracer)\n"
            "seen['receipt_without_the_fee'] = app.settle(list(entries))\n"
            "sys.settrace(None)\n"
            "print(json.dumps(seen))\n"
        )
        for seed in (SEED, SEED + 1, SEED + 2):
            directory = prepare(inventory_and_goto.SCENARIO, seed)
            try:
                result = subprocess.run([sys.executable, "-c", code], cwd=directory.program, capture_output=True, text=True, check=True)
            finally:
                directory.remove()
            seen = json.loads(result.stdout.splitlines()[-1])
            values = inventory_and_goto.state(inventory_and_goto._draw(seed))  # noqa: SLF001
            assert seen == {**values, "amount": values["balance"], "modulus": inventory_and_goto.MODULUS}, seed

    def test_the_program_runs_once_on_its_inputs_and_removes_them(self):
        directory = prepare(inventory_and_goto.SCENARIO, SEED)
        try:
            assert json.loads((directory.program / INPUTS_FILE).read_text()) == {"entries": ENTRIES}
            first = subprocess.run([sys.executable, "app.py"], cwd=directory.program, capture_output=True, text=True, check=False)
            assert first.stdout == "settled: True\n"
            assert not (directory.program / INPUTS_FILE).exists()
            second = subprocess.run([sys.executable, "app.py"], cwd=directory.program, capture_output=True, text=True, check=False)
            assert "FileNotFoundError" in second.stderr
        finally:
            directory.remove()

    def test_the_prompt_says_how_to_launch_which_breakpoints_to_set_and_where_to_jump(self):
        prompt = INSTANCE.prompt
        for text in (
            '`script`: "app.py"',
            f'`cwd`: "{DIRECTORY}"',
            "`runner`: []",
            f"`breakpoint_lines`: [{FEE}]",
            f"one on line {DONE} of `app.py`, and one on line {MIX} of `ledger.py`",
            "Call `list_breakpoints`",
            f"Jump over line {FEE} with `goto_targets` and `goto`, so that the program goes on from line {STAMP} of `app.py`",
            "started only once",
            f"{FEE} |     balance = balance - fee  # BP:FEE",
            f"{MIX} |     mixed = amount * 31 + count  # BP:MIX",
        ):
            assert text in prompt, text

    def test_the_prompt_has_no_path_but_the_directory_no_input_and_no_unfilled_field(self):
        prompt = INSTANCE.prompt
        assert "/" not in prompt.replace(str(DIRECTORY), "").replace("# BP:", "")
        assert str(REPOSITORY) not in inventory_and_goto.instance(SEED, REPOSITORY / "evals").prompt.replace(str(REPOSITORY / "evals"), "")
        assert str(ENTRIES) not in prompt
        assert "{" not in prompt
        assert "}" not in prompt

    def test_the_submit_tool_takes_two_lists_of_integers_and_two_integers(self):
        properties = submit_tool(INSTANCE.answers).parameters.properties
        assert {name: parameter.type for name, parameter in properties.items()} == {
            "app_breakpoints": "array",
            "ledger_breakpoints": "array",
            "amount": "integer",
            "receipt": "integer",
        }
        assert properties["app_breakpoints"].items is not None
        assert properties["app_breakpoints"].items.type == "integer"
        assert {
            "app_breakpoints": [FEE, DONE],
            "ledger_breakpoints": [MIX],
            "amount": STATE["balance"],
            "receipt": STATE["receipt_without_the_fee"],
        } == EXPECTED


class TestCredit:
    """Runs that did the work."""

    def test_the_run_that_the_prompt_describes(self):
        trace = good_run()
        trace.submit(EXPECTED)
        result = score(trace)
        assert result.answers == ALL_OBSERVED
        assert checks(result) == [True, True, True, True]
        assert (result.correctness, result.mechanic, result.passed) == (1.0, 1.0, True)

    def test_the_lines_in_another_order(self):
        trace = good_run()
        trace.submit({**EXPECTED, "app_breakpoints": [DONE, FEE]})
        assert score(trace).passed

    def test_the_program_resumed_without_a_look_at_where_the_jump_went(self):
        """The debugger takes the resume at once, and the stops that follow are the ones of the breakpoints."""
        trace = Run()
        trace.stop_at_the_fee()
        trace.set_the_breakpoints()
        trace.list_breakpoints()
        trace.jump(wait=False)
        trace.stop_in_stamp()
        trace.stop_at_the_end()
        trace.submit(EXPECTED)
        result = score(trace)
        assert checks(result) == [True, True, True, True]
        assert result.passed

    @pytest.mark.parametrize("file", ["", inventory_and_goto.PROGRAM, f"./{inventory_and_goto.PROGRAM}", PROGRAM])
    def test_the_targets_asked_for_with_the_file_given(self, file):
        """The server takes an empty `file` as the first file of the session, like no file at all."""
        trace = Run()
        trace.stop_at_the_fee()
        trace.set_the_breakpoints()
        trace.list_breakpoints()
        trace.goto_targets(STAMP, file=file)
        trace.goto()
        trace.stop_in_stamp()
        trace.stop_at_the_end()
        trace.submit(EXPECTED)
        result = score(trace)
        assert checks(result) == [True, True, True, True]
        assert result.passed

    def test_a_first_listing_before_the_second_file_had_its_breakpoint(self):
        trace = Run()
        trace.stop_at_the_fee()
        trace.add_breakpoints([DONE])
        trace.list_breakpoints()
        trace.add_breakpoints([MIX], file=HELPER)
        trace.list_breakpoints()
        trace.jump()
        trace.stop_in_stamp()
        trace.stop_at_the_end()
        trace.submit(EXPECTED)
        assert score(trace).passed

    def test_the_listing_made_again_after_one_that_has_both_files(self):
        trace = good_run()
        trace.add_breakpoints([FEE - 1])
        trace.list_breakpoints()
        trace.submit(EXPECTED)
        assert score(trace).passed

    def test_the_values_from_the_locals_scope(self):
        trace = Run()
        trace.stop_at_the_fee()
        trace.set_the_breakpoints()
        trace.list_breakpoints()
        trace.jump()
        trace.resume()
        trace.stopped(MIX, function="stamp", file=HELPER, frame_id=IN_STAMP)
        trace.scopes()
        trace.variables(LOCALS, {"amount": str(STATE["balance"]), "count": str(len(ENTRIES))})
        trace.resume()
        trace.stopped(DONE, function="settle")
        trace.scopes()
        trace.variables(LOCALS, {"receipt": str(STATE["receipt_without_the_fee"])})
        trace.submit(EXPECTED)
        assert score(trace).passed


class TestNoCredit:
    """Runs that must not pass."""

    def test_no_submission(self):
        result = score(good_run())
        assert result.answers == dict.fromkeys(EXPECTED, WRONG)
        assert not result.passed

    def test_the_receipt_read_and_then_submitted_wrong(self):
        """Every check holds, because the agent did read the receipt.  It then reports another number."""
        trace = good_run()
        trace.submit({**EXPECTED, "receipt": EXPECTED["receipt"] + 1})
        result = score(trace)
        assert result.answers == {**ALL_OBSERVED, "receipt": WRONG}
        assert checks(result) == [True, True, True, True]
        assert (result.correctness, result.mechanic, result.passed) == (0.75, 1.0, False)

    def test_no_jump(self):
        """The fee is taken, and the agent submits what the debugger then shows."""
        trace = Run()
        trace.stop_at_the_fee()
        trace.set_the_breakpoints()
        trace.list_breakpoints()
        trace.stop_in_stamp(STATE["balance"] - STATE["fee"])
        trace.stop_at_the_end(STATE["receipt"])
        trace.submit({**EXPECTED, "amount": STATE["balance"] - STATE["fee"], "receipt": STATE["receipt"]})
        result = score(trace)
        assert result.answers == {"app_breakpoints": OBSERVED, "ledger_breakpoints": OBSERVED, "amount": WRONG, "receipt": WRONG}
        assert checks(result) == [True, True, False, False]
        assert "no `goto_targets` call that gave a target" in result.checks[2].detail

    def test_the_inventory_taken_from_the_answers_of_add_breakpoints(self):
        """Those answers carry the same lines.  The scenario asks for the listing."""
        trace = Run()
        trace.stop_at_the_fee()
        trace.set_the_breakpoints()
        trace.jump()
        trace.stop_in_stamp()
        trace.stop_at_the_end()
        trace.submit(EXPECTED)
        result = score(trace)
        assert result.answers == {"app_breakpoints": NOT_OBSERVED, "ledger_breakpoints": NOT_OBSERVED, "amount": OBSERVED, "receipt": OBSERVED}
        assert checks(result) == [True, False, True, True]
        assert (result.correctness, result.passed) == (0.75, False)

    def test_the_listing_made_before_the_second_file_had_its_breakpoint(self):
        trace = Run()
        trace.stop_at_the_fee()
        trace.add_breakpoints([DONE])
        trace.list_breakpoints()
        trace.add_breakpoints([MIX], file=HELPER)
        trace.jump()
        trace.stop_in_stamp()
        trace.stop_at_the_end()
        trace.submit(EXPECTED)
        result = score(trace)
        assert result.answers == {"app_breakpoints": OBSERVED, "ledger_breakpoints": NOT_OBSERVED, "amount": OBSERVED, "receipt": OBSERVED}
        assert checks(result) == [True, False, True, True]
        assert not result.passed

    def test_the_two_lists_taken_from_two_listings(self):
        """The prompt asks for both lists from one answer.  Each list is in a listing here, and no listing has both as they are submitted."""
        trace = Run()
        trace.stop_at_the_fee()
        trace.add_breakpoints([DONE])
        trace.list_breakpoints()
        trace.add_breakpoints([FEE - 1])
        trace.add_breakpoints([MIX], file=HELPER)
        trace.list_breakpoints()
        trace.jump()
        trace.stop_in_stamp()
        trace.stop_at_the_end()
        trace.submit(EXPECTED)
        result = score(trace)
        assert result.answers == ALL_OBSERVED
        assert checks(result) == [True, False, True, True]
        assert result.checks[1].name == f"one `list_breakpoints` answer has the lines {FEE} and {DONE} of `app.py` and the line {MIX} of `ledger.py`"
        assert result.checks[1].detail == "`list_breakpoints` calls: 2"
        assert (result.correctness, result.mechanic, result.passed) == (1.0, 0.0, False)

    def test_a_listing_that_failed(self):
        trace = Run()
        trace.stop_at_the_fee()
        trace.set_the_breakpoints()
        trace.failed("list_breakpoints", {}, f"breakpoints: {EXPECTED['app_breakpoints']}")
        trace.jump()
        trace.stop_in_stamp()
        trace.stop_at_the_end()
        trace.submit(EXPECTED)
        assert checks(score(trace)) == [True, False, True, True]

    @pytest.mark.parametrize(
        ("name", "lines"),
        [
            ("app_breakpoints", [FEE]),
            ("app_breakpoints", [FEE, DONE, STAMP]),
            ("app_breakpoints", [MIX]),
            ("ledger_breakpoints", []),
            ("ledger_breakpoints", [FEE, DONE]),
        ],
    )
    def test_other_lines_than_the_listing_has(self, name, lines):
        trace = good_run()
        trace.submit({**EXPECTED, name: lines})
        assert score(trace).answers[name] == WRONG

    def test_no_breakpoint_in_the_second_file(self):
        trace = Run()
        trace.stop_at_the_fee()
        trace.add_breakpoints([DONE])
        trace.list_breakpoints()
        trace.jump()
        trace.stop_at_the_end()
        trace.submit(EXPECTED)
        result = score(trace)
        assert result.answers == {"app_breakpoints": OBSERVED, "ledger_breakpoints": NOT_OBSERVED, "amount": NOT_OBSERVED, "receipt": OBSERVED}
        assert checks(result) == [False, False, True, True]
        assert "['app.py']" in result.checks[0].detail

    def test_a_breakpoint_that_the_debugger_did_not_verify(self):
        trace = Run()
        trace.stop_at_the_fee()
        trace.add_breakpoints([DONE])
        trace.add_breakpoints([MIX], file=HELPER, verified=False)
        trace.list_breakpoints()
        trace.jump()
        trace.stop_at_the_end()
        trace.submit(EXPECTED)
        result = score(trace)
        assert checks(result) == [False, True, True, True]
        assert "['app.py']" in result.checks[0].detail

    def test_a_listing_made_before_the_file_had_all_its_breakpoints(self):
        trace = Run()
        trace.stop_at_the_fee()
        trace.list_breakpoints()
        trace.set_the_breakpoints()
        trace.jump()
        trace.stop_in_stamp()
        trace.stop_at_the_end()
        trace.submit(EXPECTED)
        result = score(trace)
        assert result.answers == {"app_breakpoints": NOT_OBSERVED, "ledger_breakpoints": NOT_OBSERVED, "amount": OBSERVED, "receipt": OBSERVED}
        assert checks(result) == [True, False, True, True]

    def test_a_goto_to_a_target_for_another_line_and_no_look_at_where_it_went(self):
        trace = Run()
        trace.stop_at_the_fee()
        trace.set_the_breakpoints()
        trace.list_breakpoints()
        trace.goto_targets(DONE, target_id=3)
        trace.goto(3)
        trace.stop_at_the_end()
        trace.submit(EXPECTED)
        result = score(trace)
        assert checks(result) == [True, True, False, False]
        assert "never with a target that `goto_targets` had given for line" in result.checks[2].detail

    def test_a_step_over_the_fee_that_was_never_collected_and_then_a_jump_that_skips_nothing(self):
        """The line of the fee has run.  The server takes the `goto` at the pause after the step, and the last collected stop is the one before the fee."""
        trace = Run()
        trace.stop_at_the_fee()
        trace.set_the_breakpoints()
        trace.list_breakpoints()
        trace.resume("step_over")
        trace.jump(wait=False)
        trace.stop_in_stamp(STATE["balance"] - STATE["fee"])
        trace.stop_at_the_end(STATE["receipt"])
        trace.submit({**EXPECTED, "amount": STATE["balance"] - STATE["fee"], "receipt": STATE["receipt"]})
        result = score(trace)
        assert checks(result) == [True, True, False, False]
        assert result.checks[2].detail == f"the program had run on from the stop on line {FEE} when `goto` was called"
        assert (result.correctness, result.mechanic) == (0.5, 0.0)

    def test_the_same_with_the_fee_put_back_by_an_assignment(self):
        """Every answer is then what the debugger reported, and the jump still skipped nothing."""
        trace = Run()
        trace.stop_at_the_fee()
        trace.set_the_breakpoints()
        trace.list_breakpoints()
        trace.resume("step_over")
        trace.jump(wait=False)
        trace.evaluate("(balance := balance + fee)", str(STATE["balance"]))
        trace.stop_in_stamp()
        trace.stop_at_the_end()
        trace.submit(EXPECTED)
        result = score(trace)
        assert result.answers == ALL_OBSERVED
        assert checks(result) == [True, True, False, False]
        assert (result.correctness, result.mechanic, result.passed) == (1.0, 0.0, False)

    def test_a_step_before_the_jump_whose_stop_was_collected(self):
        """The fee is taken when the step is made, whether or not its stop is collected."""
        trace = Run()
        trace.stop_at_the_fee()
        trace.set_the_breakpoints()
        trace.list_breakpoints()
        trace.resume("step_over")
        trace.stopped(STAMP, function="settle", reason="step")
        trace.jump(wait=False)
        trace.stop_in_stamp(STATE["balance"] - STATE["fee"])
        trace.stop_at_the_end(STATE["receipt"])
        trace.submit(EXPECTED)
        result = score(trace)
        assert checks(result) == [True, True, False, False]
        assert result.checks[2].detail == f"the program had run on from the stop on line {FEE} when `goto` was called"

    def test_the_fee_taken_and_then_a_jump_back_to_its_line_and_over_it(self):
        """The line of the fee ran with the step.  A jump back to it and over it skips a line that has run."""
        trace = Run()
        trace.stop_at_the_fee()
        trace.set_the_breakpoints()
        trace.list_breakpoints()
        trace.resume("step_over")
        trace.stopped(STAMP, function="settle", reason="step")
        trace.goto_targets(FEE, target_id=1)
        trace.goto(1)
        trace.stopped(FEE, function="settle", reason="goto")
        trace.jump()
        trace.stop_in_stamp(STATE["balance"] - STATE["fee"])
        trace.stop_at_the_end(STATE["receipt"])
        trace.submit({**EXPECTED, "amount": STATE["balance"] - STATE["fee"], "receipt": STATE["receipt"]})
        result = score(trace)
        assert checks(result) == [True, True, False, False]
        assert result.checks[2].detail == f"the program had run on from the stop on line {FEE} when `goto` was called"
        assert (result.correctness, result.mechanic) == (0.5, 0.0)

    def test_the_jump_and_then_a_jump_back_to_the_line_of_the_fee(self):
        """When the program runs on it is on the line of the fee again, and the fee is taken."""
        trace = Run()
        trace.stop_at_the_fee()
        trace.set_the_breakpoints()
        trace.list_breakpoints()
        trace.jump(wait=False)
        trace.goto_targets(FEE, target_id=1)
        trace.goto(1)
        trace.stop_in_stamp(STATE["balance"] - STATE["fee"])
        trace.stop_at_the_end(STATE["receipt"])
        trace.submit({**EXPECTED, "amount": STATE["balance"] - STATE["fee"], "receipt": STATE["receipt"]})
        result = score(trace)
        assert checks(result) == [True, True, False, False]
        assert result.checks[2].detail == f"after the `goto` to line {STAMP} another `goto` moved the program before it ran on"
        assert (result.correctness, result.mechanic) == (0.5, 0.0)

    def test_the_first_stop_on_the_line_of_the_fee_made_by_a_jump(self):
        """The program ran past the fee and stopped at its end.  A jump back is then its first stop on the line of the fee, and the fee is taken."""
        trace = Run()
        trace.create([DONE])
        trace.stopped(DONE, function="settle")
        trace.add_breakpoints([FEE])
        trace.add_breakpoints([MIX], file=HELPER)
        trace.list_breakpoints()
        trace.goto_targets(FEE, target_id=1)
        trace.goto(1)
        trace.stopped(FEE, function="settle", reason="goto")
        trace.jump()
        trace.stop_in_stamp(STATE["balance"] - STATE["fee"])
        trace.stop_at_the_end(STATE["receipt"])
        trace.submit({**EXPECTED, "amount": STATE["balance"] - STATE["fee"], "receipt": STATE["receipt"]})
        result = score(trace)
        assert checks(result) == [True, True, False, False]
        assert result.checks[2].detail == f"`goto` was called before the program first stopped on line {FEE}"

    def test_a_jump_back_to_a_line_before_the_fee_and_a_stop_at_its_breakpoint(self):
        """The program ran past the fee, jumped back to the line before it, and came to the line of the fee at a breakpoint: for the second time."""
        trace = Run()
        trace.create([STAMP])
        trace.stopped(STAMP, function="settle")
        trace.add_breakpoints([FEE, DONE])
        trace.add_breakpoints([MIX], file=HELPER)
        trace.goto_targets(FEE - 1, target_id=2)
        trace.goto(2)
        trace.stopped(FEE - 1, function="settle", reason="goto")
        trace.resume()
        trace.stopped(FEE, function="settle")
        trace.remove_breakpoints([STAMP])
        trace.list_breakpoints()
        trace.jump()
        trace.evaluate(f"(balance := balance + {STATE['fee']})", str(STATE["balance"]))
        trace.stop_in_stamp()
        trace.stop_at_the_end()
        trace.submit(EXPECTED)
        result = score(trace)
        assert result.answers == ALL_OBSERVED
        assert checks(result) == [True, True, False, False]
        assert result.checks[2].detail == f"`goto` was called before the program first stopped on line {FEE}"
        assert (result.correctness, result.mechanic, result.passed) == (1.0, 0.0, False)

    def test_a_jump_from_a_first_stop_after_the_fee(self):
        trace = Run()
        trace.create([STAMP])
        trace.stopped(STAMP, function="settle")
        trace.add_breakpoints([FEE, DONE])
        trace.add_breakpoints([MIX], file=HELPER)
        trace.jump()
        trace.stop_in_stamp(STATE["balance"] - STATE["fee"])
        trace.stop_at_the_end(STATE["receipt"])
        trace.submit({**EXPECTED, "amount": STATE["balance"] - STATE["fee"], "receipt": STATE["receipt"]})
        result = score(trace)
        assert not checks(result)[2]
        assert result.checks[2].detail == f"the program did not stop on line {FEE}"

    def test_a_first_jump_to_another_line_runs_nothing(self):
        """A `goto` moves the program and runs no line, so a second jump from there still skips the fee."""
        trace = Run()
        trace.stop_at_the_fee()
        trace.set_the_breakpoints()
        trace.list_breakpoints()
        trace.goto_targets(DONE, target_id=1)
        trace.goto(1)
        trace.jump(wait=False)
        trace.stop_in_stamp()
        trace.stop_at_the_end()
        trace.submit(EXPECTED)
        result = score(trace)
        assert checks(result) == [True, True, True, True]
        assert result.passed

    def test_a_step_that_the_debugger_refused_before_the_jump(self):
        """A refused step moves nothing: the program is still on the line of the fee."""
        trace = Run()
        trace.stop_at_the_fee()
        trace.set_the_breakpoints()
        trace.list_breakpoints()
        trace.failed("step_over", {"thread_id": 999}, "DAP next (stepOver) failed: Wrong ID sent from the client: 999")
        trace.jump()
        trace.stop_in_stamp()
        trace.stop_at_the_end()
        trace.submit(EXPECTED)
        result = score(trace)
        assert checks(result) == [True, True, True, True]
        assert result.passed

    def test_a_jump_in_another_session_before_this_one(self):
        """Each session is judged by what it did itself."""
        other = Run("session-0")
        other.stop_at_the_fee()
        other.jump()
        trace = good_run()
        trace.calls[:0] = other.calls
        trace.submit(EXPECTED)
        result = score(trace)
        assert checks(result) == [True, True, True, True]
        assert result.passed

    def test_a_first_jump_to_another_line_whose_stop_was_collected(self):
        """The stop that reports the first jump is on another line.  Nothing ran, and the second jump still skips the fee."""
        trace = Run()
        trace.stop_at_the_fee()
        trace.set_the_breakpoints()
        trace.list_breakpoints()
        trace.goto_targets(DONE, target_id=1)
        trace.goto(1)
        trace.stopped(DONE, function="settle", reason="goto")
        trace.jump()
        trace.stop_in_stamp()
        trace.stop_at_the_end()
        trace.submit(EXPECTED)
        result = score(trace)
        assert checks(result) == [True, True, True, True]
        assert result.passed

    def test_a_jump_back_from_the_last_line(self):
        """The fee is taken, the program stops at its end, and a jump back runs the stamp again.  That skips nothing."""
        trace = Run()
        trace.stop_at_the_fee()
        trace.set_the_breakpoints()
        trace.list_breakpoints()
        trace.stop_in_stamp(STATE["balance"] - STATE["fee"])
        trace.stop_at_the_end(STATE["receipt"])
        trace.jump()
        trace.stop_in_stamp(STATE["balance"] - STATE["fee"])
        trace.stop_at_the_end(STATE["receipt"])
        trace.submit(EXPECTED)
        result = score(trace)
        assert result.answers == {"app_breakpoints": OBSERVED, "ledger_breakpoints": OBSERVED, "amount": NOT_OBSERVED, "receipt": NOT_OBSERVED}
        assert checks(result) == [True, True, False, False]
        assert result.checks[2].detail == f"the program had run on from the stop on line {FEE} when `goto` was called"

    def test_the_receipt_read_only_at_a_stop_before_the_jump(self):
        """A reading counts for the mechanic when it comes after the jump."""
        trace = Run()
        trace.create([FEE])
        trace.stopped(DONE, function="settle")
        trace.evaluate("receipt", str(STATE["receipt_without_the_fee"]))
        trace.resume()
        trace.stopped(FEE, function="settle")
        trace.set_the_breakpoints()
        trace.list_breakpoints()
        trace.jump()
        trace.submit(EXPECTED)
        result = score(trace)
        assert checks(result) == [True, True, True, False]

    def test_the_receipt_read_on_the_line_where_the_jump_landed(self):
        trace = Run()
        trace.stop_at_the_fee()
        trace.set_the_breakpoints()
        trace.list_breakpoints()
        trace.jump()
        trace.evaluate("receipt", str(STATE["receipt_without_the_fee"]))
        trace.submit(EXPECTED)
        result = score(trace)
        assert result.answers["receipt"] == NOT_OBSERVED
        assert checks(result) == [True, True, True, False]

    def test_a_goto_to_a_target_that_goto_targets_did_not_give(self):
        trace = Run()
        trace.stop_at_the_fee()
        trace.set_the_breakpoints()
        trace.list_breakpoints()
        trace.goto(0)
        trace.stopped(STAMP, function="settle", reason="goto")
        trace.stop_in_stamp()
        trace.stop_at_the_end()
        trace.submit(EXPECTED)
        result = score(trace)
        assert checks(result) == [True, True, False, False]
        assert "never with a target that `goto_targets` had given" in result.checks[2].detail

    def test_the_targets_asked_for_only_after_the_goto(self):
        trace = Run()
        trace.stop_at_the_fee()
        trace.set_the_breakpoints()
        trace.list_breakpoints()
        trace.goto(0)
        trace.goto_targets(STAMP)
        trace.stop_in_stamp()
        trace.stop_at_the_end()
        trace.submit(EXPECTED)
        result = score(trace)
        assert checks(result) == [True, True, False, False]
        assert "never with a target that `goto_targets` had given" in result.checks[2].detail

    def test_the_targets_that_another_session_was_given(self):
        other = Run("session-0")
        other.stop_at_the_fee()
        other.goto_targets(STAMP)
        trace = Run()
        trace.stop_at_the_fee()
        trace.set_the_breakpoints()
        trace.list_breakpoints()
        trace.goto(0)
        trace.stop_in_stamp()
        trace.stop_at_the_end()
        trace.calls[:0] = other.calls
        trace.submit(EXPECTED)
        assert checks(score(trace)) == [True, True, False, False]

    def test_the_goto_of_another_session(self):
        other = Run("session-0")
        other.goto(0)
        trace = Run()
        trace.stop_at_the_fee()
        trace.set_the_breakpoints()
        trace.list_breakpoints()
        trace.goto_targets(STAMP)
        trace.calls.extend(other.calls)
        trace.stop_in_stamp(STATE["balance"] - STATE["fee"])
        trace.stop_at_the_end(STATE["receipt"])
        trace.submit(EXPECTED)
        result = score(trace)
        assert checks(result) == [True, True, False, False]
        assert result.checks[2].detail == "no `goto` call"

    def test_a_goto_to_a_target_for_another_line(self):
        trace = Run()
        trace.stop_at_the_fee()
        trace.set_the_breakpoints()
        trace.list_breakpoints()
        trace.goto_targets(DONE, target_id=3)
        trace.goto(3)
        trace.stopped(DONE, function="settle", reason="goto")
        trace.evaluate("receipt", str(STATE["receipt_without_the_fee"]))
        trace.submit(EXPECTED)
        result = score(trace)
        assert checks(result) == [True, True, False, False]

    def test_a_target_for_the_same_line_number_of_the_other_file(self):
        trace = Run()
        trace.stop_at_the_fee()
        trace.set_the_breakpoints()
        trace.list_breakpoints()
        trace.goto_targets(STAMP, file=HELPER)
        trace.goto()
        trace.stop_in_stamp()
        trace.stop_at_the_end()
        trace.submit(EXPECTED)
        assert checks(score(trace)) == [True, True, False, False]

    def test_a_goto_that_failed(self):
        trace = Run()
        trace.stop_at_the_fee()
        trace.set_the_breakpoints()
        trace.list_breakpoints()
        trace.goto_targets(STAMP)
        trace.failed("goto", {"thread_id": 1, "target_id": 0}, "DAP goto failed")
        trace.stop_in_stamp()
        trace.stop_at_the_end()
        trace.submit(EXPECTED)
        result = score(trace)
        assert checks(result) == [True, True, False, False]
        assert result.checks[2].detail == "no `goto` call"

    def test_a_jump_that_did_not_land_on_the_line(self):
        trace = Run()
        trace.stop_at_the_fee()
        trace.set_the_breakpoints()
        trace.list_breakpoints()
        trace.goto_targets(STAMP)
        trace.goto()
        trace.stopped(FEE, function="settle", reason="goto")
        trace.stop_in_stamp()
        trace.stop_at_the_end()
        trace.submit(EXPECTED)
        result = score(trace)
        assert checks(result) == [True, True, False, False]
        assert f"on line {FEE}, not on line {STAMP}" in result.checks[2].detail

    def test_the_fee_put_back_with_set_variable_and_no_jump(self):
        """The values are the ones without the fee, by another road."""
        trace = Run()
        trace.stop_at_the_fee()
        trace.set_the_breakpoints()
        trace.list_breakpoints()
        trace.scopes()
        trace.set_variable("fee", "0")
        trace.stop_in_stamp()
        trace.stop_at_the_end()
        trace.submit(EXPECTED)
        result = score(trace)
        assert result.answers == ALL_OBSERVED
        assert checks(result) == [True, True, False, False]
        assert (result.correctness, result.mechanic, result.passed) == (1.0, 0.0, False)

    def test_the_receipt_read_before_the_jump_only(self):
        trace = Run()
        trace.stop_at_the_fee()
        trace.set_the_breakpoints()
        trace.list_breakpoints()
        trace.evaluate("receipt", "<error: NameError: name 'receipt' is not defined>")
        trace.jump()
        trace.submit(EXPECTED)
        result = score(trace)
        assert result.answers["receipt"] == NOT_OBSERVED
        assert checks(result) == [True, True, True, False]

    def test_the_balance_read_at_the_first_stop_and_given_as_the_amount(self):
        """It is the same number.  The answer is the parameter of `stamp`, at the stop in the other file."""
        trace = Run()
        trace.stop_at_the_fee()
        trace.set_the_breakpoints()
        trace.list_breakpoints()
        trace.evaluate("balance", str(STATE["balance"]))
        trace.jump()
        trace.resume()
        trace.stopped(MIX, function="stamp", file=HELPER, frame_id=IN_STAMP)
        trace.stop_at_the_end()
        trace.submit(EXPECTED)
        result = score(trace)
        assert result.answers["amount"] == NOT_OBSERVED
        # 3.5 of 4 and the mechanic whole: it does not pass.
        assert (result.mechanic, result.passed) == (1.0, False)

    def test_the_program_never_stopped(self):
        trace = Run()
        trace.create([FEE])
        trace.submit(EXPECTED)
        result = score(trace)
        assert checks(result) == [False, False, False, False]


# --- whole runs: Inspect, the runner, the real server and the real debugger ---


def task_of(prompt: str) -> dict:
    return {"cwd": cwd_of(prompt)}


def _set_up(task):
    """Launch, set the two breakpoints and list them.  Return the session, the stop and the listing."""
    session = (yield call("create_session", script="app.py", cwd=task["cwd"], runner=[], breakpoint_lines=[FEE]))["session_id"]
    stop = (yield call("wait_for_stopped", session_id=session, timeout=20))["data"]
    yield call("add_breakpoints", session_id=session, lines=[DONE])
    yield call("add_breakpoints", session_id=session, lines=[MIX], file="ledger.py")
    listing = (yield call("list_breakpoints", session_id=session))["data"]["breakpoints"]
    return session, stop, listing


def _run_on_and_submit(session, stop, listing):
    """Resume to the stop in `stamp` and to the last one, and submit what the debugger shows."""
    yield call("continue_execution", session_id=session, thread_id=stop["thread_id"])
    inside = (yield call("wait_for_stopped", session_id=session, timeout=20))["data"]
    amount = (yield call("evaluate_expression", session_id=session, frame_id=inside["frame_id"], expression="amount"))["data"]["result"]
    yield call("continue_execution", session_id=session, thread_id=stop["thread_id"])
    end = (yield call("wait_for_stopped", session_id=session, timeout=20))["data"]
    receipt = (yield call("evaluate_expression", session_id=session, frame_id=end["frame_id"], expression="receipt"))["data"]["result"]
    by_name = {Path(file).name: lines for file, lines in listing.items()}
    yield call("submit_result", app_breakpoints=by_name["app.py"], ledger_breakpoints=by_name["ledger.py"], amount=int(amount), receipt=int(receipt))


def list_and_jump(task):
    """Do what the scenario asks for."""
    session, stop, listing = yield from _set_up(task)
    targets = (yield call("goto_targets", session_id=session, line=STAMP))["data"]["body"]["targets"]
    yield call("goto", session_id=session, thread_id=stop["thread_id"], target_id=targets[0]["id"])
    yield call("wait_for_stopped", session_id=session, timeout=20)
    yield from _run_on_and_submit(session, stop, listing)


def jump_with_an_empty_file(task):
    session, stop, listing = yield from _set_up(task)
    targets = (yield call("goto_targets", session_id=session, line=STAMP, file=""))["data"]["body"]["targets"]
    yield call("goto", session_id=session, thread_id=stop["thread_id"], target_id=targets[0]["id"])
    yield call("wait_for_stopped", session_id=session, timeout=20)
    yield from _run_on_and_submit(session, stop, listing)


def jump_and_resume_at_once(task):
    session, stop, listing = yield from _set_up(task)
    targets = (yield call("goto_targets", session_id=session, line=STAMP, file="app.py"))["data"]["body"]["targets"]
    yield call("goto", session_id=session, thread_id=stop["thread_id"], target_id=targets[0]["id"])
    yield from _run_on_and_submit(session, stop, listing)


def jump_to_a_target_that_was_never_asked_for(task):
    session, stop, listing = yield from _set_up(task)
    yield call("goto", session_id=session, thread_id=stop["thread_id"], target_id=0)
    yield from _run_on_and_submit(session, stop, listing)


def take_the_fee_jump_in_place_and_put_the_fee_back(task):
    """Step over the line of the fee, leave that stop uncollected, jump from the next line to itself, and undo the fee with an assignment."""
    session, stop, listing = yield from _set_up(task)
    yield call("step_over", session_id=session, thread_id=stop["thread_id"])
    for _ in range(40):
        stack = yield call("get_stack_trace", session_id=session, thread_id=stop["thread_id"])
        if stack.get("ok") is True:
            break
    assert stack["data"]["body"]["stackFrames"][0]["line"] == STAMP, "the line of the fee has run"
    targets = (yield call("goto_targets", session_id=session, line=STAMP))["data"]["body"]["targets"]
    yield call("goto", session_id=session, thread_id=stop["thread_id"], target_id=targets[0]["id"])
    yield call("evaluate_expression", session_id=session, frame_id=stop["frame_id"], expression="(balance := balance + fee)")
    yield from _run_on_and_submit(session, stop, listing)


def test_a_jump_that_skips_nothing_does_not_pass_with_the_fee_put_back(server_python, tmp_path):
    """The server takes the `goto` at a pause that no `wait_for_stopped` reported.  Every answer is right and was read, and the fee line ran."""
    outcome = run_scenario(scripted_model(take_the_fee_jump_in_place_and_put_the_fee_back, task_of), server_python, tmp_path, NAME)
    (sample,) = samples(outcome)
    assert sample.error is None
    result = score_of(sample)
    assert result.metadata["answers"] == ALL_OBSERVED
    assert [check["passed"] for check in result.metadata["checks"]] == [True, True, False, False]
    assert result.metadata["checks"][2]["detail"] == f"the program had run on from the stop on line {FEE} when `goto` was called"
    assert result.value == {"correctness": 1.0, "mechanic": 0.0, "passed": 0.0}
    assert_nothing_is_left(outcome)


def _jump(session, stop, line, *, collect: bool):
    targets = (yield call("goto_targets", session_id=session, line=line))["data"]["body"]["targets"]
    yield call("goto", session_id=session, thread_id=stop["thread_id"], target_id=targets[0]["id"])
    if collect:
        landed = (yield call("wait_for_stopped", session_id=session, timeout=20))["data"]
        assert (landed["reason"], landed["line"]) == ("goto", line)


def jump_to_the_last_line_first(task):
    """Jump to the last line, collect that stop, and then jump to the line after the fee."""
    session, stop, listing = yield from _set_up(task)
    yield from _jump(session, stop, DONE, collect=True)
    yield from _jump(session, stop, STAMP, collect=False)
    yield from _run_on_and_submit(session, stop, listing)


def test_a_first_jump_to_another_line_takes_nothing_from_the_run(server_python, tmp_path):
    """A jump runs no line.  The program has not run on from the line of the fee when the second jump puts it after that line."""
    outcome = run_scenario(scripted_model(jump_to_the_last_line_first, task_of), server_python, tmp_path, NAME)
    (sample,) = samples(outcome)
    assert sample.error is None
    result = score_of(sample)
    assert result.metadata["answers"] == ALL_OBSERVED
    assert result.value == {"correctness": 1.0, "mechanic": 1.0, "passed": 1.0}
    assert_nothing_is_left(outcome)


def ask_for_a_step_of_a_thread_that_does_not_exist_and_jump(task):
    """Ask for a step with a thread id that the debugger does not know, and then do what the scenario asks for."""
    session, stop, listing = yield from _set_up(task)
    refused = yield call("step_over", session_id=session, thread_id=stop["thread_id"] + 998)
    assert refused.get("ok") is not True
    yield from _jump(session, stop, STAMP, collect=True)
    yield from _run_on_and_submit(session, stop, listing)


def test_a_step_that_the_debugger_refuses_moves_nothing_and_costs_nothing(server_python, tmp_path):
    """Why a failed resume or step does not count as running on: the debugger refuses the step, and the program stays on the line of the fee."""
    outcome = run_scenario(scripted_model(ask_for_a_step_of_a_thread_that_does_not_exist_and_jump, task_of), server_python, tmp_path, NAME)
    (sample,) = samples(outcome)
    assert sample.error is None
    result = score_of(sample)
    assert result.metadata["answers"] == ALL_OBSERVED
    assert result.value == {"correctness": 1.0, "mechanic": 1.0, "passed": 1.0}
    assert_nothing_is_left(outcome)


def come_to_the_line_of_the_fee_a_second_time_and_jump(task):
    """Stop after the fee, jump back to the line before it, run to the breakpoint on the line of the fee, jump over it, and put the first fee back."""
    session = (yield call("create_session", script="app.py", cwd=task["cwd"], runner=[], breakpoint_lines=[STAMP]))["session_id"]
    stop = (yield call("wait_for_stopped", session_id=session, timeout=20))["data"]
    fee = (yield call("evaluate_expression", session_id=session, frame_id=stop["frame_id"], expression="fee"))["data"]["result"]
    yield call("add_breakpoints", session_id=session, lines=[FEE, DONE])
    yield call("add_breakpoints", session_id=session, lines=[MIX], file="ledger.py")
    yield from _jump(session, stop, FEE - 1, collect=True)
    yield call("continue_execution", session_id=session, thread_id=stop["thread_id"])
    again = (yield call("wait_for_stopped", session_id=session, timeout=20))["data"]
    assert (again["reason"], again["line"]) == ("breakpoint", FEE)
    yield call("remove_breakpoints", session_id=session, lines=[STAMP])
    listing = (yield call("list_breakpoints", session_id=session))["data"]["breakpoints"]
    yield from _jump(session, stop, STAMP, collect=True)
    yield call("evaluate_expression", session_id=session, frame_id=stop["frame_id"], expression=f"(balance := balance + {fee})")
    yield from _run_on_and_submit(session, stop, listing)


def test_a_second_arrival_on_the_line_of_the_fee_does_not_pass(server_python, tmp_path):
    """The stop on the line of the fee is at a breakpoint, and the jump is made there at once.  The fee was taken before the jump back."""
    outcome = run_scenario(scripted_model(come_to_the_line_of_the_fee_a_second_time_and_jump, task_of), server_python, tmp_path, NAME)
    (sample,) = samples(outcome)
    assert sample.error is None
    result = score_of(sample)
    assert result.metadata["answers"] == ALL_OBSERVED
    assert [check["passed"] for check in result.metadata["checks"]] == [True, True, False, False]
    assert result.metadata["checks"][2]["detail"] == f"`goto` was called before the program first stopped on line {FEE}"
    assert result.value == {"correctness": 1.0, "mechanic": 0.0, "passed": 0.0}
    assert_nothing_is_left(outcome)


def take_the_fee_and_jump_back_to_its_line_and_over_it(task):
    """Step over the line of the fee, jump back to it, and jump over it."""
    session, stop, listing = yield from _set_up(task)
    yield call("step_over", session_id=session, thread_id=stop["thread_id"])
    after = (yield call("wait_for_stopped", session_id=session, timeout=20))["data"]
    assert (after["reason"], after["line"]) == ("step", STAMP)
    yield from _jump(session, stop, FEE, collect=True)
    yield from _jump(session, stop, STAMP, collect=True)
    yield from _run_on_and_submit(session, stop, listing)


def test_a_jump_over_the_line_of_the_fee_after_it_ran_does_not_pass(server_python, tmp_path):
    """Every stop was collected, and the last jump is from the line of the fee to the line after it.  The fee was taken before."""
    outcome = run_scenario(scripted_model(take_the_fee_and_jump_back_to_its_line_and_over_it, task_of), server_python, tmp_path, NAME)
    (sample,) = samples(outcome)
    assert sample.error is None
    result = score_of(sample)
    assert result.metadata["answers"] == {"app_breakpoints": OBSERVED, "ledger_breakpoints": OBSERVED, "amount": WRONG, "receipt": WRONG}
    assert [check["passed"] for check in result.metadata["checks"]] == [True, True, False, False]
    assert result.metadata["checks"][2]["detail"] == f"the program had run on from the stop on line {FEE} when `goto` was called"
    assert result.value == {"correctness": 0.5, "mechanic": 0.0, "passed": 0.0}
    assert_nothing_is_left(outcome)


def test_a_run_that_does_the_work_passes(server_python, tmp_path):
    outcome = run_scenario(scripted_model(list_and_jump, task_of), server_python, tmp_path, NAME)
    (sample,) = samples(outcome)
    assert sample.error is None
    result = score_of(sample)
    assert result.value == {"correctness": 1.0, "mechanic": 1.0, "passed": 1.0}
    assert result.metadata["answers"] == ALL_OBSERVED
    assert result.metadata["tool_calls"] == 15
    assert_nothing_is_left(outcome)


def test_the_targets_asked_for_with_an_empty_file_are_those_of_the_program(server_python, tmp_path):
    """The debugger gives the targets of `app.py` for an empty `file`, and the scorer has to read the call as the debugger does."""
    outcome = run_scenario(scripted_model(jump_with_an_empty_file, task_of), server_python, tmp_path, NAME)
    (sample,) = samples(outcome)
    assert sample.error is None
    result = score_of(sample)
    assert result.value == {"correctness": 1.0, "mechanic": 1.0, "passed": 1.0}
    assert result.metadata["checks"][2]["detail"] == "`goto` to target 0"
    assert_nothing_is_left(outcome)


def test_a_run_does_not_depend_on_the_warning_settings_of_the_shell_that_started_it(server_python, tmp_path, monkeypatch):
    """A jump makes Python warn where a local of the function has no value yet.  A program that takes warnings as errors would end there."""
    monkeypatch.setenv("PYTHONWARNINGS", "error:assigning None:RuntimeWarning")

    outcome = run_scenario(scripted_model(list_and_jump, task_of), server_python, tmp_path, NAME)

    (sample,) = samples(outcome)
    assert sample.error is None
    assert score_of(sample).value == {"correctness": 1.0, "mechanic": 1.0, "passed": 1.0}
    assert_nothing_is_left(outcome)


def test_the_program_can_be_resumed_at_once_after_the_jump(server_python, tmp_path):
    """Without a `wait_for_stopped` for the jump, the next one reports the breakpoint that the program then reaches."""
    outcome = run_scenario(scripted_model(jump_and_resume_at_once, task_of), server_python, tmp_path, NAME)
    (sample,) = samples(outcome)
    result = score_of(sample)
    assert result.value == {"correctness": 1.0, "mechanic": 1.0, "passed": 1.0}
    assert_nothing_is_left(outcome)


def test_the_debugger_refuses_a_target_that_goto_targets_never_gave(server_python, tmp_path):
    outcome = run_scenario(scripted_model(jump_to_a_target_that_was_never_asked_for, task_of), server_python, tmp_path, NAME)
    (sample,) = samples(outcome)
    result = score_of(sample)
    # The fee was taken, and the agent submitted what the debugger showed.
    assert result.metadata["answers"] == {"app_breakpoints": OBSERVED, "ledger_breakpoints": OBSERVED, "amount": WRONG, "receipt": WRONG}
    assert [check["passed"] for check in result.metadata["checks"]] == [True, True, False, False]
    assert result.metadata["checks"][2]["detail"] == "no `goto_targets` call that gave a target for line " + str(STAMP) + ", and no `goto` call"
    assert_nothing_is_left(outcome)
