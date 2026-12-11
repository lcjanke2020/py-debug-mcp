"""Admits the readings that pass their check.  The eval runner writes `inputs.json` next to this file before each run."""

import json
from pathlib import Path


FLOOR = 100
CEILING = 900
GAP = 7


def load_inputs() -> dict:
    """Read the inputs of this run, and delete the file."""
    path = Path(__file__).with_name("inputs.json")
    inputs = json.loads(path.read_text(encoding="utf-8"))
    path.unlink()
    return inputs


def check_floor(value: int) -> int:
    if value < FLOOR:
        raise ValueError("below the floor")
    return value


def check_ceiling(value: int) -> int:
    if value > CEILING:
        raise ValueError("above the ceiling")
    return value


def check_gap(value: int) -> int:
    if value % GAP == 0:
        raise ValueError("on a gap")
    return value


CHECKS = (check_floor, check_ceiling, check_gap)


def admit(index: int, reading: int) -> int:
    adjusted = reading + index * 3
    return CHECKS[adjusted % 3](adjusted)


def admit_all(readings: list[int]) -> int:
    rejected = 0
    for index, reading in enumerate(readings):
        try:
            admit(index, reading)
        except ValueError:
            rejected += 1
    return rejected


def main() -> None:
    readings = load_inputs()["readings"]
    rejected = admit_all(readings)  # BP:START
    print("done:", rejected >= 0)


if __name__ == "__main__":
    main()
