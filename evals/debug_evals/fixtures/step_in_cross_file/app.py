"""Applies one of several rules to a batch of samples.  The eval runner writes `inputs.json` next to this file before each run."""

import json
from pathlib import Path

import rules


def load_inputs() -> dict:
    """Read the inputs of this run, and delete the file."""
    path = Path(__file__).with_name("inputs.json")
    inputs = json.loads(path.read_text(encoding="utf-8"))
    path.unlink()
    return inputs


def apply(samples: list[int]) -> int:
    rule = rules.RULES[sum(samples) % len(rules.RULES)]
    base = sum(samples) % 89 + 11
    spread = max(samples) - min(samples)
    return rule(base * 3 + spread, spread % 7 + 2)  # BP:CALL


def direct(samples: list[int]) -> int:
    return apply(samples)


def checked(samples: list[int]) -> int:
    if not samples:
        return 0
    return direct(samples)


def main() -> None:
    samples = load_inputs()["samples"]
    route = checked if samples[0] % 2 else direct
    print("applied:", route(samples) >= 0)


if __name__ == "__main__":
    main()
