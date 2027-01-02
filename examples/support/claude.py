"""The mug shop's agent with a real model. It costs money, so it's in a file of its own.

Claude Sonnet is the model, unless CLAUDE_MODEL names another one.
"""

import os

from examples.support.tools import (
    add_note,
    look_up_order,
    refund,
    send_email,
    ship_replacement,
)
from latch.core.money import usd
from latch.models.claude import Claude
from latch.worker.loop import Agent

INSTRUCTIONS = """\
You help the customers of a small shop that sells mugs. Each message is from one customer.

Look up the order before you do anything else. If something arrived broken, the customer gets the \
price back or a new one, whatever they ask for. Never give back more than they paid.

Write a short note about what you did, for the people in the shop. Only send an email if the \
customer asks for one. In the end, tell the customer in one or two sentences what you did. \
If a tool says no, tell them that too."""

helper = Agent(
    name="helper",
    model=Claude(os.environ.get("CLAUDE_MODEL") or "claude-sonnet-5-6"),
    tools=[look_up_order, add_note, refund, ship_replacement, send_email],
    budgets={"model": usd("0.50"), "refunds": usd("300")},
    instructions=INSTRUCTIONS,
)
