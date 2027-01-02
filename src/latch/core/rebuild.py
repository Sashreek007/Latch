"""What the other tables have to look like, worked out again from nothing but a run's events.

The store writes the tables step by step. This does the same in another way, so that the two can be
compared. If they ever differ, the events are right.
"""

from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Literal

from latch.core.actions import ActionStatus
from latch.core.events import (
    ActionPlanned,
    ActionSent,
    ActionSettled,
    ActionUnsure,
    Event,
    PersonDecided,
    RunCancelled,
    RunFinished,
    RunStarted,
    RunStopped,
    RunWaiting,
    TryFailed,
)
from latch.core.money import NOTHING, Money


@dataclass
class Book:
    """One budget of the run."""

    most: Money
    held: Money = NOTHING
    spent: Money = NOTHING

    def change(self, most: int = 0, held: int = 0, spent: int = 0) -> None:
        self.most = Money(self.most + most)
        self.held = Money(self.held + held)
        self.spent = Money(self.spent + spent)


@dataclass
class HeldMoney:
    """The money for one try of an action."""

    action_id: str
    number: int  # of the try
    budget: str
    amount: Money
    status: Literal["held", "spent", "released"] = "held"


@dataclass
class Tables:
    actions: dict[str, tuple[str, ActionStatus]] = field(
        default_factory=dict[str, tuple[str, ActionStatus]]
    )  # the tool of each action, and where it is
    budgets: dict[str, Book] = field(default_factory=dict[str, Book])  # only the run's own
    holds: list[HeldMoney] = field(default_factory=list[HeldMoney])

    def add(self, event: Event) -> None:
        """What changes with this event."""
        match event:
            case RunStarted(budgets=budgets):
                self.budgets = {name: Book(most) for name, most in budgets.items()}
            case ActionPlanned(action_id=action_id, tool=tool):
                self.actions[action_id] = (tool, "planned")
            case ActionSent(action_id=action_id, hold=hold):
                self.move(action_id, "sent")
                if hold is not None:
                    self.settle(action_id, cost=None)  # an earlier try may have cost all of it
                    number = 1 + sum(each.action_id == action_id for each in self.holds)
                    self.holds.append(HeldMoney(action_id, number, hold.budget, hold.amount))
                    if hold.budget in self.budgets:
                        self.budgets[hold.budget].change(held=hold.amount)
            case ActionUnsure(action_id=action_id, cost=cost):
                self.move(action_id, "unsure")
                if cost is not None:
                    self.settle(action_id, cost)
            case ActionSettled(action_id=action_id, outcome=outcome, cost=cost):
                self.move(action_id, "settled")
                nothing = cost is None and outcome != "happened"
                self.settle(action_id, NOTHING if nothing else cost)
            case PersonDecided(budget=budget, added=added):
                if budget in self.budgets and added is not None:
                    self.budgets[budget].change(most=added)
            case RunFinished() | RunStopped() | RunCancelled() | TryFailed() | RunWaiting():
                pass

    def move(self, action_id: str, status: ActionStatus) -> None:
        tool, _ = self.actions[action_id]
        self.actions[action_id] = (tool, status)

    def settle(self, action_id: str, cost: Money | None) -> None:
        """The money isn't held any more. None means that all of it is gone."""
        for hold in self.holds:
            if hold.action_id == action_id and hold.status == "held":
                hold.status = "released" if cost == NOTHING else "spent"
                if hold.budget in self.budgets:
                    gone = hold.amount if cost is None else cost
                    self.budgets[hold.budget].change(held=-hold.amount, spent=gone)


def rebuild(events: Sequence[Event]) -> Tables:
    tables = Tables()
    for event in events:
        tables.add(event)
    return tables
