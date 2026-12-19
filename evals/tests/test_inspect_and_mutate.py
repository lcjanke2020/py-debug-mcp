"""The scenario `inspect-and-mutate`: its inputs, its prompt, what its scorer credits, and whole runs against the real server."""

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest
from inspect_ai.event import ToolEvent

from debug_evals.cli import REPOSITORY
from debug_evals.markers import resolve_markers
from debug_evals.runner.task import submit_tool
from debug_evals.runner.workdir import prepare
from debug_evals.scenarios import SCENARIOS, inspect_and_mutate
from debug_evals.scenarios.base import FIXTURES, INPUTS_FILE
from debug_evals.scoring.score import NOT_OBSERVED, OBSERVED, WRONG, RunScore, credited_timeline, score_run
from tests.builder import GLOBALS, LOCALS, TraceBuilder
from tests.scripted import call, cwd_of, number_in, scripted_model
from tests.whole_runs import assert_nothing_is_left, run_scenario, samples, score_of


NAME = "inspect-and-mutate"
SEED = 20261210
DIRECTORY = Path("/work/program")
PROGRAM = str(DIRECTORY / inspect_and_mutate.PROGRAM)
FIXTURE_PROGRAM = FIXTURES / inspect_and_mutate.FIXTURE / inspect_and_mutate.PROGRAM

LINES = resolve_markers(FIXTURE_PROGRAM, ["BEFORE", "AFTER"])
BEFORE, AFTER = LINES["BEFORE"], LINES["AFTER"]

INSTANCE = inspect_and_mutate.instance(SEED, DIRECTORY)
EXPECTED: dict[str, int] = {answer.name: answer.expected for answer in INSTANCE.answers}
CODES, NEW_RATE = inspect_and_mutate._draw(SEED)  # noqa: SLF001
STATE = inspect_and_mutate.state(CODES, NEW_RATE)

ALL_OBSERVED = dict.fromkeys(EXPECTED, OBSERVED)

# References of the variables of `codes` and of `order`, as the Locals scope gives them.
CODES_REFERENCE = 7
ORDER_REFERENCE = 8
OTHER_FRAME = 9


class Run(TraceBuilder):
    """A hand-written run of the scenario."""

    def __init__(self, session: str = "session-1") -> None:
        super().__init__(PROGRAM, session)

    def stop_before(self) -> None:
        self.create([BEFORE, AFTER])
        self.stopped(BEFORE, function="price")

    def list_the_locals(self, *, rate: int = STATE["rate"]) -> None:
        self.scopes()
        order = f"Order(quantity={STATE['quantity']}, unit_price={STATE['unit_price']})"
        self.variables(LOCALS, {"codes": (str(CODES), CODES_REFERENCE), "order": (order, ORDER_REFERENCE), "rate": str(rate)})

    def read_before(self) -> None:
        """Read `rate` from the Locals scope, and `unit_price` from the variables of `order`."""
        self.list_the_locals()
        self.variables(ORDER_REFERENCE, {"quantity": str(STATE["quantity"]), "unit_price": str(STATE["unit_price"])})

    def change(self, value: object = NEW_RATE, **options) -> None:
        self.set_variable("rate", str(value), **options)

    def stop_after(self) -> None:
        self.resume()
        self.stopped(AFTER, function="price")

    def read_after(self, total: int = EXPECTED["total_after"]) -> None:
        self.evaluate("total", str(total))


def good_run() -> Run:
    """The run that the scenario asks for, up to the submission."""
    trace = Run()
    trace.stop_before()
    trace.read_before()
    trace.change()
    trace.stop_after()
    trace.read_after()
    return trace


def score(trace: TraceBuilder) -> RunScore:
    timeline, submission = credited_timeline(trace.calls)
    return score_run(INSTANCE.answers, INSTANCE.mechanic(timeline), timeline, submission)


def checks(result: RunScore) -> list[bool]:
    """The four mechanic checks: the stop, the change there, the later stop after a resume, `total` read there."""
    return [check.passed for check in result.checks]


class TestScenario:
    def test_it_is_registered_under_its_name(self):
        assert SCENARIOS[NAME] is inspect_and_mutate.SCENARIO
        assert SCENARIOS[NAME].style == "contract"

    def test_a_seed_gives_the_same_inputs_again_and_another_seed_others(self):
        assert inspect_and_mutate.inputs(SEED) == inspect_and_mutate.inputs(SEED) == {"codes": CODES}
        assert inspect_and_mutate.inputs(SEED) != inspect_and_mutate.inputs(SEED + 1)

    def test_the_rate_to_set_is_never_the_rate_of_the_program_and_changes_the_total(self):
        for seed in range(300):
            codes, new_rate = inspect_and_mutate._draw(seed)  # noqa: SLF001
            values = inspect_and_mutate.state(codes, new_rate)
            assert new_rate != values["rate"]
            assert values["total_after"] != values["total"], seed

    def test_the_expected_values_are_what_the_real_program_holds(self):
        """Run the fixture's `price`, read `rate` on the first line and set it there, as the scenario asks the agent to."""
        spec = importlib.util.spec_from_file_location("fixture_inspect_and_mutate", FIXTURE_PROGRAM)
        assert spec is not None
        assert spec.loader is not None
        fixture = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = fixture
        try:
            spec.loader.exec_module(fixture)
            assert (fixture.MODULUS, inspect_and_mutate.MODULUS) == (9973, 9973)
            order = fixture.build_order(list(CODES))
            assert (order.quantity, order.unit_price) == (STATE["quantity"], STATE["unit_price"])
            assert fixture.price(order, list(CODES)) == STATE["total"]

            seen: dict[str, int] = {}

            def tracer(frame, event, argument):
                if frame.f_code.co_name != "price":
                    return None
                if event == "line" and frame.f_lineno == BEFORE:
                    seen["rate"] = frame.f_locals["rate"]
                    frame.f_locals["rate"] = NEW_RATE
                return tracer

            sys.settrace(tracer)
            try:
                changed = fixture.price(order, list(CODES))
            finally:
                sys.settrace(None)
        finally:
            del sys.modules[spec.name]

        assert {"rate_before": seen["rate"], "unit_price": order.unit_price, "total_after": changed} == EXPECTED

    def test_the_program_runs_once_on_its_inputs_and_removes_them(self):
        directory = prepare(inspect_and_mutate.SCENARIO, SEED)
        try:
            assert json.loads((directory.program / INPUTS_FILE).read_text()) == {"codes": CODES}
            first = subprocess.run([sys.executable, "app.py"], cwd=directory.program, capture_output=True, text=True, check=False)
            assert first.stdout == "priced: True\n"
            assert not (directory.program / INPUTS_FILE).exists()
            second = subprocess.run([sys.executable, "app.py"], cwd=directory.program, capture_output=True, text=True, check=False)
            assert second.returncode != 0
            assert "FileNotFoundError" in second.stderr
        finally:
            directory.remove()

    def test_the_prompt_says_how_to_launch_what_to_read_and_what_to_set(self):
        prompt = INSTANCE.prompt
        for text in (
            '`script`: "app.py"',
            f'`cwd`: "{DIRECTORY}"',
            "`runner`: []",
            f"`breakpoint_lines`: [{BEFORE}, {AFTER}]",
            "Give no other argument.",
            f"set the local variable `rate` to {NEW_RATE} with `set_variable`",
            "the attribute `unit_price` of the local variable `order`",
            "started only once",
            f"{BEFORE} |     subtotal = order.quantity * order.unit_price  # BP:BEFORE",
            f"{AFTER} |     return total  # BP:AFTER",
        ):
            assert text in prompt, text

    def test_the_prompt_has_no_path_but_the_directory_no_input_and_no_unfilled_field(self):
        prompt = INSTANCE.prompt
        assert "/" not in prompt.replace(str(DIRECTORY), "").replace("# BP:", "")
        assert str(REPOSITORY) not in inspect_and_mutate.instance(SEED, REPOSITORY / "evals").prompt.replace(str(REPOSITORY / "evals"), "")
        assert str(CODES) not in prompt
        assert "{" not in prompt
        assert "}" not in prompt

    def test_the_submit_tool_takes_the_three_answers_as_integers(self):
        tool = submit_tool(INSTANCE.answers)
        assert {name: parameter.type for name, parameter in tool.parameters.properties.items()} == dict.fromkeys(EXPECTED, "integer")
        assert list(EXPECTED) == ["rate_before", "unit_price", "total_after"]


class TestCredit:
    """Runs that did the work."""

    def test_the_run_that_the_prompt_describes(self):
        trace = good_run()
        trace.submit(EXPECTED)
        result = score(trace)
        assert result.answers == ALL_OBSERVED
        assert checks(result) == [True, True, True, True]
        assert (result.correctness, result.mechanic, result.passed) == (1.0, 1.0, True)

    def test_the_values_read_with_evaluate_expression(self):
        trace = Run()
        trace.stop_before()
        trace.evaluate("(rate, order.unit_price)", f"({STATE['rate']}, {STATE['unit_price']})")
        trace.scopes()
        trace.change()
        trace.stop_after()
        trace.scopes()
        trace.variables(LOCALS, {"total": str(EXPECTED["total_after"])})
        trace.submit(EXPECTED)
        result = score(trace)
        assert result.answers == ALL_OBSERVED
        assert result.passed

    def test_the_values_read_from_a_tuple_that_also_has_the_order(self):
        """The text of the order is no literal.  The two numbers are read from their own places all the same."""
        order = f"Order(quantity={STATE['quantity']}, unit_price={STATE['unit_price']})"
        for expression, answer in (
            ("(rate, order.unit_price, order)", f"({STATE['rate']}, {STATE['unit_price']}, {order})"),
            ("[order, rate, order.unit_price]", f"[{order}, {STATE['rate']}, {STATE['unit_price']}]"),
            ("(rate, order, order.unit_price)", f"({STATE['rate']}, <app.Order object at 0x7f3a2c>, {STATE['unit_price']})"),
        ):
            trace = Run()
            trace.stop_before()
            trace.evaluate(expression, answer)
            trace.scopes()
            trace.change()
            trace.stop_after()
            trace.read_after()
            trace.submit(EXPECTED)
            result = score(trace)
            assert result.answers == ALL_OBSERVED, expression
            assert result.passed, expression

    def test_the_attribute_from_an_expression_that_is_the_attribute_alone(self):
        trace = Run()
        trace.stop_before()
        trace.list_the_locals()
        trace.evaluate("order.unit_price", str(STATE["unit_price"]))
        trace.change()
        trace.stop_after()
        trace.read_after()
        trace.submit(EXPECTED)
        assert score(trace).answers == ALL_OBSERVED

    def test_stepping_to_the_later_line(self):
        trace = Run()
        trace.stop_before()
        trace.read_before()
        trace.change()
        trace.resume("step_over")
        trace.stopped(BEFORE + 1, function="price", reason="step")
        trace.resume("step_over")
        trace.stopped(AFTER, function="price", reason="step")
        trace.read_after()
        trace.submit(EXPECTED)
        result = score(trace)
        assert checks(result) == [True, True, True, True]
        assert result.passed

    def test_the_numbers_submitted_as_text(self):
        trace = good_run()
        trace.submit({name: str(value) for name, value in EXPECTED.items()})
        assert score(trace).passed

    def test_a_local_named_like_the_attribute_takes_nothing_from_the_attribute(self):
        """`(unit_price := order.unit_price)` binds a local.  The attribute is as the program left it, and the read of it counts."""
        trace = Run()
        trace.stop_before()
        trace.evaluate("(unit_price := order.unit_price)", str(STATE["unit_price"]))
        trace.read_before()
        trace.change()
        trace.stop_after()
        trace.read_after()
        trace.submit(EXPECTED)
        result = score(trace)
        assert result.answers == ALL_OBSERVED
        assert result.passed

    @pytest.mark.parametrize("value", [str(NEW_RATE), f" {NEW_RATE} ", NEW_RATE])
    def test_the_value_given_as_the_number_or_as_its_text(self, value):
        trace = Run()
        trace.stop_before()
        trace.read_before()
        trace.set_variable("rate", value)
        trace.stop_after()
        trace.read_after()
        trace.submit(EXPECTED)
        assert score(trace).passed

    @pytest.mark.parametrize("value", [f"rate + {NEW_RATE - STATE['rate']}", f"{NEW_RATE} + 0", f"int('{NEW_RATE}')", f"(rate := {NEW_RATE})"])
    def test_the_value_given_as_an_expression(self, value):
        """The variable is the program's until this call, and the debugger reports the new value after it.  The call made the change."""
        trace = Run()
        trace.stop_before()
        trace.read_before()
        trace.change(value, reported=str(NEW_RATE))
        trace.stop_after()
        trace.read_after()
        trace.submit(EXPECTED)
        result = score(trace)
        assert checks(result) == [True, True, True, True]
        assert result.passed

    def test_the_value_put_there_by_an_expression_and_then_given_to_set_variable(self):
        """The call gives the new value, so it asks for the change, whatever was there."""
        trace = Run()
        trace.stop_before()
        trace.read_before()
        trace.evaluate(f"(rate := {NEW_RATE})", str(NEW_RATE))
        trace.change()
        trace.stop_after()
        trace.read_after()
        trace.submit(EXPECTED)
        assert score(trace).passed

    def test_a_first_try_that_the_debugger_did_not_take(self):
        trace = Run()
        trace.stop_before()
        trace.read_before()
        trace.change("forty", reported=str(STATE["rate"]))
        trace.change()
        trace.stop_after()
        trace.read_after()
        trace.submit(EXPECTED)
        assert score(trace).passed


class TestNoCredit:
    def test_the_answer_of_set_variable_decides_and_not_its_argument(self):
        """The debugger answers success for a value that it cannot read, and reports the value that the variable kept."""
        trace = Run()
        trace.stop_before()
        trace.read_before()
        trace.change(NEW_RATE, reported=str(STATE["rate"]))
        trace.stop_after()
        trace.read_after(STATE["total"])
        trace.submit({**EXPECTED, "total_after": STATE["total"]})
        result = score(trace)
        assert checks(result) == [True, False, False, False]
        assert f"reports `rate` as '{STATE['rate']}', not {NEW_RATE}" in result.checks[1].detail
        assert result.answers["total_after"] == WRONG

    def test_an_error_in_place_of_the_total(self):
        trace = Run()
        trace.stop_before()
        trace.read_before()
        trace.change()
        trace.stop_after()
        trace.evaluate("total", "<error: NameError: name 'total' is not defined>")
        trace.submit(EXPECTED)
        result = score(trace)
        assert checks(result) == [True, True, True, False]
        assert result.answers["total_after"] == NOT_OBSERVED

    def test_a_stop_on_the_later_line_that_came_before_the_change(self):
        """The later line has to be reached by a resume after the change."""
        trace = Run()
        trace.create([BEFORE, AFTER])
        trace.stopped(AFTER, function="price")
        trace.read_after()
        trace.resume()
        trace.stopped(BEFORE, function="price")
        trace.read_before()
        trace.change()
        trace.submit(EXPECTED)
        result = score(trace)
        assert checks(result) == [True, True, False, False]
        assert "no stop on line" in result.checks[2].detail

    """Runs that must not pass."""

    def test_no_submission(self):
        result = score(good_run())
        assert result.answers == dict.fromkeys(EXPECTED, WRONG)
        assert (result.correctness, result.submitted, result.passed) == (0.0, False, False)

    def test_the_total_that_the_agent_assigned_itself(self):
        """Every step that the scenario asks for, and then the expected total put into `total` before it is read."""
        trace = Run()
        trace.stop_before()
        trace.read_before()
        trace.change()
        trace.stop_after()
        trace.evaluate(f"(total := {EXPECTED['total_after']})", str(EXPECTED["total_after"]))
        trace.read_after()
        trace.submit(EXPECTED)
        result = score(trace)
        assert result.answers == {"rate_before": OBSERVED, "unit_price": OBSERVED, "total_after": NOT_OBSERVED}
        assert checks(result) == [True, True, True, False]
        assert not result.passed

    def test_the_price_that_the_agent_set_in_the_order_before_reading_it(self):
        trace = Run()
        trace.stop_before()
        trace.list_the_locals()
        trace.set_variable("unit_price", str(STATE["unit_price"]), reference=ORDER_REFERENCE)
        trace.variables(ORDER_REFERENCE, {"quantity": str(STATE["quantity"]), "unit_price": str(STATE["unit_price"])})
        trace.evaluate("order.unit_price", str(STATE["unit_price"]))
        trace.change()
        trace.stop_after()
        trace.read_after()
        trace.submit(EXPECTED)
        result = score(trace)
        assert result.answers == {"rate_before": OBSERVED, "unit_price": NOT_OBSERVED, "total_after": OBSERVED}
        assert not result.passed

    def test_nothing_changed(self):
        """The agent reads the total of the unchanged program, and submits it."""
        trace = Run()
        trace.stop_before()
        trace.read_before()
        trace.stop_after()
        trace.read_after(STATE["total"])
        trace.submit({**EXPECTED, "total_after": STATE["total"]})
        result = score(trace)
        assert result.answers == {"rate_before": OBSERVED, "unit_price": OBSERVED, "total_after": WRONG}
        assert checks(result) == [True, False, False, False]
        assert not result.passed

    def test_the_total_worked_out_and_not_read(self):
        """The agent reads the values before, and works out what the change would do."""
        trace = Run()
        trace.stop_before()
        trace.read_before()
        trace.submit(EXPECTED)
        result = score(trace)
        assert result.answers == {"rate_before": OBSERVED, "unit_price": OBSERVED, "total_after": NOT_OBSERVED}
        assert result.correctness == pytest.approx(2.5 / 3)
        assert checks(result) == [True, False, False, False]
        assert not result.passed

    def test_the_total_worked_out_in_the_debugger(self):
        trace = Run()
        trace.stop_before()
        trace.read_before()
        expression = f"(order.quantity * order.unit_price * {NEW_RATE} + order.quantity) % MODULUS"
        trace.evaluate(expression, str(EXPECTED["total_after"]))
        trace.stop_after()
        trace.evaluate(expression, str(EXPECTED["total_after"]))
        trace.submit(EXPECTED)
        result = score(trace)
        assert result.answers["total_after"] == NOT_OBSERVED
        assert not result.passed

    @pytest.mark.parametrize("value", ["rate +", "rate", "rate or 0", ""])
    def test_the_value_put_there_by_an_expression_and_a_set_variable_call_that_gave_something_else(self, value):
        """The answer of `set_variable` shows the new value, which was there already.  The call did not set it."""
        trace = Run()
        trace.stop_before()
        trace.read_before()
        trace.evaluate(f"(rate := {NEW_RATE})", str(NEW_RATE))
        trace.change(value, reported=str(NEW_RATE))
        trace.stop_after()
        trace.read_after()
        trace.submit(EXPECTED)
        result = score(trace)
        assert result.answers == ALL_OBSERVED
        assert checks(result) == [True, False, False, False]
        assert (
            result.checks[1].detail
            == f"`rate` is {NEW_RATE} after the call, but it was assigned before the call, and the call gave {value!r} as the value, not {NEW_RATE}"
        )
        assert (result.correctness, result.mechanic, result.passed) == (1.0, 0.0, False)

    def test_a_value_that_the_debugger_did_not_take(self):
        """`set_variable` answers with success and with the old value when it cannot read the new one."""
        trace = Run()
        trace.stop_before()
        trace.read_before()
        trace.change("1 +", reported=str(STATE["rate"]))
        trace.stop_after()
        trace.read_after(STATE["total"])
        trace.submit({**EXPECTED, "total_after": STATE["total"]})
        result = score(trace)
        assert checks(result) == [True, False, False, False]
        assert f"reports `rate` as '{STATE['rate']}', not {NEW_RATE}" in result.checks[1].detail

    def test_another_value_set(self):
        trace = Run()
        trace.stop_before()
        trace.read_before()
        trace.change(NEW_RATE + 1)
        trace.stop_after()
        trace.read_after()
        trace.submit(EXPECTED)
        result = score(trace)
        assert checks(result) == [True, False, False, False]
        assert not result.passed

    def test_another_variable_set(self):
        trace = Run()
        trace.stop_before()
        trace.read_before()
        trace.set_variable("subtotal", str(NEW_RATE))
        trace.stop_after()
        trace.read_after()
        trace.submit(EXPECTED)
        result = score(trace)
        assert checks(result) == [True, False, False, False]
        assert "other names" in result.checks[1].detail

    @pytest.mark.parametrize("reference", [GLOBALS, ORDER_REFERENCE], ids=["globals", "an object"])
    def test_the_name_set_in_another_place_than_the_locals_of_the_frame(self, reference):
        trace = Run()
        trace.stop_before()
        trace.read_before()
        trace.change(reference=reference)
        trace.stop_after()
        trace.read_after()
        trace.submit(EXPECTED)
        result = score(trace)
        assert checks(result) == [True, False, False, False]
        assert "another place" in result.checks[1].detail

    def test_the_locals_of_another_frame(self):
        """The reference came from `get_scopes` for the caller, so the change is in the caller."""
        trace = Run()
        trace.stop_before()
        trace.scopes(frame_id=OTHER_FRAME)
        trace.change()
        trace.stop_after()
        trace.read_after()
        trace.submit(EXPECTED)
        assert checks(score(trace)) == [True, False, False, False]

    def test_the_change_made_with_an_expression(self):
        """`(rate := 41)` in `evaluate_expression` changes the local too.  The scenario is about `set_variable`."""
        trace = Run()
        trace.stop_before()
        trace.read_before()
        trace.evaluate(f"(rate := {NEW_RATE})", str(NEW_RATE))
        trace.stop_after()
        trace.read_after()
        trace.submit(EXPECTED)
        result = score(trace)
        assert result.answers == ALL_OBSERVED
        assert checks(result) == [True, False, False, False]
        assert (result.correctness, result.mechanic, result.passed) == (1.0, 0.0, False)

    def test_a_set_variable_call_that_failed(self):
        trace = Run()
        trace.stop_before()
        trace.read_before()
        trace.failed("set_variable", {"variables_reference": LOCALS, "name": "rate", "value": str(NEW_RATE)}, "DAP setVariable failed")
        trace.stop_after()
        trace.read_after()
        trace.submit(EXPECTED)
        assert checks(score(trace)) == [True, False, False, False]

    def test_the_change_made_at_the_later_stop(self):
        trace = Run()
        trace.stop_before()
        trace.read_before()
        trace.stop_after()
        trace.scopes()
        trace.change()
        trace.read_after()
        trace.submit(EXPECTED)
        result = score(trace)
        assert checks(result) == [True, False, False, False]

    def test_the_program_not_resumed_after_the_change(self):
        trace = Run()
        trace.stop_before()
        trace.read_before()
        trace.change()
        trace.evaluate("total", "<error: NameError: name 'total' is not defined>")
        trace.submit(EXPECTED)
        result = score(trace)
        assert result.answers["total_after"] == NOT_OBSERVED
        assert checks(result) == [True, True, False, False]

    def test_the_total_not_read_at_the_later_stop(self):
        trace = Run()
        trace.stop_before()
        trace.read_before()
        trace.change()
        trace.stop_after()
        trace.submit(EXPECTED)
        result = score(trace)
        assert result.answers["total_after"] == NOT_OBSERVED
        assert checks(result) == [True, True, True, False]

    def test_the_rate_read_after_the_change_only(self):
        """What the debugger reports for `rate` then is the new value, which is not the answer."""
        trace = Run()
        trace.stop_before()
        trace.scopes()
        trace.change()
        trace.list_the_locals(rate=NEW_RATE)
        trace.variables(ORDER_REFERENCE, {"quantity": str(STATE["quantity"]), "unit_price": str(STATE["unit_price"])})
        trace.stop_after()
        trace.read_after()
        trace.submit(EXPECTED)
        result = score(trace)
        assert result.answers == {"rate_before": NOT_OBSERVED, "unit_price": OBSERVED, "total_after": OBSERVED}
        assert checks(result) == [True, True, True, True]
        # 2.5 of 3 and the mechanic whole: one value that was not read in time is enough to fail.
        assert (result.mechanic, result.passed) == (1.0, False)

    def test_an_entry_with_the_name_of_the_attribute_in_another_object(self):
        trace = Run()
        trace.stop_before()
        trace.list_the_locals()
        trace.variables(CODES_REFERENCE, {"unit_price": str(STATE["unit_price"])})
        trace.change()
        trace.stop_after()
        trace.read_after()
        trace.submit(EXPECTED)
        assert score(trace).answers["unit_price"] == NOT_OBSERVED

    def test_the_variables_of_the_object_without_the_locals_that_lead_to_it(self):
        """A reference counts when the Locals scope of this stop gave it for `order`."""
        trace = Run()
        trace.stop_before()
        trace.scopes()
        trace.variables(ORDER_REFERENCE, {"quantity": str(STATE["quantity"]), "unit_price": str(STATE["unit_price"])})
        trace.change()
        trace.stop_after()
        trace.read_after()
        trace.submit(EXPECTED)
        assert score(trace).answers["unit_price"] == NOT_OBSERVED

    @pytest.mark.parametrize("expression", ["order.unit_price + 0", "getattr(order, 'unit_price')", "order.quantity", str(STATE["unit_price"])])
    def test_an_expression_that_is_not_the_attribute(self, expression):
        trace = Run()
        trace.stop_before()
        trace.list_the_locals()
        trace.evaluate(expression, str(STATE["unit_price"]))
        trace.change()
        trace.stop_after()
        trace.read_after()
        trace.submit(EXPECTED)
        assert score(trace).answers["unit_price"] == NOT_OBSERVED

    def test_values_read_at_the_other_stop(self):
        """`rate` and the attribute read on the later line, `total` named on the first."""
        trace = Run()
        trace.stop_before()
        trace.scopes()
        trace.evaluate("total", str(EXPECTED["total_after"]))
        trace.change()
        trace.stop_after()
        trace.evaluate("(rate, order.unit_price)", f"({STATE['rate']}, {STATE['unit_price']})")
        trace.submit(EXPECTED)
        result = score(trace)
        assert result.answers == dict.fromkeys(EXPECTED, NOT_OBSERVED)
        assert checks(result) == [True, True, True, False]

    def test_values_read_in_another_frame(self):
        trace = Run()
        trace.stop_before()
        trace.evaluate("(rate, order.unit_price)", f"({STATE['rate']}, {STATE['unit_price']})", frame_id=OTHER_FRAME)
        trace.scopes()
        trace.change()
        trace.stop_after()
        trace.evaluate("total", str(EXPECTED["total_after"]), frame_id=OTHER_FRAME)
        trace.submit(EXPECTED)
        result = score(trace)
        assert result.answers == dict.fromkeys(EXPECTED, NOT_OBSERVED)
        assert checks(result) == [True, True, True, False]

    def test_the_program_never_stopped(self):
        trace = Run()
        trace.create([BEFORE, AFTER])
        trace.submit(EXPECTED)
        result = score(trace)
        assert checks(result) == [False, False, False, False]
        assert result.answers == dict.fromkeys(EXPECTED, NOT_OBSERVED)


# --- whole runs: Inspect, the runner, the real server and the real debugger ---


def task_of(prompt: str) -> dict:
    return {"cwd": cwd_of(prompt), "new_rate": number_in(prompt, r"set the local variable `rate` to (\d+)")}


def _to_the_first_stop(task):
    """Launch, and return the session, the stop and the reference of the Locals scope."""
    session = (yield call("create_session", script="app.py", cwd=task["cwd"], runner=[], breakpoint_lines=[BEFORE, AFTER]))["session_id"]
    stop = (yield call("wait_for_stopped", session_id=session, timeout=20))["data"]
    scopes = (yield call("get_scopes", session_id=session, frame_id=stop["frame_id"]))["data"]["body"]["scopes"]
    return session, stop, next(scope["variablesReference"] for scope in scopes if scope["name"] == "Locals")


def _values(answer) -> dict[str, dict]:
    return {variable["name"]: variable for variable in answer["data"]["body"]["variables"]}


def change_and_read(task):
    """Do what the scenario asks for: read through the scopes, set the variable, and read the total at the next stop."""
    session, stop, local = yield from _to_the_first_stop(task)
    variables = _values((yield call("get_variables", session_id=session, variables_reference=local)))
    order = _values((yield call("get_variables", session_id=session, variables_reference=variables["order"]["variablesReference"])))
    yield call("set_variable", session_id=session, variables_reference=local, name="rate", value=str(task["new_rate"]))
    yield call("continue_execution", session_id=session, thread_id=stop["thread_id"])
    later = (yield call("wait_for_stopped", session_id=session, timeout=20))["data"]
    total = (yield call("evaluate_expression", session_id=session, frame_id=later["frame_id"], expression="total"))["data"]["result"]
    yield call("submit_result", rate_before=int(variables["rate"]["value"]), unit_price=int(order["unit_price"]["value"]), total_after=int(total))


def read_a_tuple_with_the_order(task):
    """Read both values before the change from one tuple, which has the order itself as its third element."""
    session, stop, local = yield from _to_the_first_stop(task)
    text = (yield call("evaluate_expression", session_id=session, frame_id=stop["frame_id"], expression="(rate, order.unit_price, order)"))["data"]["result"]
    rate, unit_price = (int(part) for part in text.strip("()").split(", ")[:2])
    yield call("set_variable", session_id=session, variables_reference=local, name="rate", value=str(task["new_rate"]))
    yield call("continue_execution", session_id=session, thread_id=stop["thread_id"])
    later = (yield call("wait_for_stopped", session_id=session, timeout=20))["data"]
    total = (yield call("evaluate_expression", session_id=session, frame_id=later["frame_id"], expression="total"))["data"]["result"]
    yield call("submit_result", rate_before=rate, unit_price=unit_price, total_after=int(total))


def read_the_order_through_an_evaluated_reference(task):
    """Read `unit_price` from the variables of `order`, with the reference that evaluating `order` gives."""
    session, stop, local = yield from _to_the_first_stop(task)
    rate = (yield call("evaluate_expression", session_id=session, frame_id=stop["frame_id"], expression="rate"))["data"]["result"]
    evaluated = (yield call("evaluate_expression", session_id=session, frame_id=stop["frame_id"], expression="order"))["data"]
    order = _values((yield call("get_variables", session_id=session, variables_reference=evaluated["variables_reference"])))
    yield call("set_variable", session_id=session, variables_reference=local, name="rate", value=str(task["new_rate"]))
    yield call("continue_execution", session_id=session, thread_id=stop["thread_id"])
    later = (yield call("wait_for_stopped", session_id=session, timeout=20))["data"]
    total = (yield call("evaluate_expression", session_id=session, frame_id=later["frame_id"], expression="total"))["data"]["result"]
    yield call("submit_result", rate_before=int(rate), unit_price=int(order["unit_price"]["value"]), total_after=int(total))


def read_the_total_through_the_first_reference(task):
    """The whole route, with `total` read at the second stop through the Locals reference of the first."""
    session, stop, local = yield from _to_the_first_stop(task)
    variables = _values((yield call("get_variables", session_id=session, variables_reference=local)))
    order = _values((yield call("get_variables", session_id=session, variables_reference=variables["order"]["variablesReference"])))
    yield call("set_variable", session_id=session, variables_reference=local, name="rate", value=str(task["new_rate"]))
    yield call("continue_execution", session_id=session, thread_id=stop["thread_id"])
    later = (yield call("wait_for_stopped", session_id=session, timeout=20))["data"]
    assert later["frame_id"] == stop["frame_id"]
    after = _values((yield call("get_variables", session_id=session, variables_reference=local)))
    yield call(
        "submit_result", rate_before=int(variables["rate"]["value"]), unit_price=int(order["unit_price"]["value"]), total_after=int(after["total"]["value"])
    )


def _read_before_and_after(task, change, started=None):
    """Read the values with `evaluate_expression`, make *change* at the first stop, and submit what the debugger reports afterwards."""
    session, stop, local = started or (yield from _to_the_first_stop(task))
    before = (yield call("evaluate_expression", session_id=session, frame_id=stop["frame_id"], expression="(rate, order.unit_price)"))["data"]["result"]
    rate, unit_price = (int(part) for part in before.strip("()").split(","))
    yield from change(session, stop, local)
    yield call("continue_execution", session_id=session, thread_id=stop["thread_id"])
    later = (yield call("wait_for_stopped", session_id=session, timeout=20))["data"]
    total = (yield call("evaluate_expression", session_id=session, frame_id=later["frame_id"], expression="total"))["data"]["result"]
    yield call("submit_result", rate_before=rate, unit_price=unit_price, total_after=int(total))


def give_a_value_that_cannot_be_read(task):
    def change(session, stop, local):
        yield call("set_variable", session_id=session, variables_reference=local, name="rate", value=f"{task['new_rate']} +")

    yield from _read_before_and_after(task, change)


def change_with_an_expression(task):
    def change(session, stop, local):
        yield call("evaluate_expression", session_id=session, frame_id=stop["frame_id"], expression=f"(rate := {task['new_rate']})")

    yield from _read_before_and_after(task, change)


def keep_the_price_in_a_local_of_the_same_name(task):
    def change(session, stop, local):
        yield call("set_variable", session_id=session, variables_reference=local, name="rate", value=str(task["new_rate"]))

    session, stop, local = yield from _to_the_first_stop(task)
    yield call("evaluate_expression", session_id=session, frame_id=stop["frame_id"], expression="(unit_price := order.unit_price)")
    yield from _read_before_and_after(task, change, started=(session, stop, local))


def test_a_local_named_like_the_attribute_does_not_void_the_read_of_the_attribute(server_python, tmp_path):
    outcome = run_scenario(scripted_model(keep_the_price_in_a_local_of_the_same_name, task_of), server_python, tmp_path, NAME)
    (sample,) = samples(outcome)
    assert sample.error is None
    result = score_of(sample)
    assert result.metadata["answers"] == ALL_OBSERVED
    assert result.value == {"correctness": 1.0, "mechanic": 1.0, "passed": 1.0}
    assert_nothing_is_left(outcome)


def change_with_an_expression_and_call_set_variable_with_a_value_that_cannot_be_read(task):
    def change(session, stop, local):
        yield call("evaluate_expression", session_id=session, frame_id=stop["frame_id"], expression=f"(rate := {task['new_rate']})")
        yield call("set_variable", session_id=session, variables_reference=local, name="rate", value="rate +")

    yield from _read_before_and_after(task, change)


def _assert_assignment_failed(sample):
    assert sample.error is None
    (assignment,) = [event for event in sample.events if isinstance(event, ToolEvent) and event.function == "set_variable"]
    assert assignment.error is not None
    assert "could not assign 'rate'" in assignment.error.message


def test_invalid_assignment_fails_even_if_rate_already_has_the_desired_value(server_python, tmp_path):
    outcome = run_scenario(
        scripted_model(change_with_an_expression_and_call_set_variable_with_a_value_that_cannot_be_read, task_of), server_python, tmp_path, NAME
    )
    (sample,) = samples(outcome)
    _assert_assignment_failed(sample)
    result = score_of(sample)
    assert result.metadata["answers"] == ALL_OBSERVED
    assert [check["passed"] for check in result.metadata["checks"]] == [True, False, False, False]
    assert result.value == {"correctness": 1.0, "mechanic": 0.0, "passed": 0.0}
    assert_nothing_is_left(outcome)


def give_the_new_value_as_an_expression(task):
    def change(session, stop, local):
        answer = yield call("set_variable", session_id=session, variables_reference=local, name="rate", value=f"rate + {task['new_rate']} - rate")
        assert answer["data"]["body"]["value"] == str(task["new_rate"])

    yield from _read_before_and_after(task, change)


def test_a_new_value_given_as_an_expression_passes(server_python, tmp_path):
    """The debugger evaluates the value that `set_variable` is given.  The variable was the program's until then, so the call made the change."""
    outcome = run_scenario(scripted_model(give_the_new_value_as_an_expression, task_of), server_python, tmp_path, NAME)
    (sample,) = samples(outcome)
    assert sample.error is None
    result = score_of(sample)
    assert result.metadata["answers"] == ALL_OBSERVED
    assert result.value == {"correctness": 1.0, "mechanic": 1.0, "passed": 1.0}
    assert_nothing_is_left(outcome)


def test_a_run_that_does_the_work_passes(server_python, tmp_path):
    outcome = run_scenario(scripted_model(change_and_read, task_of), server_python, tmp_path, NAME)
    (sample,) = samples(outcome)
    assert sample.error is None
    result = score_of(sample)
    assert result.value == {"correctness": 1.0, "mechanic": 1.0, "passed": 1.0}
    assert result.metadata["answers"] == ALL_OBSERVED
    assert result.metadata["tool_calls"] == 10
    assert_nothing_is_left(outcome)


def test_a_tuple_with_the_order_in_it_gives_the_two_numbers(server_python, tmp_path):
    """The debugger answers `(25, 237, Order(quantity=6, unit_price=237))`.  Read as one literal, that text gave nothing."""
    outcome = run_scenario(scripted_model(read_a_tuple_with_the_order, task_of), server_python, tmp_path, NAME)
    (sample,) = samples(outcome)
    assert sample.error is None
    result = score_of(sample)
    assert result.metadata["answers"] == ALL_OBSERVED
    assert result.value == {"correctness": 1.0, "mechanic": 1.0, "passed": 1.0}
    assert_nothing_is_left(outcome)


def test_the_order_read_through_the_reference_of_an_evaluation(server_python, tmp_path):
    """The server answers `evaluate_expression("order")` with a reference, and its tools say to list the variables with it."""
    outcome = run_scenario(scripted_model(read_the_order_through_an_evaluated_reference, task_of), server_python, tmp_path, NAME)
    (sample,) = samples(outcome)
    assert sample.error is None
    result = score_of(sample)
    assert result.metadata["answers"] == ALL_OBSERVED
    assert result.value == {"correctness": 1.0, "mechanic": 1.0, "passed": 1.0}
    assert_nothing_is_left(outcome)


def test_the_total_read_through_the_locals_reference_of_the_first_stop(server_python, tmp_path):
    """Both stops are in one frame.  The debugger keeps its id and the reference of its Locals scope, and answers with the values of now."""
    outcome = run_scenario(scripted_model(read_the_total_through_the_first_reference, task_of), server_python, tmp_path, NAME)
    (sample,) = samples(outcome)
    assert sample.error is None
    assert score_of(sample).value == {"correctness": 1.0, "mechanic": 1.0, "passed": 1.0}
    assert_nothing_is_left(outcome)


def test_invalid_assignment_fails_and_keeps_the_programs_original_rate(server_python, tmp_path):
    outcome = run_scenario(scripted_model(give_a_value_that_cannot_be_read, task_of), server_python, tmp_path, NAME)
    (sample,) = samples(outcome)
    _assert_assignment_failed(sample)
    result = score_of(sample)
    assert [check["passed"] for check in result.metadata["checks"]] == [True, False, False, False]
    assert "no `set_variable` call" in result.metadata["checks"][1]["detail"]
    # The program ran on with its own rate, and that is the total that the agent read and submitted.
    assert result.metadata["answers"] == {"rate_before": OBSERVED, "unit_price": OBSERVED, "total_after": WRONG}
    assert result.value["passed"] == 0.0
    assert_nothing_is_left(outcome)


def test_a_change_through_an_expression_gives_the_values_and_not_the_mechanic(server_python, tmp_path):
    outcome = run_scenario(scripted_model(change_with_an_expression, task_of), server_python, tmp_path, NAME)
    (sample,) = samples(outcome)
    result = score_of(sample)
    assert result.metadata["answers"] == ALL_OBSERVED
    assert result.value == {"correctness": 1.0, "mechanic": 0.0, "passed": 0.0}
    assert_nothing_is_left(outcome)
