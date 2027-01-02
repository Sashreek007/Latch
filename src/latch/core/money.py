"""Money, counted in whole millionths of a dollar.

A computer can't store 0.1 exactly, so decimal numbers are wrong for money. Cents would be whole
numbers too, but a call to the model can cost less than one.
"""

import re
from typing import NewType

Money = NewType("Money", int)

NOTHING = Money(0)
DOLLAR = 1_000_000
CENT = 10_000


def usd(text: str) -> Money:
    """`usd("8.50")` is eight dollars and fifty cents."""
    if not re.fullmatch(r"[0-9]{1,9}(\.[0-9]{1,2})?", text):
        raise ValueError('Write dollars like "8.50"')
    dollars, _, cents = text.partition(".")
    return Money(int(dollars) * DOLLAR + int(cents.ljust(2, "0")) * CENT)


def in_dollars(money: Money) -> str:
    """Turns it into text again: "8.50", or "0.0004" if it's less than a cent."""
    dollars, rest = divmod(money, DOLLAR)
    decimals = f"{rest:06}".rstrip("0").ljust(2, "0")
    return f"{dollars}.{decimals}"
