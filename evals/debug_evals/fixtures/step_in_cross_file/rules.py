"""The rules that `app.py` chooses from."""


def widen(amount: int, steps: int) -> int:
    return amount + steps * 5


def narrow(amount: int, steps: int) -> int:
    return max(amount - steps * 5, 0)


def wrap(amount: int, steps: int) -> int:
    return amount % (steps + 1)


RULES = (widen, narrow, wrap)
