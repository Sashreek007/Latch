"""The agent with Latch. Each tool only says what its service can do, and Latch does the rest.

LATCH_AGENTS=compare.with_latch uv run latch start refund 1042
LATCH_AGENTS=compare.with_latch uv run latch work
"""

import os
from asyncio import to_thread
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import timedelta
from typing import cast

from compare import shop
from latch.core.actions import Found, NotFound
from latch.core.events import MODEL, ActionPlanned, ActionSettled, Event, RunStarted
from latch.core.money import NOTHING, Money
from latch.core.steps import Answer, UseTool
from latch.models.model import Reply
from latch.tools.tool import tool
from latch.worker.loop import Agent

# How long a request can be on its way. In real life that's more like a minute.
LATE = timedelta(seconds=float(os.environ.get("LATE_WINDOW") or 60))


@tool(kind="keyed", key_lifetime=timedelta(hours=23))
async def refund(key: str, order: int) -> str:
    """Give a customer their money back."""
    return await to_thread(shop.refund, key, order)


async def find_parcel(key: str, order: int) -> Found | NotFound:
    parcel = await to_thread(shop.find_parcel, key)
    return Found(parcel) if parcel else NotFound()


@tool(kind="lookup", lookup=find_parcel, late_window=LATE)
async def parcel(key: str, order: int) -> str:
    """Send the customer a new mug."""
    return await to_thread(shop.ship, key, order)


@tool(kind="blind")
async def email(order: int) -> str:
    """Write an email to the customer."""
    return await to_thread(shop.send_email, order)


@dataclass(frozen=True)
class Script:
    """The same pretend model that the others use. The task of a run is the order's number."""

    async def most_it_can_cost(self, events: Sequence[Event]) -> Money:
        return NOTHING

    async def ask(self, events: Sequence[Event]) -> Reply:
        run = cast(RunStarted, events[0])
        tools = {e.action_id for e in events if isinstance(e, ActionPlanned) and e.tool != MODEL}
        ends = [e for e in events if isinstance(e, ActionSettled) and e.action_id in tools]
        results = [e.result for e in ends if e.outcome == "happened"]
        wish = shop.ask_model(cast(shop.Task, run.agent), results)
        if wish is None:
            return Reply(Answer(text="Done"))
        return Reply(UseTool(tool=wish, arguments={"order": int(run.task)}))


refunds = Agent("refund", Script(), [refund])
parcels = Agent("parcel", Script(), [parcel])
emails = Agent("email", Script(), [email])
