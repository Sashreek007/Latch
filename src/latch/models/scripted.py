"""A model that reads its answers from a list. It always says the same, and it costs nothing."""

import asyncio
from collections.abc import Sequence
from dataclasses import dataclass

from latch.core.events import ActionPlanned, ActionSettled, Event
from latch.core.money import NOTHING, Money
from latch.core.steps import MODEL, Answer, UseTool
from latch.models.model import Reply


@dataclass(frozen=True)
class ScriptedModel:
    script: Sequence[UseTool | Answer]
    wait: float = 0  # seconds before each answer
    most: Money = NOTHING  # a pretend price, so that Latch has something to count
    price: Money | None = None  # what each answer really costs, if it isn't the most

    async def most_it_can_cost(self, events: Sequence[Event]) -> Money:
        """How much Latch has to hold before it asks."""
        return self.most

    async def ask(self, events: Sequence[Event]) -> Reply:
        """The next answer in the script. The events say how many it already gave."""
        await asyncio.sleep(self.wait)
        asked = {e.action_id for e in events if isinstance(e, ActionPlanned) and e.tool == MODEL}
        given = [
            e
            for e in events
            if isinstance(e, ActionSettled) and e.action_id in asked and e.outcome == "happened"
        ]
        return Reply(self.script[len(given)], self.price)
