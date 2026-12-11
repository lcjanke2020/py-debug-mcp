"""
Helpers for the py-debug-mcp debugger demo — deliberately split out into a
separate module so the demo exercises **cross-file breakpoints**.


The following `# BP:` labels live in this file (not in `test_debugger_demo.py`):

  BP:STEP_IN_TARGET    — inside calculate_score (step-in destination)
  BP:STACK_DEPTH       — inside _validate_summary (3-deep stack trace)
  BP:RISKY_RAISE       — inside risky_operation (exception breakpoint demo)

When the agent wants to set breakpoints here it must pass the absolute path
of this file via the `file=` parameter to add_breakpoints / remove_breakpoints
/ goto_targets — they default to the session's primary test file.

Resolve labels to line numbers with:

    grep -nE "# BP:[A-Z0-9_]+$" src/py_debug_mcp/demo/demo_helpers.py
"""

from typing import Any


class UserProfile:
    """Simple class for testing object attribute inspection via get_variables."""

    def __init__(self, name: str, age: int, role: str, scores: list[int]):
        self.name = name
        self.age = age
        self.role = role
        self.scores = scores
        self._internal_id = hash(name) % 10000

    def average_score(self) -> float:
        """Calculate average score — can be called via evaluate_expression."""
        return sum(self.scores) / len(self.scores) if self.scores else 0.0

    def promote(self) -> str:
        """Promote role — tests side-effect evaluation."""
        if self.role == "junior":
            self.role = "senior"
        elif self.role == "senior":
            self.role = "lead"
        return self.role


class CustomError(Exception):
    """Custom exception for exception breakpoint testing."""


def calculate_score(base: int, multiplier: float, bonus: int = 0) -> float:
    """
    Helper for step-in/step-out testing.

    Use step_in from the call site to land here.  After that, set a
    breakpoint inside this function (BP:STEP_IN_TARGET) using
    add_breakpoints(file=<abs path to this module>, lines=[...]);
    the next call stops there.
    """
    intermediate = base * multiplier  # BP:STEP_IN_TARGET
    adjusted = intermediate + bonus
    return round(adjusted, 2)


def build_summary(items: list[dict[str, Any]]) -> dict[str, Any]:
    """Mid-level function in a 3-deep call chain for stack trace testing."""
    total = sum(item["value"] for item in items)
    average = total / len(items) if items else 0
    validated = _validate_summary(total, average, len(items))
    return {"total": total, "average": average, "count": len(items), "valid": validated}


def _validate_summary(total: float, average: float, count: int) -> bool:
    """
    Deepest function in the call chain — set a breakpoint here.

    With BP:STACK_DEPTH set (in this module, not the test file),
    use get_stack_trace to see the full chain across files:
      test_debugger_full_exercise (test_debugger_demo.py)
        → build_summary           (demo_helpers.py)
          → _validate_summary     (demo_helpers.py)
    """
    is_valid = total > 0 and average > 0 and count > 0  # BP:STACK_DEPTH
    return is_valid


def risky_operation(value: int) -> str:
    """
    Function that raises exceptions — for exception breakpoint testing.

    BP:RISKY_RAISE marks the ValueError raise. With
    set_exception_breakpoints(filters=["raised"]) the debugger will stop
    at the raise statements even though the caller catches them — and the
    stop happens in this module, exercising cross-file source resolution.
    The next continue stops once more for the same exception, in the
    caller's file, at the line of the call.
    """
    if value < 0:
        raise ValueError(f"Negative value not allowed: {value}")  # BP:RISKY_RAISE
    if value == 0:
        raise CustomError("Zero value triggers custom error")
    return f"processed-{value}"
