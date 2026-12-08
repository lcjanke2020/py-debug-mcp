"""A small non-Playwright Python script for validating the generalized
py-debug-mcp debugger.

This is **not** a pytest test — it's a plain script that does some
arithmetic with breakpoint-worthy stations (a function call and a loop
with mutating state).  Use it to smoke-test the script-mode launch path
without depending on Playwright or pytest.

Breakpoint locations are marked with "# BP:<LABEL>" comments so the demo
stays resilient when nearby edits move line numbers.  Resolve labels to
line numbers before calling create_session::

    grep -nE "# BP:[A-Z0-9_]+$" src/py_debug_mcp/demo/demo_plain_script.py

Station labels:
  BP:STATION_1 — fizz_buzz function call
  BP:STATION_2 — loop state mutation

Then pass the resolved line numbers::

    create_session(
        script="src/py_debug_mcp/demo/demo_plain_script.py",
        breakpoint_lines=[STATION_1_LINE, STATION_2_LINE],
    )

`get_page_state` should return ``{"available": False, ...}`` because
the script has no Playwright `page` object in scope.
"""

from __future__ import annotations


def fizz_buzz(n: int) -> str:
    if n % 15 == 0:
        return "FizzBuzz"
    if n % 3 == 0:
        return "Fizz"
    if n % 5 == 0:
        return "Buzz"
    return str(n)


def main() -> None:
    results: list[str] = []
    total = 0
    for i in range(1, 16):
        label = fizz_buzz(i)  # BP:STATION_1
        results.append(label)
        total += i  # BP:STATION_2
    print(f"results={results}")
    print(f"total={total}")


if __name__ == "__main__":
    main()
