"""The arithmetic of the ledger."""

MODULUS = 9973


def opening(entries: list[int]) -> int:
    balance = 0
    for position, entry in enumerate(entries, start=1):
        balance += entry * position
    return balance


def stamp(amount: int, count: int) -> int:
    mixed = amount * 31 + count  # BP:MIX
    return mixed % MODULUS
