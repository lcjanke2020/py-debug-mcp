"""The scenarios, by name."""

from typing import TYPE_CHECKING

from debug_evals.scenarios import conditional_and_watch, inspect_and_mutate, inventory_and_goto, mystery_value, raised_exception, step_in_cross_file


if TYPE_CHECKING:
    from debug_evals.scenarios.base import Scenario

_ALL = (
    conditional_and_watch.SCENARIO,
    inspect_and_mutate.SCENARIO,
    step_in_cross_file.SCENARIO,
    raised_exception.SCENARIO,
    inventory_and_goto.SCENARIO,
    mystery_value.SCENARIO,
)

SCENARIOS: dict[str, Scenario] = {scenario.name: scenario for scenario in _ALL}


def get(name: str) -> Scenario:
    try:
        return SCENARIOS[name]
    except KeyError:
        raise ValueError(f"unknown scenario {name!r}; the scenarios are: {', '.join(sorted(SCENARIOS))}") from None
