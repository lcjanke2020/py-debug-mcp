"""Prices an order.  The eval runner writes `inputs.json` next to this file before each run."""

import json
from dataclasses import dataclass
from pathlib import Path


MODULUS = 9973


@dataclass
class Order:
    quantity: int
    unit_price: int


def load_inputs() -> dict:
    """Read the inputs of this run, and delete the file."""
    path = Path(__file__).with_name("inputs.json")
    inputs = json.loads(path.read_text(encoding="utf-8"))
    path.unlink()
    return inputs


def build_order(codes: list[int]) -> Order:
    return Order(quantity=sum(codes) % 17 + 3, unit_price=(codes[0] * codes[-1]) % 400 + 50)


def price(order: Order, codes: list[int]) -> int:
    rate = sum(code % 7 for code in codes) + 2
    subtotal = order.quantity * order.unit_price  # BP:BEFORE
    total = (subtotal * rate + order.quantity) % MODULUS
    return total  # BP:AFTER


def main() -> None:
    codes = load_inputs()["codes"]
    print("priced:", price(build_order(codes), codes) >= 0)


if __name__ == "__main__":
    main()
