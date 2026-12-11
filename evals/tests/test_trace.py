import pytest

from debug_evals.scoring.trace import ToolCall, build_timeline, parse_answer, split_at_submission, written_names
from tests.traces import EXPECTED, LOOP, OTHER_FILE, PROGRAM, START, WATCH, Trace, good_run


class TestParseAnswer:
    def test_a_success_is_returned_as_it_is(self):
        assert parse_answer('{"ok": true, "data": {"result": "12"}}') == {"ok": True, "data": {"result": "12"}}

    def test_anything_else_is_not_an_answer(self):
        assert parse_answer('{"ok": false, "error": "Session not found"}') is None
        assert parse_answer('{"data": {"result": "12"}}') is None
        assert parse_answer('{"ok": "true"}') is None
        assert parse_answer("[1, 2]") is None
        assert parse_answer("Tool 'evaluate_expression' timed out before completing.") is None
        assert parse_answer("") is None


class TestToolCall:
    def test_create_session_has_its_session_in_the_answer(self):
        created = ToolCall("create_session", {"script": "app.py"}, {"ok": True, "session_id": "abc", "data": {}})
        failed = ToolCall("create_session", {"script": "app.py"}, None, error="boom")
        assert created.session_id == "abc"
        assert failed.session_id is None

    def test_other_tools_have_it_in_their_arguments(self):
        assert ToolCall("get_status", {"session_id": "abc"}, {"ok": True}).session_id == "abc"
        assert ToolCall("health_check", {}, {"ok": True}).session_id is None

    def test_data_of_a_failed_call_is_empty(self):
        assert ToolCall("get_status", {"session_id": "abc"}, None).data == {}
        assert ToolCall("continue_execution", {"session_id": "abc"}, {"ok": True}).data == {}


class TestSplitAtSubmission:
    def test_without_a_submission_every_call_counts(self):
        trace = good_run()
        credited, submission = split_at_submission(trace.calls)
        assert credited == trace.calls
        assert submission is None

    def test_the_calls_before_the_submission_count(self):
        trace = good_run()
        before = list(trace.calls)
        trace.submit_the_expected()
        credited, submission = split_at_submission(trace.calls)
        assert credited == before
        assert submission == EXPECTED

    def test_a_call_after_the_submission_does_not_count(self):
        trace = good_run()
        before = list(trace.calls)
        trace.submit_the_expected()
        trace.evaluate("checksum", str(EXPECTED["checksum"]))
        credited, _ = split_at_submission(trace.calls)
        assert credited == before

    def test_a_call_in_the_turn_of_the_submission_does_not_count(self):
        trace = Trace()
        trace.stop_at_the_start()
        trace.stop_in_the_iteration()
        before = list(trace.calls)
        trace.evaluate("checksum", str(EXPECTED["checksum"]))
        trace.submit(EXPECTED, same_turn=True)
        trace.evaluate("peak", str(EXPECTED["peak"]), same_turn=True)
        credited, submission = split_at_submission(trace.calls)
        assert credited == before
        assert submission == EXPECTED

    def test_a_submission_that_failed_is_not_the_submission(self):
        trace = good_run()
        trace.calls.append(ToolCall("submit_result", {"checksum": 1}, None, error="'peak' is a required property", turn="rejected"))
        trace.submit_the_expected()
        credited, submission = split_at_submission(trace.calls)
        assert submission == EXPECTED
        assert len(credited) == len(trace.calls) - 1


class TestTimeline:
    def test_a_stop_knows_what_led_to_it_and_what_was_called_there(self):
        trace = good_run()
        timeline = build_timeline(trace.calls)
        first, second = timeline.stops

        assert (first.line, first.function, first.resumed_at) == (START, "main", None)
        assert [call.tool for _, call in first.calls] == ["add_breakpoints", "add_watch"]

        assert (second.line, second.function, second.reason) == (LOOP, "fold", "breakpoint")
        assert second.resumed_at is not None
        assert trace.calls[second.resumed_at].tool == "continue_execution"
        assert trace.calls[second.reported_at].tool == "wait_for_stopped"
        assert [call.arguments["expression"] for _, call in second.calls] == ["checksum", "peak"]
        assert second.watches == ({"expression": WATCH, "result": str(EXPECTED["watch_value"])},)

    def test_a_call_while_the_program_runs_belongs_to_no_stop(self):
        trace = Trace()
        trace.stop_at_the_start()
        trace.resume()
        trace.evaluate("checksum", "1")
        trace.stopped(LOOP)
        timeline = build_timeline(trace.calls)
        assert [len(stop.calls) for stop in timeline.stops] == [0, 0]

    def test_a_failed_call_is_not_in_the_timeline(self):
        trace = Trace()
        trace.stop_at_the_start()
        trace.failed("continue_execution", {"thread_id": 99}, "Thread not found")
        trace.failed("evaluate_expression", {"expression": "checksum", "frame_id": 2}, "timed out")
        trace.evaluate("start", "17")
        (stop,) = build_timeline(trace.calls).stops
        # The failed resume did not end the pause, and the failed evaluation observed nothing.
        assert [call.arguments["expression"] for _, call in stop.calls] == ["start"]

    def test_a_wait_that_times_out_is_not_a_stop(self):
        trace = Trace()
        trace.stop_at_the_start()
        trace._ok("wait_for_stopped", {"timeout": 1}, {"status": "timeout"})  # noqa: SLF001
        assert len(build_timeline(trace.calls).stops) == 1

    def test_nothing_is_observed_after_the_program_has_ended_or_the_session_was_terminated(self):
        ended, terminated = Trace("ended"), Trace("terminated")
        ended.stop_at_the_start()
        ended.resume()
        ended.exited()
        ended.evaluate("checksum", "1")
        terminated.stop_at_the_start()
        terminated.terminate()
        terminated.evaluate("checksum", "1")
        for trace in (ended, terminated):
            (stop,) = build_timeline(trace.calls).stops
            assert stop.calls == []

    def test_a_jump_ends_the_pause_and_the_next_wait_reports_a_new_stop(self):
        trace = Trace()
        trace.stop_at_the_start()
        trace._ok("goto", {"thread_id": 1, "target_id": 7})  # noqa: SLF001
        trace.evaluate("start", "17")
        trace.stopped(LOOP, reason="goto")
        trace.evaluate("checksum", "17")
        first, second = build_timeline(trace.calls).stops
        assert first.calls == []
        assert second.reason == "goto"
        assert second.resumed_at is not None
        assert trace.calls[second.resumed_at].tool == "goto"
        assert [call.arguments["expression"] for _, call in second.calls] == ["checksum"]

    @pytest.mark.parametrize("tool", ["continue_execution", "step_over", "step_in", "step_out"])
    def test_every_resume_tool_ends_the_pause(self, tool):
        trace = Trace()
        trace.stop_at_the_start()
        trace.resume(tool)
        trace.evaluate("start", "17")
        (stop,) = build_timeline(trace.calls).stops
        assert stop.calls == []

    def test_sessions_are_kept_apart(self):
        one, two = Trace("one"), Trace("two")
        one.stop_at_the_start()
        two.stop_at_the_start()
        two.resume()
        two.stopped(LOOP)
        calls = [*one.calls, *two.calls]
        # The first session is still paused at its first stop, whatever the second one did.
        calls.append(ToolCall("evaluate_expression", {"session_id": "one", "expression": "start", "frame_id": 2}, {"ok": True, "data": {"result": "17"}}))
        timeline = build_timeline(calls)
        assert timeline.sessions() == ["one", "two"]
        assert [stop.session_id for stop in timeline.stops] == ["one", "two", "two"]
        assert len(timeline.stops[0].calls) == 1
        assert len(timeline.stops_at(PROGRAM, LOOP)) == 1
        assert timeline.stops_at(PROGRAM, LOOP, "one") == []

    def test_a_stop_knows_what_the_agent_had_assigned_by_each_call(self):
        trace = Trace()
        trace.stop_at_the_start()
        trace.evaluate("(start := 1)", "1")
        trace.resume()
        trace.stopped(LOOP)
        trace.evaluate("checksum", "17")
        trace.set_variable("peak", "0")
        first, second = build_timeline(trace.calls).stops
        ((assigned, _),) = first.calls
        (read, _), (written, _) = second.calls
        # A stop knows the writes of its whole session, also those of an earlier pause and of a later call.
        assert first.writes == second.writes == [(assigned, "start"), (written, ".peak"), (written, "peak")]
        assert first.written_by(assigned - 1) == set()
        # The call that assigns is itself after the assignment: `((start := 1), start)` reads its own value.
        assert first.written_by(assigned) == {"start"}
        assert second.written_by(read) == {"start"}
        assert second.written_by(written) == {"start", "peak", ".peak"}

    def test_a_stop_knows_the_scopes_that_were_listed_in_its_session(self):
        one, two = Trace("one"), Trace("two")
        one.stop_at_the_start()
        one.scopes()
        one.resume()
        one.stopped(LOOP)
        one.scopes()
        two.stop_at_the_start()
        two.scopes()
        first, second, other = build_timeline([*one.calls, *two.calls]).stops
        assert first.scopes == second.scopes
        assert [call.arguments["frame_id"] for _, call in first.scopes] == [1, 2]
        assert [(call.session_id, call.arguments["frame_id"]) for _, call in other.scopes] == [("two", 1)]

    def test_scopes_that_were_not_listed_at_a_stop_are_not_kept(self):
        trace = Trace()
        trace.stop_at_the_start()
        trace.failed("get_scopes", {"frame_id": 1}, "boom")
        trace.resume()
        trace.scopes()
        trace.stopped(LOOP)
        first, second = build_timeline(trace.calls).stops
        assert first.scopes == second.scopes == []

    def test_the_writes_of_another_session_are_not_those_of_a_stop(self):
        one, two = Trace("one"), Trace("two")
        one.stop_at_the_start()
        one.evaluate("(start := 1)", "1")
        two.stop_at_the_start()
        first, second = build_timeline([*one.calls, *two.calls]).stops
        assert first.written_by(len(one.calls) + len(two.calls)) == {"start"}
        assert second.written_by(len(one.calls) + len(two.calls)) == set()

    def test_a_stop_in_another_file_is_not_a_stop_on_the_line(self):
        trace = Trace()
        trace.stop_at_the_start()
        trace.resume()
        trace.stopped(LOOP, file=OTHER_FILE)
        assert build_timeline(trace.calls).stops_at(PROGRAM, LOOP) == []


class TestUnseenStops:
    """A resume that the server accepted with no collected stop before it: the program was paused where the trace does not show it."""

    @staticmethod
    def unseen(trace: Trace):
        return [(stop.session_id, trace.calls[stop.left_at].tool, stop.first) for stop in build_timeline(trace.calls).unseen]

    def test_a_run_that_collects_every_stop_has_none(self):
        trace = good_run()
        trace.resume()
        trace.exited()
        assert self.unseen(trace) == []

    def test_a_second_resume_in_a_row_left_a_stop_behind(self):
        trace = Trace()
        trace.stop_at_the_start()
        trace.resume()
        trace.resume("step_over")
        trace.stopped(LOOP)
        trace.resume()
        assert self.unseen(trace) == [("session-1", "step_over", False)]

    def test_the_first_pause_of_a_session_is_marked_as_the_first(self):
        trace = Trace()
        trace.create([START])
        trace.resume()
        trace.resume()
        assert self.unseen(trace) == [("session-1", "continue_execution", True), ("session-1", "continue_execution", False)]

    def test_a_resume_that_failed_left_nothing(self):
        trace = Trace()
        trace.stop_at_the_start()
        trace.resume()
        trace.failed("continue_execution", {"thread_id": 1}, "The program is not paused, so it cannot be resumed, stepped or moved to another line.")
        trace.stopped(LOOP)
        assert self.unseen(trace) == []

    def test_a_wait_that_timed_out_collected_nothing(self):
        trace = Trace()
        trace.stop_at_the_start()
        trace.resume()
        trace._ok("wait_for_stopped", {"timeout": 1}, {"status": "timeout"})  # noqa: SLF001
        trace.resume()
        assert self.unseen(trace) == [("session-1", "continue_execution", False)]

    def test_after_a_jump_the_program_is_paused_where_the_jump_put_it(self):
        """`goto` moves a paused program and leaves it paused.  The resume after it leaves that place, which the agent chose."""
        trace = Trace()
        trace.stop_at_the_start()
        trace._ok("goto", {"thread_id": 1, "target_id": 7})  # noqa: SLF001
        trace.resume()
        assert self.unseen(trace) == []
        trace.resume()
        assert self.unseen(trace) == [("session-1", "continue_execution", False)]

    def test_a_jump_from_a_stop_that_was_not_collected(self):
        trace = Trace()
        trace.stop_at_the_start()
        trace.resume()
        trace._ok("goto", {"thread_id": 1, "target_id": 7})  # noqa: SLF001
        trace._ok("goto", {"thread_id": 1, "target_id": 8})  # noqa: SLF001
        assert self.unseen(trace) == [("session-1", "goto", False)]

    def test_each_session_has_its_own(self):
        one, two = Trace("one"), Trace("two")
        one.stop_at_the_start()
        two.stop_at_the_start()
        one.resume()
        two.resume()
        two.resume()
        assert self.unseen(one) == []
        assert self.unseen(two) == [("two", "continue_execution", False)]
        two.calls[:0] = one.calls
        assert self.unseen(two) == [("two", "continue_execution", False)]


class TestWrittenNames:
    """What a call may have assigned in the program."""

    @staticmethod
    def call(tool, arguments, *, ok=True):
        return ToolCall(tool, {"session_id": "one", **arguments}, {"ok": True} if ok else None, error=None if ok else "boom")

    def test_set_variable_names_its_variable(self):
        assert written_names(self.call("set_variable", {"variables_reference": 5, "name": "peak", "value": "0"})) == {"peak", ".peak"}
        assert written_names(self.call("set_variable", {"variables_reference": 5, "name": "peak", "value": "0"}, ok=False)) == set()
        assert written_names(self.call("set_variable", {"variables_reference": 5, "value": "0"})) == set()

    def test_set_variable_names_what_its_value_assigns_too(self):
        """The debugger evaluates the value in the frame.  It does so before it sets the variable, so also when the call then fails."""
        value = "(peak := 99) or index"
        assert written_names(self.call("set_variable", {"variables_reference": 5, "name": "index", "value": value})) == {"index", ".index", "peak"}
        assert written_names(self.call("set_variable", {"variables_reference": 5, "name": "index", "value": value}, ok=False)) == {"peak"}
        assert written_names(self.call("set_variable", {"variables_reference": 5, "name": "index", "value": 7})) == {"index", ".index"}

    def test_an_expression_that_assigns(self):
        assert written_names(self.call("evaluate_expression", {"expression": "(peak := 0)", "frame_id": 2})) == {"peak"}
        assert written_names(self.call("evaluate_expression", {"expression": "peak", "frame_id": 2})) == set()

    def test_an_expression_that_failed_may_have_assigned_before_it_failed(self):
        assert written_names(self.call("evaluate_expression", {"expression": "(peak := 0) + nothing", "frame_id": 2}, ok=False)) == {"peak"}

    def test_a_watch_that_assigns(self):
        assert written_names(self.call("add_watch", {"expression": "(peak := 0)"})) == {"peak"}
        assert written_names(self.call("add_watch", {"expression": "reading - peak"})) == set()
        assert written_names(self.call("add_watch", {"expression": "(peak := 0)"}, ok=False)) == set()

    def test_the_options_of_a_breakpoint_that_assign(self):
        assert written_names(self.call("add_breakpoints", {"lines": [9], "conditions": {"9": "(peak := 0) or index == 3"}})) == {"peak"}
        assert written_names(self.call("add_breakpoints", {"lines": [9], "hit_conditions": {"9": "(hits := 2)"}})) == {"hits"}
        assert written_names(self.call("add_breakpoints", {"lines": [9], "log_messages": {"9": "peak={(peak := 0)}"}})) == {"peak"}
        assert written_names(self.call("add_breakpoints", {"lines": [9, 12], "conditions": {"9": "(low := 0)", "12": "(high := 1)"}})) == {"low", "high"}
        assert written_names(self.call("add_breakpoints", {"lines": [9], "conditions": {"9": "index == 3"}, "log_messages": {"9": "peak={peak}"}})) == set()
        assert written_names(self.call("add_breakpoints", {"lines": [9], "conditions": {"9": "(peak := 0)"}}, ok=False)) == set()
        assert written_names(self.call("add_breakpoints", {"lines": [9], "conditions": "(peak := 0)"})) == set()

    def test_a_call_that_reads_assigns_nothing(self):
        assert written_names(self.call("get_variables", {"variables_reference": 5, "name": "peak"})) == set()
        assert written_names(self.call("evaluate_watches", {"frame_id": 2, "expression": "(peak := 0)"})) == set()
