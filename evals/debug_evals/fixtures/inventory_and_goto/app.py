"""Settles a ledger.  The eval runner writes `inputs.json` next to this file before each run."""

import json
from pathlib import Path

import ledger


def load_inputs() -> dict:
    """Read the inputs of this run, and delete the file."""
    path = Path(__file__).with_name("inputs.json")
    inputs = json.loads(path.read_text(encoding="utf-8"))
    path.unlink()
    return inputs


def settle(entries: list[int]) -> int:
    balance = ledger.opening(entries)
    fee = balance % 37 + 5
    balance = balance - fee  # BP:FEE
    receipt = ledger.stamp(balance, len(entries))  # BP:STAMP
    return receipt  # BP:DONE


def main() -> None:
    entries = load_inputs()["entries"]
    print("settled:", settle(entries) >= 0)


if __name__ == "__main__":
    main()
