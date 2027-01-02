"""What all versions of the agent share, so that only the engine is different.

A customer's mug arrived broken. The agent does one thing about it, and then it's done.
"""

import os
from typing import Any, Literal

import httpx

Task = Literal["refund", "parcel", "email"]

PAYMENTS = os.environ.get("PAYMENTS_URL", "")
WAREHOUSE = os.environ.get("WAREHOUSE_URL", "")
EMAILS = os.environ.get("EMAILS_URL", "")


def ask_model(task: Task, results: list[str]) -> Task | None:
    """A pretend model that follows a script. It wants to use its tool until that has worked."""
    return None if results else task


def refund(key: str, order: int) -> str:
    """The payment service recognizes a key. So the same one a second time changes nothing."""
    headers = {"Idempotency-Key": key}
    asked = {"order": order, "amount": "8.00"}
    return call("POST", f"{PAYMENTS}/refunds", json=asked, headers=headers)["id"]


def ship(reference: str, order: int) -> str:
    """The warehouse ships a mug each time you ask."""
    asked = {"order": order, "reference": reference}
    return call("POST", f"{WAREHOUSE}/shipments", json=asked)["id"]


def find_parcel(reference: str) -> str | None:
    """But it can be asked what it has shipped."""
    parcels = call("GET", f"{WAREHOUSE}/shipments", params={"reference": reference})
    return parcels[0]["id"] if parcels else None


def send_email(order: int) -> str:
    """The email service knows no keys, and nobody can ask it anything."""
    asked = {"order": order, "text": "Sorry for the mug!"}
    return call("POST", f"{EMAILS}/emails", json=asked)["id"]


def call(method: str, url: str, **more: Any) -> Any:
    reply = httpx.request(method, url, timeout=30, **more)
    reply.raise_for_status()
    return reply.json()
