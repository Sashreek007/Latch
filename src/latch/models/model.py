"""What Latch needs from a model. The script fits, and so does a real one."""

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Protocol

from latch.core.events import Event
from latch.core.money import Money
from latch.core.steps import Answer, UseTool


@dataclass(frozen=True)
class Reply:
    step: UseTool | Answer  # what the model wants to do next
    cost: Money | None = None  # None means as much as we expected


class Model(Protocol):
    """Every class with these two methods is a model. It doesn't have to say so."""

    async def most_it_can_cost(self, events: Sequence[Event]) -> Money:
        """The highest possible price of the next question. Latch holds that much first."""
        ...

    async def ask(self, events: Sequence[Event]) -> Reply:
        """What should happen next in a run that has these events?"""
        ...
