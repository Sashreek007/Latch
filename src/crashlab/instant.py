"""Agents whose tools and models take no time. So all the time that's left is Latch's own."""

import os
from datetime import timedelta

from latch.core.money import Money, usd
from latch.core.steps import Answer, UseTool
from latch.models.scripted import ScriptedModel
from latch.tools.tool import tool
from latch.worker.loop import Agent

# With THINKS=600, a worker holds its run for a long time. Then it's easy to kill it in between.
THINKS = float(os.environ.get("THINKS") or 0)


@tool(kind="keyed", key_lifetime=timedelta(hours=1), spends="payments")
async def pay(key: str, amount: Money) -> str:
    """Pay nothing, at once."""
    return "Paid"


# It has a budget for both, because that's the most work for Latch.
busy = Agent(
    "busy",
    ScriptedModel(
        [UseTool(tool="pay", arguments={"amount": "1.00"})] * 10 + [Answer(text="Done")],
        most=usd("0.01"),
    ),
    [pay],
    {"model": usd("1"), "payments": usd("10")},
)
thoughtful = Agent("thoughtful", ScriptedModel([Answer(text="Done")], wait=THINKS), [])
