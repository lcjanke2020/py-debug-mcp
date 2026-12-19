"""The evidence rules by themselves: what each one takes as an observation, on small hand-written traces."""

import pytest

from debug_evals.scoring.evidence import AnyOf, BreakpointLines, FrameNames, FunctionName, Place, Variable, Watch
from debug_evals.scoring.score import credited_timeline
from debug_evals.scoring.trace import Timeline, ToolCall
from tests.builder import FRAME, GLOBALS, LOCALS, OUTER_FRAME, TraceBuilder


PROGRAM = "/work/program/app.py"
HELPER = "/work/program/helper.py"
LINE = 12
ORDER = 40
STACK = ["inner", "middle", "main", "<module>"]


def paused(function: str = "inner", *, line: int = LINE, file: str = PROGRAM) -> TraceBuilder:
    """A session that is paused once."""
    trace = TraceBuilder(PROGRAM)
    trace.create([line])
    trace.stopped(line, function=function, file=file)
    return trace


def timeline_of(trace: TraceBuilder) -> Timeline:
    """The timeline as the scorer builds it.  Without a submission every call counts."""
    trace.submit({})
    return credited_timeline(trace.calls)[0]


def read_stack(trace: TraceBuilder, names: list[str]) -> None:
    trace.stack([(name, PROGRAM) for name in names])


class TestFunctionName:
    RULE = FunctionName(Place(PROGRAM))

    def test_the_function_that_the_stop_names(self):
        assert self.RULE.observed("inner", timeline_of(paused("inner")))
        assert not self.RULE.observed("middle", timeline_of(paused("inner")))

    def test_the_top_frame_of_a_stack_trace_and_no_frame_below_it(self):
        trace = paused("inner")
        read_stack(trace, STACK)
        timeline = timeline_of(trace)
        assert self.RULE.observed("inner", timeline)
        assert not self.RULE.observed("middle", timeline)
        assert not self.RULE.observed("main", timeline)

    def test_the_top_frame_of_a_partial_stack(self):
        trace = paused("different")
        trace.stack([(name, PROGRAM) for name in STACK], frame_count=1)
        assert self.RULE.observed("inner", timeline_of(trace))

    def test_a_stop_in_another_place_names_nothing(self):
        rule = FunctionName(Place(PROGRAM, line=LINE + 1))
        assert not rule.observed("inner", timeline_of(paused("inner")))
        assert not FunctionName(Place(HELPER)).observed("inner", timeline_of(paused("inner")))


class TestFrameNames:
    RULE = FrameNames(Place(PROGRAM, function="inner"))

    def test_the_names_of_a_stack_trace_in_its_order(self):
        trace = paused()
        read_stack(trace, STACK)
        assert self.RULE.observed(STACK, timeline_of(trace))

    def test_the_stop_alone_is_no_source_even_for_a_stack_of_one_frame(self):
        assert not FrameNames(Place(PROGRAM)).observed(["inner"], timeline_of(paused("inner")))

    def test_the_same_names_in_another_order(self):
        trace = paused()
        read_stack(trace, ["inner", "main", "middle", "<module>"])
        assert not self.RULE.observed(STACK, timeline_of(trace))

    def test_a_stack_with_more_frames_or_fewer(self):
        deeper = paused()
        read_stack(deeper, [*STACK, "runner"])
        assert not self.RULE.observed(STACK, timeline_of(deeper))
        shorter = paused()
        read_stack(shorter, STACK[:-1])
        assert not self.RULE.observed(STACK, timeline_of(shorter))

    def test_a_stack_trace_that_was_read_at_another_stop(self):
        trace = paused("middle", line=LINE + 5)
        read_stack(trace, STACK)
        assert not self.RULE.observed(STACK, timeline_of(trace))

    @pytest.mark.parametrize(("end", "observed"), [(None, False), (len(STACK), True), (len(STACK) + 1, False)])
    def test_without_a_total_the_next_page_must_be_empty(self, end, observed):
        trace = paused()
        read_stack(trace, STACK)
        del trace.calls[-1].data["body"]["totalFrames"]
        if end is not None:
            trace.stack([(name, PROGRAM) for name in STACK], start_frame=end)
            del trace.calls[-1].data["body"]["totalFrames"]
        timeline = timeline_of(trace)
        assert self.RULE.observed(STACK, timeline) is observed

    def test_a_frame_without_a_name_spoils_the_trace(self):
        trace = paused()
        read_stack(trace, STACK)
        timeline = timeline_of(trace)
        frames = timeline.stops[0].calls[-1][1].data["body"]["stackFrames"]
        del frames[1]["name"]
        assert not self.RULE.observed(STACK, timeline)
        assert not self.RULE.observed([STACK[0], *STACK[2:]], timeline)


class TestBreakpointLines:
    RULE = BreakpointLines(PROGRAM)

    def listed(self, inventory: dict[str, list[int]]) -> Timeline:
        trace = paused()
        trace.list_breakpoints(inventory)
        return timeline_of(trace)

    def test_the_lines_of_the_file_in_any_order(self):
        assert self.RULE.observed([12, 20], self.listed({PROGRAM: [20, 12]}))
        assert self.RULE.observed([20, 12], self.listed({PROGRAM: [12, 20], HELPER: [3]}))

    def test_the_lines_under_another_file(self):
        assert not self.RULE.observed([12, 20], self.listed({HELPER: [12, 20]}))
        assert not self.RULE.observed([12, 20], self.listed({PROGRAM: [12], HELPER: [12, 20]}))

    def test_a_listing_with_fewer_lines_or_more(self):
        assert not self.RULE.observed([12, 20], self.listed({PROGRAM: [12]}))
        assert not self.RULE.observed([12, 20], self.listed({PROGRAM: [12, 20, 31]}))
        assert not self.RULE.observed([12, 20], self.listed({PROGRAM: []}))

    def test_the_answers_of_the_calls_that_set_breakpoints_are_no_listing(self):
        trace = paused()
        trace.add_breakpoints([20])
        assert not self.RULE.observed([12, 20], timeline_of(trace))

    def test_a_listing_counts_whenever_it_was_made_and_in_whichever_session(self):
        other = TraceBuilder(PROGRAM, "session-0")
        other.create([12])
        other.add_breakpoints([20])
        other.list_breakpoints()
        trace = TraceBuilder(PROGRAM)
        trace.calls = other.calls
        trace.create([12])
        assert self.RULE.observed([12, 20], timeline_of(trace))


class TestLocalsReference:
    """Which `get_scopes` call makes a reference the Locals of the stopped frame."""

    RULE = Variable("total", Place(PROGRAM, line=LINE))

    def test_listed_at_an_earlier_stop_in_the_same_frame(self):
        """A frame keeps its id and its references, and the debugger answers with the values of now."""
        trace = paused(line=LINE - 2)
        trace.scopes()
        trace.resume()
        trace.stopped(LINE, function="inner")
        trace.variables(LOCALS, {"total": "7"})
        assert self.RULE.observed(7, timeline_of(trace))

    def test_listed_for_the_frame_of_an_earlier_stop_in_another_function(self):
        trace = TraceBuilder(PROGRAM)
        trace.create([LINE])
        trace.stopped(LINE - 2, function="main", frame_id=OUTER_FRAME)
        trace.scopes()
        trace.resume()
        trace.stopped(LINE, function="inner")
        trace.variables(LOCALS, {"total": "7"})
        assert not self.RULE.observed(7, timeline_of(trace))

    def test_listed_at_this_stop_for_the_frame_of_the_caller(self):
        trace = paused()
        trace.scopes(frame_id=OUTER_FRAME)
        trace.variables(LOCALS, {"total": "7"})
        assert not self.RULE.observed(7, timeline_of(trace))

    def test_listed_in_another_session_or_never(self):
        other = TraceBuilder(PROGRAM, "session-0")
        other.create([LINE])
        other.stopped(LINE, function="inner")
        other.scopes()
        trace = paused()
        trace.variables(LOCALS, {"total": "7"})
        assert not self.RULE.observed(7, timeline_of(trace))
        trace.calls[:0] = other.calls
        assert not self.RULE.observed(7, timeline_of(trace))


class TestAttribute:
    """`order.unit_price`: the attribute of a local."""

    RULE = Variable("order.unit_price", Place(PROGRAM, line=LINE))

    def test_from_the_variables_of_the_owner_that_the_locals_scope_lists(self):
        trace = paused()
        trace.scopes()
        trace.variables(LOCALS, {"order": ("Order(...)", ORDER)})
        trace.variables(ORDER, {"quantity": "3", "unit_price": "250"})
        assert self.RULE.observed(250, timeline_of(trace))

    def test_an_owner_of_that_name_in_another_scope(self):
        trace = paused()
        trace.scopes()
        trace.variables(GLOBALS, {"order": ("Order(...)", ORDER)})
        trace.variables(ORDER, {"quantity": "3", "unit_price": "250"})
        assert not self.RULE.observed(250, timeline_of(trace))

    def test_the_variables_of_another_object(self):
        trace = paused()
        trace.scopes()
        trace.variables(LOCALS, {"order": ("Order(...)", ORDER), "other": ("Order(...)", ORDER + 1)})
        trace.variables(ORDER + 1, {"quantity": "3", "unit_price": "250"})
        assert not self.RULE.observed(250, timeline_of(trace))

    def test_the_owner_listed_at_an_earlier_stop_only(self):
        """The reference of the owner names an object.  The variable may hold another one by now, so the owner is listed again."""
        for listed_again in (False, True):
            trace = paused(line=LINE - 2)
            trace.scopes()
            trace.variables(LOCALS, {"order": ("Order(...)", ORDER)})
            trace.resume()
            trace.stopped(LINE, function="inner")
            if listed_again:
                trace.variables(LOCALS, {"order": ("Order(...)", ORDER)})
            trace.variables(ORDER, {"quantity": "3", "unit_price": "250"})
            assert self.RULE.observed(250, timeline_of(trace)) == listed_again

    def test_from_the_variables_of_the_owner_that_an_evaluation_gave(self):
        """`evaluate_expression("order")` names the object in `data.variables_reference`, with no scope listed."""
        trace = paused()
        trace.evaluate("order", "Order(...)", reference=ORDER)
        trace.variables(ORDER, {"quantity": "3", "unit_price": "250"})
        assert self.RULE.observed(250, timeline_of(trace))

    @pytest.mark.parametrize("expression", ["other", "order or other", "(order, other)", "[order][0]", "order.copy()", "order.unit_price", "order +"])
    def test_the_reference_of_another_expression_than_the_owner(self, expression):
        trace = paused()
        trace.evaluate(expression, "Order(...)", reference=ORDER)
        trace.variables(ORDER, {"quantity": "3", "unit_price": "250"})
        assert not self.RULE.observed(250, timeline_of(trace))

    @pytest.mark.parametrize("reference", [None, 0, -1, True, "40"])
    def test_an_evaluation_of_the_owner_that_names_no_object(self, reference):
        trace = paused()
        data = {"result": "Order(...)"} if reference is None else {"result": "Order(...)", "variables_reference": reference}
        trace.calls.append(ToolCall("evaluate_expression", {"session_id": trace.session, "frame_id": FRAME, "expression": "order"}, {"ok": True, "data": data}))
        trace.variables(ORDER, {"quantity": "3", "unit_price": "250"})
        assert not self.RULE.observed(250, timeline_of(trace))

    def test_the_owner_evaluated_in_another_frame_or_at_an_earlier_stop(self):
        caller = paused()
        caller.evaluate("order", "Order(...)", frame_id=OUTER_FRAME, reference=ORDER)
        caller.variables(ORDER, {"quantity": "3", "unit_price": "250"})
        assert not self.RULE.observed(250, timeline_of(caller))
        for evaluated_again in (False, True):
            trace = paused(line=LINE - 2)
            trace.evaluate("order", "Order(...)", reference=ORDER)
            trace.resume()
            trace.stopped(LINE, function="inner")
            if evaluated_again:
                trace.evaluate("order", "Order(...)", reference=ORDER)
            trace.variables(ORDER, {"quantity": "3", "unit_price": "250"})
            assert self.RULE.observed(250, timeline_of(trace)) == evaluated_again

    def test_the_owner_evaluated_and_then_assigned_by_the_agent(self):
        trace = paused()
        trace.evaluate("order", "Order(...)", reference=ORDER)
        trace.evaluate("(order := Order(3, 250))", "Order(...)", reference=ORDER + 1)
        trace.variables(ORDER, {"quantity": "3", "unit_price": "250"})
        trace.variables(ORDER + 1, {"quantity": "3", "unit_price": "250"})
        assert not self.RULE.observed(250, timeline_of(trace))

    def test_an_entry_of_the_attributes_name_in_the_locals_scope_itself(self):
        trace = paused()
        trace.scopes()
        trace.variables(LOCALS, {"order": ("Order(...)", ORDER), "unit_price": "250"})
        assert not self.RULE.observed(250, timeline_of(trace))

    def test_evaluated_as_the_attribute_and_not_as_a_name_that_ends_the_same(self):
        attribute = paused()
        attribute.evaluate("order.unit_price", "250")
        assert self.RULE.observed(250, timeline_of(attribute))
        for expression in ("unit_price", "other.unit_price", "order.unit_price + 0", "getattr(order, 'unit_price')"):
            trace = paused()
            trace.evaluate(expression, "250")
            assert not self.RULE.observed(250, timeline_of(trace)), expression

    @pytest.mark.parametrize(
        ("tool", "arguments"),
        [
            ("set_variable", {"variables_reference": ORDER, "name": "unit_price", "value": "250"}),
            ("set_variable", {"variables_reference": LOCALS, "name": "order", "value": "Order(3, 250)"}),
            ("evaluate_expression", {"frame_id": FRAME, "expression": "(order := Order(3, 250))"}),
            ("evaluate_expression", {"frame_id": FRAME, "expression": "order.unit_price = 250"}),
            # Another name may stand for the same order.
            ("evaluate_expression", {"frame_id": FRAME, "expression": "other.unit_price = 250"}),
            # `set_variable` does not say whether its name is a local or an attribute.
            ("set_variable", {"variables_reference": LOCALS, "name": "unit_price", "value": "250"}),
        ],
    )
    def test_an_attribute_or_an_owner_that_the_agent_assigned_itself(self, tool, arguments):
        trace = paused()
        trace.scopes()
        trace.variables(LOCALS, {"order": ("Order(...)", ORDER)})
        trace.calls.append(ToolCall(tool, {"session_id": trace.session, **arguments}, {"ok": True, "data": {}}))
        trace.variables(ORDER, {"quantity": "3", "unit_price": "250"})
        trace.evaluate("order.unit_price", "250")
        assert not self.RULE.observed(250, timeline_of(trace))

    @pytest.mark.parametrize("expression", ["(unit_price := order.unit_price)", "unit_price = 250", "(order_unit_price := 250)", "import os as unit_price"])
    def test_a_local_with_the_name_of_the_attribute_that_the_agent_assigned(self, expression):
        """The local `unit_price` is not the attribute `order.unit_price`, which is as the program left it."""
        trace = paused()
        trace.scopes()
        trace.variables(LOCALS, {"order": ("Order(...)", ORDER)})
        trace.evaluate(expression, "250")
        trace.variables(ORDER, {"quantity": "3", "unit_price": "250"})
        assert self.RULE.observed(250, timeline_of(trace))
        trace = paused()
        trace.evaluate(expression, "250")
        trace.evaluate("order.unit_price", "250")
        assert self.RULE.observed(250, timeline_of(trace))

    def test_another_attribute_that_the_agent_assigned_and_the_attribute_read_before(self):
        other = paused()
        other.set_variable("quantity", "4", reference=ORDER)
        other.evaluate("order.unit_price", "250")
        assert self.RULE.observed(250, timeline_of(other))
        before = paused()
        before.evaluate("order.unit_price", "250")
        before.set_variable("unit_price", "1", reference=ORDER)
        assert self.RULE.observed(250, timeline_of(before))

    def test_as_an_element_of_a_tuple(self):
        trace = paused()
        trace.evaluate("(order.quantity, order.unit_price)", "(3, 250)")
        timeline = timeline_of(trace)
        assert self.RULE.observed(250, timeline)
        assert not self.RULE.observed(3, timeline)


class TestALocalAndAnAttributeOfTheSameName:
    """`rate` is a local.  `other.rate = 5` writes the attribute of an object, and the local is as the program left it."""

    RULE = Variable("rate", Place(PROGRAM, line=LINE))

    @pytest.mark.parametrize("expression", ["other.rate = 5", "del other.rate", "order.rate.rate = 5"])
    def test_the_local_after_the_attribute_was_assigned(self, expression):
        trace = paused()
        trace.evaluate(expression, "5")
        trace.evaluate("rate", "5")
        assert self.RULE.observed(5, timeline_of(trace))

    @pytest.mark.parametrize("expression", ["(rate := 5)", "rate = 5", "rate, other.rate = 5, 6"])
    def test_the_local_after_the_local_was_assigned(self, expression):
        trace = paused()
        trace.evaluate(expression, "5")
        trace.evaluate("rate", "5")
        assert not self.RULE.observed(5, timeline_of(trace))

    def test_the_local_after_set_variable_in_an_object(self):
        """`set_variable` names a variable and a place.  The rule does not read the place, so the name counts as both."""
        trace = paused()
        trace.set_variable("rate", "5", reference=ORDER)
        trace.evaluate("rate", "5")
        assert not self.RULE.observed(5, timeline_of(trace))

    def test_a_watch_follows_the_same_rule(self):
        watch = Watch("reading - order.peak", Place(PROGRAM, line=LINE))
        for expression, counts in (
            ("(peak := 0)", True),
            ("order.peak = 0", False),
            ("(order := other)", False),
            ("(reading := 0)", False),
            ("other.reading = 0", True),
        ):
            trace = paused()
            trace.evaluate(expression, "0")
            trace.evaluate_watches({"reading - order.peak": "7"})
            assert watch.observed(7, timeline_of(trace)) == counts, expression


class TestAnyOf:
    PLACE = Place(PROGRAM, function="inner")
    RULE = AnyOf((Variable("total", PLACE), Watch("total", PLACE)))

    def test_each_rule_is_enough_by_itself(self):
        evaluated = paused()
        evaluated.evaluate("total", "7")
        assert self.RULE.observed(7, timeline_of(evaluated))
        watched = paused()
        watched.add_watch("total")
        watched.evaluate_watches({"total": "7"})
        assert self.RULE.observed(7, timeline_of(watched))

    def test_what_no_rule_takes_is_not_taken(self):
        trace = paused()
        trace.evaluate("total + 0", "7")
        trace.add_watch("total * 1")
        trace.evaluate_watches({"total * 1": "7"})
        timeline = timeline_of(trace)
        assert not self.RULE.observed(7, timeline)
        assert list(self.RULE.reported_at(timeline.stops[0])) == []

    def test_it_reports_what_each_rule_reports(self):
        trace = paused()
        trace.evaluate("total", "7")
        trace.add_watch("total")
        trace.evaluate_watches({"total": "8"})
        assert list(self.RULE.reported_at(timeline_of(trace).stops[0])) == ["7", "8"]
