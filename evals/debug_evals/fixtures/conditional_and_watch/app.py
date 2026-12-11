"""Fold a batch of readings into a checksum."""

import json
from pathlib import Path


MODULUS = 9973


def load_inputs() -> tuple[list[int], int]:
    """Read the inputs of this run, and remove the file that held them."""
    source = Path(__file__).with_name("inputs.json")
    inputs = json.loads(source.read_text(encoding="utf-8"))
    source.unlink()
    return inputs["readings"], inputs["start"]


def fold(readings: list[int], start: int) -> int:
    checksum = start
    peak = 0
    for index, reading in enumerate(readings):
        checksum = (checksum * 31 + reading + index) % MODULUS  # BP:LOOP
        peak = max(peak, reading)
    return checksum + peak


def main() -> None:
    readings, start = load_inputs()
    result = fold(readings, start)  # BP:START
    print(f"result: {result}")


if __name__ == "__main__":
    main()
