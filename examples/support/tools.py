"""What the mug shop's agent can do."""

ORDERS = {
    1042: "One blue mug, delivered",
    1043: "Two green mugs, on their way",
}


async def look_up_order(order: int) -> str:
    """Say what was ordered, and where it is now."""
    return ORDERS.get(order, f"There is no order {order}")
