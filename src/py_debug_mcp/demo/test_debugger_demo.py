"""
Test file designed for py-debug-mcp debugger demonstration and testing.

This test exercises all 38 py-debug-mcp tools, including
variable inspection, modification, expression evaluation,
conditional breakpoints, exception handling, watch expressions,
class attribute drilling, step-in/out with helper functions,
multi-level stack trace inspection, and **cross-file breakpoints**.

BREAKPOINT LABELS
=================

Breakpoint locations are marked in the code with "# BP:<LABEL>" comments.
These labels are immune to reformatting (ruff/black never modify inline
comments on executable lines).

Labels are split across **two files**:

  Primary test file — src/py_debug_mcp/demo/test_debugger_demo.py
    BP:STATION_1 .. BP:STATION_10
    BP:STATION_3_CALL
    BP:COND_LOOP

  Helpers module   — src/py_debug_mcp/demo/demo_helpers.py
    BP:STEP_IN_TARGET
    BP:STACK_DEPTH
    BP:RISKY_RAISE

Agent instructions: Resolve labels to line numbers by grepping **both**
files before calling create_session / add_breakpoints:

    grep -nE "# BP:[A-Z0-9_]+$" src/py_debug_mcp/demo/test_debugger_demo.py
    grep -nE "# BP:[A-Z0-9_]+$" src/py_debug_mcp/demo/demo_helpers.py

Use check_environment with your launch options to check Python and debugpy.
Pass test-file line numbers to create_session(breakpoint_lines=[...]).
After a reconnect, use list_sessions and get_status to find the same pause.
For breakpoints in demo_helpers.py, call:
    add_breakpoints(file="<abs path to demo_helpers.py>", lines=[...])

Primary station labels (10 stations):
  BP:STATION_1   — Data types exploration
  BP:STATION_2   — Class instance inspection
  BP:STATION_3   — Step-in / step-out (target lives in demo_helpers.py)
  BP:STATION_4   — Stack trace depth (deepest frame in demo_helpers.py)
  BP:STATION_5   — Complex nested structures
  BP:STATION_6   — Conditional breakpoints (after loop)
  BP:STATION_7   — Exception breakpoints (raise lives in demo_helpers.py)
  BP:STATION_8   — Watch expressions
  BP:STATION_9   — Final report & goto
  BP:STATION_10  — Cross-file breakpoint inventory

Other labels in this file:
  BP:STATION_3_CALL — the first calculate_score call (where to step in)
  BP:COND_LOOP      — inside the loop of 20 iterations

Cross-file labels (defined in demo_helpers.py):
  BP:STEP_IN_TARGET    — inside calculate_score
  BP:STACK_DEPTH       — inside _validate_summary
  BP:RISKY_RAISE       — inside risky_operation


RECOMMENDED DEBUGGING WORKFLOW
================================

STATION 1 — Data Types Exploration (BP:STATION_1):
  Expected: user_name="Alice", user_age=30, balance=1500.50, tags=[3 items]
  Try:
    ✓ get_scopes(frame_id) → get_variables(variablesReference) to inspect locals
    ✓ evaluate_expression("user_age + 5") → 35
    ✓ evaluate_expression("balance * 2") → 3001.0
    ✓ evaluate_expression("len(tags)") → 3
    ✓ set_variable(name="user_age", value="25") and verify the change

STATION 2 — Class Instance Inspection (BP:STATION_2):
  Expected: profile.name="Alice", profile.role="senior", profile_avg≈87.6
  Try:
    ✓ get_variables on the profile object → drill into attributes
    ✓ evaluate_expression("profile.average_score()") → 87.6
    ✓ evaluate_expression("profile._internal_id") → see private attribute
    ✓ evaluate_expression("profile.promote()") → "lead" (side effect!)

STATION 3 — Step-In / Step-Out, cross-file (BP:STATION_3):
  Expected: score_a=125.0, score_b=64.0, combined_score=189.0
  ``calculate_score`` lives in demo_helpers.py — exercises cross-file BP.
  Try:
    ✓ Stop at the call site: add_breakpoints(lines=[STATION_3_CALL_LINE])
      (BP:STATION_3_CALL), then continue_execution
    ✓ Call get_step_in_targets for the top frame and find the
      calculate_score(50, 2.5) call in data.body.targets.
      Pass its id as target_id to step_in. Do this
      before the helpers file has a breakpoint: a step that lands on a
      line with a breakpoint is reported as "breakpoint", not as "step"
    ✓ Use step_over, then inspect intermediate/adjusted inside the
      function (a name exists once its line has run)
    ✓ Use step_out to return to the caller in test_debugger_demo.py
    ✓ Resolve BP:STEP_IN_TARGET in demo_helpers.py:
        grep -n "# BP:STEP_IN_TARGET$" src/py_debug_mcp/demo/demo_helpers.py
    ✓ add_breakpoints(file="<abs path to demo_helpers.py>",
                      lines=[STEP_IN_TARGET_LINE])
    ✓ list_breakpoints() → returns dict keyed by file path; verify
      both files appear with their respective line numbers
    ✓ continue_execution → stops at that breakpoint, in the second
      calculate_score call (base=30)

STATION 4 — Stack Trace Depth, cross-file (BP:STATION_4):
  Expected: summary={"total": 50, "average": ~16.7, "count": 3, "valid": True}
  ``_validate_summary`` lives in demo_helpers.py.
  Try:
    ✓ set_function_breakpoints(names=["build_summary"]) and check
      list_function_breakpoints(). Continue to the function entry,
      then clear the name with set_function_breakpoints(names=[]).
    ✓ add_breakpoints(file="<abs path to demo_helpers.py>",
                      lines=[STACK_DEPTH_LINE])
    ✓ continue_execution to hit it
    ✓ get_stack_trace → see 3-deep chain spanning two files:
        test_debugger_full_exercise (test_debugger_demo.py)
          → build_summary           (demo_helpers.py)
            → _validate_summary     (demo_helpers.py)
    ✓ get_stack_trace(start_frame=1, frame_count=2) → the two callers
    ✓ Inspect total, average, count at the deepest frame
    NOTE: Do NOT remove the helpers breakpoints yet — leave them set so
      that when you reach Station 10 you can use list_breakpoints() to
      see both file keys in the dict simultaneously.  Remove them during
      Station 10 after you have confirmed the multi-file inventory.

STATION 5 — Complex Nested Structures (BP:STATION_5):
  Expected: users[0] contains dict with "profile" key pointing to UserProfile
  Try:
    ✓ get_variables → drill into users → users[0] → users[0]["profile"]
    ✓ evaluate_expression("processed_data['total_balance']") → 1500.50
    ✓ evaluate_expression("users[0]['tags']") → ["python", "testing", "debugging"]

STATION 6 — Conditional Breakpoints (BP:COND_LOOP / BP:STATION_6):
  The loop runs 20 iterations. Instead of stopping on every one:
    ✓ Resolve BP:COND_LOOP to a line number (call it LOOP_LINE). The
      options of a line are keyed by its number as a string, written
      str(LOOP_LINE) below: the key for line 57 is "57"
    ✓ add_breakpoints(lines=[LOOP_LINE], conditions={str(LOOP_LINE): "i == 10"})
      → debugger stops ONLY on the 10th iteration
    ✓ Verify counter==10, len(iteration_results)==9 (the stop is before
      the marked line has appended the tenth value)
    ✓ Try hit_conditions={str(LOOP_LINE): "5"} → stops on the 5th hit only;
      "% 5" stops on every 5th hit. The count starts again whenever
      breakpoints of this file are added or removed
    ✓ Try log_messages={str(LOOP_LINE): "iteration i={i} sum={final_sum}"}
      → logs without stopping (logpoint)
  After loop: counter=20, iteration_results=[1..20], final_sum=210

STATION 7 — Exception Breakpoints, cross-file (BP:STATION_7):
  ``risky_operation`` raises ValueError (negative) and CustomError (zero) —
  both raises live in demo_helpers.py.
  Try:
    ✓ set_exception_breakpoints(filters=["raised"]) BEFORE continuing
    ✓ Debugger stops at the raise statements **inside demo_helpers.py**
      even though the caller catches them. Verify get_stack_trace shows
      the raise frame in demo_helpers.py and the caller in this file.
    ✓ continue_execution stops once more for the same exception: in this
      file, at the line of the call, before the except clause handles it
    ✓ Call get_exception_info with the session and exception thread IDs.
      Check data.body.exceptionId and data.body.details.stackTrace.
      The first raise is a CustomError in risky_operation.
    ✓ After the second stop for CustomError, select just ValueError
      with set_exception_breakpoints(filters=[], exception_types={"ValueError": "always"})
    ✓ set_exception_breakpoints(filters=["uncaught"]) for only uncaught
    ✓ set_exception_breakpoints(filters=[]) to clear

STATION 8 — Watch Expressions (BP:STATION_8):
  Try:
    ✓ You can add_watch("result") and add_watch("message") before continuing
      from an earlier stop, but expect NameError entries until those variables
      have been defined in the current frame
    ✓ wait_for_stopped auto-includes watch values in response
    ✓ evaluate_watches(frame_id) for on-demand check
    ✓ list_watches() to see current watches
    ✓ remove_watch("result") to clean up

STATION 9 — Final Report & Goto (BP:STATION_9):
  Expected: final_report with all computed values
  Try:
    ✓ Inspect final_report dict structure
    ✓ evaluate_expression("final_report['success']") → True
    ✓ goto_targets for an earlier station → get valid targets
    ✓ goto(thread_id, target_id) → jump execution back to re-run a section
    ✓ continue_execution → assertions pass

STATION 10 — Cross-File Breakpoint Inventory (BP:STATION_10):
  Final consolidation step. Confirms list_breakpoints reports state across
  multiple files at once.

  If you followed the Station 4 note and kept the helpers BPs alive,
  skip straight to list_breakpoints. If you removed them earlier, re-add:

    add_breakpoints(file="<abs path to demo_helpers.py>",
                    lines=[STEP_IN_TARGET_LINE, STACK_DEPTH_LINE])

  Then:
    ✓ list_breakpoints() → expect TWO keys in the returned dict:
        - the absolute path of test_debugger_demo.py
        - the absolute path of demo_helpers.py
    ✓ goto_targets(file="<abs path to demo_helpers.py>",
                   line=STEP_IN_TARGET_LINE) → returns valid targets
      from the helpers file (cross-file goto resolution)
    ✓ save_breakpoint_config(session_id, name="demo") with a fresh name
      and a project cwd that contains both files
    ✓ remove_breakpoints(file="<abs path to demo_helpers.py>",
                         lines=[STEP_IN_TARGET_LINE, STACK_DEPTH_LINE])
    ✓ deselect_breakpoint_config(session_id) to stop saving edits
    ✓ list_breakpoints() again → helpers entry is gone or empty;
      primary file entry is unchanged
    ✓ After terminating the session, list_breakpoint_configs(cwd) still
      includes your name. Check get_breakpoint_config(cwd, name="demo")
      for the remaining lines. Use delete_breakpoint_config(cwd, name="demo")
      to clean up the configuration you created.

ADVANCED TESTING:
  • Pause: Use pause(thread_id) to interrupt between breakpoints. The
    demo never runs for long, so first give the loop line a condition
    that takes time and is never true, for example
    conditions={str(LOOP_LINE): "__import__('time').sleep(0.5)"}, then
    continue_execution and pause
  • Dynamic BPs: add_breakpoints/remove_breakpoints during a session
  • Logpoints: log_messages without stopping execution
  • Variable modification: set_variable to change values at runtime
  • Cross-file: every add/remove/list/goto_targets call accepts an
    optional file= parameter; omitting it defaults to the primary
    test file passed to create_session
"""

# Helpers live in a sibling module so the demo exercises CROSS-FILE
# breakpoints. The labels BP:STEP_IN_TARGET, BP:STACK_DEPTH and
# BP:RISKY_RAISE are defined there — see demo_helpers.py.
from py_debug_mcp.demo.demo_helpers import (
    CustomError,
    UserProfile,
    build_summary,
    calculate_score,
    risky_operation,
)


# =============================================================================
# Main test function — 10 debugging stations
# =============================================================================


def test_debugger_full_exercise():
    """
    Comprehensive debugger test exercising all py-debug-mcp capabilities:
    variable inspection, modification, expression evaluation, conditional
    breakpoints, exception handling, watch expressions, class attribute
    drilling, step-in/out, and multi-level stack traces.
    """

    # =========================================================================
    # STATION 1: Basic data types and variables
    # =========================================================================
    user_name = "Alice"
    user_age = 30
    is_active = True
    balance = 1500.50
    tags = ["python", "testing", "debugging"]
    metadata = {"role": "engineer", "level": 3}

    # Inspect all variables, evaluate expressions, try set_variable
    pass  # noqa: PIE790  # BP:STATION_1

    # =========================================================================
    # STATION 2: Class instance — drill into object attributes
    # =========================================================================
    profile = UserProfile(
        name=user_name,
        age=user_age,
        role="junior",
        scores=[85, 92, 78, 95, 88],
    )
    profile_avg = profile.average_score()  # → 87.6
    new_role = profile.promote()  # "junior" → "senior"

    # Drill into profile attributes via get_variables
    pass  # noqa: PIE790  # BP:STATION_2

    # =========================================================================
    # STATION 3: Step-in / step-out with helper functions
    # =========================================================================
    score_a = calculate_score(50, 2.5)  # → 125.0  # BP:STATION_3_CALL
    score_b = calculate_score(base=30, multiplier=1.8, bonus=10)  # → 64.0
    combined_score = score_a + score_b  # → 189.0

    # Try step_in on a calculate_score call to enter the function
    pass  # noqa: PIE790  # BP:STATION_3

    # =========================================================================
    # STATION 4: Multi-function call chain — stack trace depth
    # =========================================================================
    items = [
        {"name": "item_a", "value": 10},
        {"name": "item_b", "value": 25},
        {"name": "item_c", "value": 15},
    ]
    summary = build_summary(items)  # calls → _validate_summary inside

    # Inspect summary, or add BP inside _validate_summary for stack depth
    pass  # noqa: PIE790  # BP:STATION_4

    # =========================================================================
    # STATION 5: Complex nested data structures
    # =========================================================================
    users = [
        {
            "name": user_name,
            "age": user_age,
            "active": is_active,
            "balance": balance,
            "tags": tags,
            "metadata": metadata,
            "profile": profile,
        },
    ]

    processed_data = {
        "user_count": len(users),
        "total_balance": sum(user["balance"] for user in users),
        "active_users": sum(1 for user in users if user["active"]),
        "summary": summary,
    }

    # Drill into users[0]["profile"], inspect processed_data
    pass  # noqa: PIE790  # BP:STATION_5

    # =========================================================================
    # STATION 6: Conditional breakpoints — loop with 20 iterations
    # =========================================================================
    iteration_results: list[int] = []
    final_sum = 0
    counter = 0

    for i in range(1, 21):
        counter = i
        iteration_results.append(i)  # BP:COND_LOOP
        final_sum += i

    # After loop: counter=20, len(iteration_results)=20, final_sum=210
    pass  # noqa: PIE790  # BP:STATION_6

    # =========================================================================
    # STATION 7: Exception breakpoints — caught exceptions
    # =========================================================================
    error_log: list[dict] = []

    for test_value in [5, 0, -3, 10]:
        try:
            op_result = risky_operation(test_value)
            error_log.append({"value": test_value, "result": op_result, "error": None})
        except (ValueError, CustomError) as e:
            error_log.append({"value": test_value, "result": None, "error": str(e)})

    # error_log: 2 successes (5, 10), 2 errors (0→CustomError, -3→ValueError)
    pass  # noqa: PIE790  # BP:STATION_7

    # =========================================================================
    # STATION 8: Watch expressions — auto-evaluated on stop
    # =========================================================================
    base_value = 50
    multiplier_val = 3
    result = base_value * multiplier_val  # → 150

    if result > 100:  # noqa: SIM108 — deliberate if/else for debugger stepping
        message = f"Result {result} exceeds threshold of 100"
    else:
        message = f"Result {result} is within acceptable range"

    # Add watches for "result" and "message" before reaching here
    pass  # noqa: PIE790  # BP:STATION_8

    # =========================================================================
    # STATION 9: Final report — full inspection, then goto / continue
    # =========================================================================
    final_report = {
        "success": True,
        "user_count": processed_data["user_count"],
        "total": final_sum,
        "average": final_sum / len(iteration_results) if iteration_results else 0,
        "iterations": len(iteration_results),
        "message": message,
        "scores": {"a": score_a, "b": score_b, "combined": combined_score},
        "profile_role": profile.role,
        "errors_caught": sum(1 for e in error_log if e["error"] is not None),
        "summary_valid": summary["valid"],
    }

    # Full report inspection — try goto_targets/goto to re-run a section
    pass  # noqa: PIE790  # BP:STATION_9

    # =========================================================================
    # STATION 10: Cross-file breakpoint inventory
    # =========================================================================
    # Touch the helpers one last time so cross-file breakpoints set in
    # demo_helpers.py during this station will fire here. Use list_breakpoints
    # to verify the multi-file dict, and goto_targets(file=...) to confirm
    # cross-file goto resolution works against demo_helpers.py.
    cross_file_score = calculate_score(base=2, multiplier=3.0, bonus=1)
    cross_file_summary = build_summary([{"value": 7}, {"value": 8}])
    cross_file_check = {
        "score": cross_file_score,
        "summary": cross_file_summary,
        "helpers_module": calculate_score.__module__,
    }
    pass  # noqa: PIE790  # BP:STATION_10

    # =========================================================================
    # ASSERTIONS — verify test completed correctly
    # =========================================================================
    assert user_name == "Alice"
    assert is_active is True
    assert len(tags) == 3

    # Profile (role may have been modified by debugger evaluate)
    assert profile.role in ("junior", "senior", "lead")
    assert profile_avg > 0
    assert new_role == "senior"

    # Helper function results
    assert score_a == 125.0
    assert score_b == 64.0
    assert combined_score == 189.0

    # Call chain summary
    assert summary["count"] == 3
    assert summary["total"] == 50
    assert summary["valid"] is True

    # Complex structures
    assert len(users) == 1
    assert processed_data["user_count"] == 1

    # Loop results (20 iterations)
    assert len(iteration_results) == 20
    assert final_sum == 210
    assert counter == 20

    # Exception handling
    assert len(error_log) == 4
    assert sum(1 for e in error_log if e["error"] is not None) == 2

    # Calculations
    assert result == 150
    assert "exceeds" in message

    # Final report
    assert final_report["success"] is True
    assert final_report["total"] == 210
    assert final_report["iterations"] == 20
    assert final_report["errors_caught"] == 2
    assert final_report["summary_valid"] is True

    # Cross-file helpers (Station 10) — values exercised against demo_helpers.py
    assert cross_file_score == 7.0
    assert cross_file_summary["count"] == 2
    assert cross_file_summary["total"] == 15
    assert cross_file_summary["valid"] is True
    assert cross_file_check["helpers_module"].endswith("demo_helpers")
