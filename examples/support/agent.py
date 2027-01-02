"""The mug shop's agents. Their models only follow a script, so they always do the same."""

from dataclasses import replace

from examples.support.tools import (
    add_note,
    look_up_order,
    refund,
    send_email,
    ship_replacement,
)
from latch.core.money import usd
from latch.core.steps import Answer, UseTool
from latch.models.scripted import ScriptedModel
from latch.worker.loop import Agent

where_is_it = ScriptedModel(
    [
        UseTool(tool="look_up_order", arguments={"order": 1042}),
        Answer(text="Order 1042 is one blue mug, and it was delivered."),
    ],
    wait=1,
)
support = Agent(name="support", model=where_is_it, tools=[look_up_order])

notes = Agent(
    name="notes",
    model=ScriptedModel(
        [
            UseTool(tool="add_note", arguments={"order": 1042, "text": "The handle is broken"}),
            Answer(text="I wrote it down for the shop."),
        ],
        wait=1,
    ),
    tools=[add_note],
)

refunds = Agent(
    name="refunds",
    model=ScriptedModel(
        [
            UseTool(tool="refund", arguments={"order": 1042, "amount": "8.00"}),
            Answer(text="You get your $8 back."),
        ],
        wait=1,
    ),
    tools=[refund],
    budgets={"refunds": usd("300")},
)

# More than $50, so a person has to approve it.
big_refunds = replace(
    refunds,
    name="big_refunds",
    model=ScriptedModel(
        [
            UseTool(tool="refund", arguments={"order": 1045, "amount": "220.00"}),
            Answer(text="You get your $220 back."),
        ],
        wait=1,
    ),
)

replacements = Agent(
    name="replacements",
    model=ScriptedModel(
        [
            UseTool(tool="ship_replacement", arguments={"order": 1042}),
            Answer(text="A new mug is on its way."),
        ],
        wait=1,
    ),
    tools=[ship_replacement],
)

emails = Agent(
    name="emails",
    model=ScriptedModel(
        [
            UseTool(tool="send_email", arguments={"order": 1042, "text": "Sorry for the mug!"}),
            Answer(text="I wrote to the customer."),
        ],
        wait=1,
    ),
    tools=[send_email],
)

# A scripted model is free. This one has a pretend price, and a budget that's soon empty.
thrifty = Agent(
    name="thrifty",
    model=replace(where_is_it, most=usd("0.05"), price=usd("0.02")),
    tools=[look_up_order],
    budgets={"model": usd("0.06")},
    instructions="Use as few words as you can.",
)

everything = Agent(
    name="everything",
    model=ScriptedModel(
        [
            UseTool(tool="look_up_order", arguments={"order": 1042}),
            UseTool(tool="add_note", arguments={"order": 1042, "text": "The handle is broken"}),
            UseTool(tool="refund", arguments={"order": 1042, "amount": "8.00"}),
            UseTool(tool="ship_replacement", arguments={"order": 1042}),
            UseTool(tool="send_email", arguments={"order": 1042, "text": "Sorry for the mug!"}),
            Answer(text="You get your $8 back, and a new mug is on its way."),
        ],
        wait=1,
    ),
    tools=[look_up_order, add_note, refund, ship_replacement, send_email],
    budgets={"refunds": usd("300")},
)
