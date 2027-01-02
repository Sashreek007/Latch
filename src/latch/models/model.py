"""What Latch needs from a model. The script fits, and so does a real one."""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import timedelta
from typing import Protocol

from latch.core.actions import TryLater
from latch.core.events import Arguments, Event
from latch.core.money import Money
from latch.core.steps import Answer, UseTool


@dataclass(frozen=True)
class NoAnswer:
    """The model said no, or it was cut off in the middle. The same question won't help."""

    reason: str


@dataclass(frozen=True)
class Reply:
    step: UseTool | Answer | NoAnswer  # what the model wants to do next
    cost: Money | None = None  # None means as much as we expected
    whole: Arguments | None = None  # the reply in the model's own format. It's saved like this.


class NotBilled(TryLater):
    """A model raises this if it gave no answer, and it's certain that it costs nothing.

    After any other error, Latch counts the highest possible price.
    """

    def __init__(self, reason: str, wait: timedelta = timedelta(0)) -> None:
        super().__init__(reason, wait)


class Model(Protocol):
    """Every class with these two methods is a model. It doesn't have to say so."""

    async def most_it_can_cost(self, events: Sequence[Event]) -> Money:
        """The highest possible price of the next question. Latch holds that much first."""
        ...

    async def ask(self, events: Sequence[Event]) -> Reply:
        """What should happen next in a run that has these events?"""
        ...
