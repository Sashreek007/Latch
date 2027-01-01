"""A model that reads its answers from a list. It's free, and it always says the same."""

import asyncio
from collections.abc import Sequence
from dataclasses import dataclass

from latch.core.events import ActionPlanned, ActionSettled, Event
from latch.core.steps import MODEL, Answer, UseTool


@dataclass(frozen=True)
class ScriptedModel:
    script: Sequence[UseTool | Answer]
    wait: float = 0  # seconds before each answer

    async def ask(self, events: Sequence[Event]) -> UseTool | Answer:
        """The next answer in the script. The events say how many it already gave."""
        await asyncio.sleep(self.wait)
        asked = {e.action_id for e in events if isinstance(e, ActionPlanned) and e.tool == MODEL}
        given = [
            e
            for e in events
            if isinstance(e, ActionSettled) and e.action_id in asked and e.outcome == "happened"
        ]
        return self.script[len(given)]
