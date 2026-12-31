"""The mug shop's agent. Its model only follows a script, so it always looks up order 1042."""

from examples.support.tools import look_up_order
from latch.core.steps import Answer, UseTool
from latch.models.scripted import ScriptedModel
from latch.worker.loop import Agent

support = Agent(
    name="support",
    model=ScriptedModel(
        [
            UseTool(tool="look_up_order", arguments={"order": 1042}),
            Answer(text="Order 1042 is one blue mug, and it was delivered."),
        ],
        wait=1,
    ),
    tools={"look_up_order": look_up_order},
)
