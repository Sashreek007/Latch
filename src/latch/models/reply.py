"""What comes back from a model."""

from dataclasses import dataclass

from latch.core.money import Money
from latch.core.steps import Answer, UseTool


@dataclass(frozen=True)
class Reply:
    step: UseTool | Answer  # what the model wants to do next
    cost: Money | None = None  # None means as much as we expected
