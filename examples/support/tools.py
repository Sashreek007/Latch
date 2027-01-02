"""What the mug shop's agents can do."""

import os
from datetime import timedelta
from typing import Any

import httpx
from psycopg import AsyncConnection

from latch.core.actions import DidNotHappen, Found, NotFound, Refused, TryLater
from latch.core.money import Money, in_dollars, usd
from latch.tools.tool import tool

ORDERS = {
    1042: "One blue mug for $8.00, delivered",
    1043: "Two green mugs for $15.00, on their way",
    1044: "One white mug for $6.00, delivered",
    1045: "20 mugs with a company's name for $220.00, delivered",
}

# Each of these is a program of its own. They're in examples/services.
PAYMENTS = os.environ.get("PAYMENTS_URL") or "http://127.0.0.1:8001"
WAREHOUSE = os.environ.get("WAREHOUSE_URL") or "http://127.0.0.1:8002"
EMAILS = os.environ.get("EMAILS_URL") or "http://127.0.0.1:8003"

# Not logged in, too slow, or an earlier request with the same key is still running. These don't say
# if our request is fine, and an earlier one may still get a yes.
NO_ANSWER = (401, 403, 408, 409)

TIMEOUT = 5  # seconds. After that we stop waiting, and then nobody knows if it happened.


async def call(method: str, url: str, **more: Any) -> Any:
    """Sends a request to a service, and returns its reply."""
    async with httpx.AsyncClient(timeout=TIMEOUT) as client:
        reply = await client.request(method, url, **more)
    if reply.status_code in (429, 503):  # it's too busy, and maybe it says for how long
        wait = timedelta(seconds=int(reply.headers.get("Retry-After", 0)))
        raise TryLater(reply.json()["error"], wait)
    if reply.is_client_error and reply.status_code not in NO_ANSWER:
        raise Refused(reply.json()["error"])  # it understood us, and said no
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
@tool(kind="keyed", key_lifetime=timedelta(hours=23), spends="refunds", ask_above=usd("50"))
async def refund(key: str, order: int, amount: Money) -> str:
    """Give a customer their money back."""
    asked = {"order": order, "amount": in_dollars(amount)}
    headers = {"Idempotency-Key": key}
    done = await call("POST", f"{PAYMENTS}/refunds", json=asked, headers=headers)
    return f"Refund {done['id']}: ${in_dollars(amount)} for order {order}"


async def find_parcel(key: str, order: int) -> Found | NotFound:
    """Ask the warehouse if it has shipped a mug for this key."""
    parcels = await call("GET", f"{WAREHOUSE}/shipments", params={"reference": key})
    if not parcels:
        return NotFound()
    return Found(f"Parcel {parcels[0]['id']}: a new mug for order {order}")


# We give up after 5 seconds, but the request can still arrive later. After a minute, it can't.
@tool(kind="lookup", lookup=find_parcel, late_window=timedelta(minutes=1))
async def ship_replacement(key: str, order: int) -> str:
    """Send the customer a new mug."""
    asked = {"order": order, "reference": key}
    parcel = await call("POST", f"{WAREHOUSE}/shipments", json=asked)
    return f"Parcel {parcel['id']}: a new mug for order {order}"


@tool(kind="blind")
async def send_email(order: int, text: str) -> str:
    """Write an email to the customer of an order."""
    try:
        email = await call("POST", f"{EMAILS}/emails", json={"order": order, "text": text})
    except (httpx.ConnectError, httpx.ConnectTimeout) as error:
        # It didn't even get a line, so this is certain. That way, no person has to look.
        raise DidNotHappen("The email service can't be reached at the moment") from error
    return f"Email {email['id']} to the customer of order {order}"
