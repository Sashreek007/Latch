"""What the mug shop's agents can do."""

from psycopg import AsyncConnection

from latch.core.actions import Refused
from latch.tools.tool import tool

ORDERS = {
    1042: "One blue mug, delivered",
    1043: "Two green mugs, on their way",
}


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
