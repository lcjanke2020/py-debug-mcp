from debug_evals.scoring.breakpoints import breakpoint_state, options_at
from debug_evals.scoring.trace import ToolCall
from tests.traces import LOOP, OTHER_FILE, PROGRAM, START, Trace


def state_at_the_end(trace: Trace):
    return breakpoint_state(trace.calls, trace.session, len(trace.calls))


def test_the_session_starts_with_the_lines_given_to_create_session():
    trace = Trace()
    trace.create([START])
    state = state_at_the_end(trace)
    assert options_at(state, PROGRAM, START) == {}
    assert options_at(state, PROGRAM, LOOP) is None


def test_a_condition_belongs_to_its_line():
    trace = Trace()
    trace.create([START])
    trace.add_breakpoints([LOOP], conditions={str(LOOP): "index == 7"})
    state = state_at_the_end(trace)
    assert options_at(state, PROGRAM, LOOP) == {"condition": "index == 7"}
    assert options_at(state, PROGRAM, START) == {}


def test_the_state_is_the_one_before_the_given_position():
    trace = Trace()
    trace.create([START])
    position = len(trace.calls)
    trace.add_breakpoints([LOOP], conditions={str(LOOP): "index == 7"})
    assert options_at(breakpoint_state(trace.calls, trace.session, position), PROGRAM, LOOP) is None


def test_options_given_later_replace_all_options_of_the_line():
    trace = Trace()
    trace.create([START])
    trace.add_breakpoints([LOOP], conditions={str(LOOP): "index == 7"})
    trace.add_breakpoints([LOOP], hit_conditions={str(LOOP): "3"})
    assert options_at(state_at_the_end(trace), PROGRAM, LOOP) == {"hit_condition": "3"}


def test_a_line_added_again_without_options_keeps_them():
    trace = Trace()
    trace.create([START])
    trace.add_breakpoints([LOOP], conditions={str(LOOP): "index == 7"})
    trace.add_breakpoints([LOOP, LOOP + 1])
    state = state_at_the_end(trace)
    assert options_at(state, PROGRAM, LOOP) == {"condition": "index == 7"}
    assert options_at(state, PROGRAM, LOOP + 1) == {}


def test_options_may_be_given_for_a_line_that_already_has_a_breakpoint():
    trace = Trace()
    trace.create([START])
    trace.add_breakpoints([LOOP])
    trace.add_breakpoints([], conditions={str(LOOP): "index == 7"})
    assert options_at(state_at_the_end(trace), PROGRAM, LOOP) == {"condition": "index == 7"}


def test_a_removed_line_loses_its_options():
    trace = Trace()
    trace.create([START])
    trace.add_breakpoints([LOOP], conditions={str(LOOP): "index == 7"})
    trace.remove_breakpoints([LOOP])
    assert options_at(state_at_the_end(trace), PROGRAM, LOOP) is None
    trace.add_breakpoints([LOOP])
    assert options_at(state_at_the_end(trace), PROGRAM, LOOP) == {}


def test_the_key_of_an_option_is_read_as_the_server_reads_it():
    """The server takes the line of an option with `int`, which allows spaces around the digits."""
    trace = Trace()
    trace.create([START])
    trace.add_breakpoints([LOOP], conditions={f" {LOOP} ": "index == 7"})
    assert options_at(state_at_the_end(trace), PROGRAM, LOOP) == {"condition": "index == 7"}
    trace.add_breakpoints([LOOP], conditions={"the loop": "index == 8"})
    assert options_at(state_at_the_end(trace), PROGRAM, LOOP) == {"condition": "index == 7"}


def test_a_condition_in_another_file_is_not_on_this_file():
    trace = Trace()
    trace.create([START])
    trace.add_breakpoints([LOOP], conditions={str(LOOP): "index == 7"}, file=OTHER_FILE)
    state = state_at_the_end(trace)
    assert options_at(state, PROGRAM, LOOP) is None
    assert options_at(state, OTHER_FILE, LOOP) == {"condition": "index == 7"}


def test_a_condition_for_the_same_line_number_of_another_file_leaves_this_file_alone():
    trace = Trace()
    trace.create([START])
    trace.add_breakpoints([LOOP])
    trace.add_breakpoints([LOOP], conditions={str(LOOP): "index == 7"}, file=OTHER_FILE)
    state = state_at_the_end(trace)
    assert options_at(state, PROGRAM, LOOP) == {}
    assert options_at(state, OTHER_FILE, LOOP) == {"condition": "index == 7"}


def test_a_failed_call_changes_nothing():
    trace = Trace()
    trace.create([START])
    trace.add_breakpoints([LOOP])
    trace.failed("add_breakpoints", {"lines": [LOOP], "conditions": {str(LOOP): "index == 7"}}, "Session not found")
    trace.failed("remove_breakpoints", {"lines": [START]}, "Session not found")
    state = state_at_the_end(trace)
    assert options_at(state, PROGRAM, LOOP) == {}
    assert options_at(state, PROGRAM, START) == {}


def test_another_session_has_its_own_breakpoints():
    one, two = Trace("one"), Trace("two")
    one.create([START])
    two.create([START])
    two.add_breakpoints([LOOP], conditions={str(LOOP): "index == 7"})
    calls = [*one.calls, *two.calls]
    assert options_at(breakpoint_state(calls, "one", len(calls)), PROGRAM, LOOP) is None
    assert options_at(breakpoint_state(calls, "two", len(calls)), PROGRAM, LOOP) == {"condition": "index == 7"}


def test_only_add_breakpoints_sets_options():
    """A stray `conditions` argument on another breakpoint tool sets nothing."""
    trace = Trace()
    trace.create([START])
    trace.add_breakpoints([LOOP, LOOP + 1])
    trace.remove_breakpoints([LOOP + 1])
    arguments = dict(trace.calls[-1].arguments)
    trace.calls[-1] = ToolCall("remove_breakpoints", {**arguments, "conditions": {str(LOOP): "index == 7"}}, trace.calls[-1].answer)
    assert options_at(state_at_the_end(trace), PROGRAM, LOOP) == {}
