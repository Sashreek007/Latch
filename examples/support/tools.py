"""What the mug shop's agents can do."""

import os
from datetime import timedelta
from typing import Any

import httpx
from psycopg import AsyncConnection

from latch.core.actions import Refused
from latch.tools.tool import tool

ORDERS = {
    1042: "One blue mug, delivered",
    1043: "Two green mugs, on their way",
}

# Each of these is a program of its own. They're in examples/services.
PAYMENTS = os.environ.get("PAYMENTS_URL") or "http://127.0.0.1:8001"

TIMEOUT = 5  # seconds. After that we stop waiting, and then nobody knows if it happened.


async def post(url: str, body: dict[str, Any], headers: dict[str, str]) -> Any:
    """Sends something to a service, and returns its reply."""
    async with httpx.AsyncClient(timeout=TIMEOUT) as client:
        reply = await client.post(url, json=body, headers=headers)
    if reply.is_client_error:  # 400 to 499: it understood us, and said no
        raise Refused(reply.json()["error"])
    reply.raise_for_status()  # 500 and more: it broke, and maybe after it had done the work
    return reply.json()


@tool(kind="read")
async def look_up_order(order: int) -> str:
    """Say what was ordered, and where it is now."""
    return ORDERS.get(order, f"There is no order {order}")


@tool(kind="local")
async def add_note(connection: AsyncConnection, order: int, text: str) -> str:
    """Write down something about an order, for the people in the shop."""
    if order not in ORDERS:
        raise Refused(f"There is no order {order}")
    await connection.execute(
        "INSERT INTO notes (order_number, text) VALUES (%s, %s)", [order, text]
    )
    return f"Noted for order {order}"


# The service remembers keys for 24 hours. An hour less, so that no try arrives too late.
@tool(kind="keyed", key_lifetime=timedelta(hours=23))
async def refund(key: str, order: int, dollars: int) -> str:
    """Give a customer their money back."""
    asked = {"order": order, "dollars": dollars}
    done = await post(f"{PAYMENTS}/refunds", asked, {"Idempotency-Key": key})
    return f"Refund {done['id']}: ${dollars} for order {order}"
