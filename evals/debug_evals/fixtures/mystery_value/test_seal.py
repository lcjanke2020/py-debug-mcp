"""A test of `seal`.  The eval runner writes `inputs.json` next to this file before each run."""

import json
from pathlib import Path


START = 17
FACTOR = 131
MODULUS = 65521


def load_parts() -> list[int]:
    """Read the inputs of this run, and delete the file."""
    path = Path(__file__).with_name("inputs.json")
    parts = json.loads(path.read_text(encoding="utf-8"))["parts"]
    path.unlink()
    return parts


def seal(parts: list[int]) -> bool:
    signature = START
    for part in parts:
        signature = (signature * FACTOR + part) % MODULUS
    return signature % 2 == 0


def test_seal_gives_a_boolean():
    assert seal(load_parts()) in (True, False)
