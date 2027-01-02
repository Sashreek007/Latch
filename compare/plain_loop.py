"""The agent as a plain loop with retries. That's what most people write first.

It saves nothing. After a crash, somebody starts it again, and it begins at the beginning.

Its keys are made like in Stripe's own library: a new one for each call, and the same one for each
try of that call. https://docs.stripe.com/error-low-level#idempotency
"""

import sys
import time
from collections.abc import Callable
from typing import cast
from uuid import uuid4

import httpx

from compare import shop

PAUSES = (1, 2, 4)  # seconds, between the tries


def with_retries(call: Callable[[], str]) -> str:
    for pause in PAUSES:
        try:
            return call()
        except httpx.HTTPError:
            time.sleep(pause)
    return call()


def use_tool(task: shop.Task, order: int) -> str:
    key = str(uuid4())
    match task:
        case "refund":
            return with_retries(lambda: shop.refund(key, order))
        case "parcel":
            return with_retries(lambda: shop.ship(key, order))
        case "email":
            return with_retries(lambda: shop.send_email(order))


def main(task: shop.Task, order: int) -> None:
    results: list[str] = []
    while (wish := shop.ask_model(task, results)) is not None:
        results.append(use_tool(wish, order))


if __name__ == "__main__":
    main(cast(shop.Task, sys.argv[1]), int(sys.argv[2]))
