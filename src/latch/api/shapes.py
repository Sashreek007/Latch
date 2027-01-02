"""What the API takes, and what it sends back. The page learns these types from here.

All money is in millionths of a dollar, like everywhere in Latch. Only what a person types in is
text, like "8.50".
"""

from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, BeforeValidator, Field, WithJsonSchema

from latch.core.events import MODEL, ActionPlanned, EmptyBudget, Hold, SavedEvent
from latch.core.money import Money, usd
from latch.core.person import Choice
from latch.core.summary import Summary
from latch.store.budgets import Budget
from latch.store.reading import Answered, Spent, Whereabouts
from latch.store.runs import Place


def _dollars(text: object) -> Money:
    if not isinstance(text, str):
        raise ValueError('Write dollars as text, like "8.50"')
    return usd(text)


Dollars = Annotated[Money, BeforeValidator(_dollars), WithJsonSchema({"type": "string"})]


class Filter(BaseModel, extra="forbid"):
    """Which runs to list. Everything that can stand behind `/api/runs?`."""

    place: list[Place] = []  # all of them, if nothing is said
    text: str = ""
    agent: str | None = None
    since: AwareDatetime | None = None
    until: AwareDatetime | None = None
    sort: Literal["started", "took", "cost"] = "started"
    budget: str = MODEL  # which money, if it's sorted by cost
    down: bool = True
    page: int = Field(0, ge=0)


class NewRun(BaseModel, extra="forbid"):
    agent: str
    task: str = Field(min_length=1)


class Approve(BaseModel, extra="forbid"):
    """Yes, to exactly the action with this fingerprint."""

    decision: Literal["approve"]
    action_id: str
    fingerprint: str


class Refuse(BaseModel, extra="forbid"):
    decision: Literal["refuse"]
    action_id: str


class FoundOut(BaseModel, extra="forbid"):
    """A person has looked if the action happened."""

    decision: Literal["happened", "did_not_happen"]
    action_id: str


class GoOn(BaseModel, extra="forbid"):
    """Try it again, maybe with more money."""

    decision: Literal["go_on"]
    add: Dollars | None = None


Decision = Annotated[Approve | Refuse | FoundOut | GoOn, Field(discriminator="decision")]


class Problem(BaseModel):
    """Why something didn't work, in one sentence for a person."""

    detail: str


class Me(BaseModel):
    """Who is signed in."""

    name: str
    until: datetime


class Question(BaseModel):
    """What a run is waiting for."""

    run_id: UUID
    agent: str
    task: str
    since: datetime
    reason: str
    choices: list[Choice]  # what a person can say
    action: ActionPlanned | None  # the one that it's about
    fingerprint: str | None  # has to come back with a yes, so that it's for what you saw
    spends: Hold | None  # the money that a yes would set aside
    empty: EmptyBudget | None  # the money that has run out
    budgets: list[Budget]


class Run(BaseModel):
    """Everything about one run, as it was at one moment."""

    id: UUID
    agent: str
    task: str
    now: datetime  # so that the page counts seconds with this clock, and not with its own
    where: Whereabouts
    steps: int  # how many actions have ended
    most_steps: int  # then Latch stops the run
    budgets: list[Budget]  # its own ones, and the ones that all runs share
    question: Question | None
    events: list[SavedEvent]


class Row(BaseModel):
    """One run in a list."""

    id: UUID
    agent: str
    task: str
    started_at: datetime
    ended_at: datetime | None
    where: Whereabouts
    summary: Summary
    money: list[Spent]


class Runs(BaseModel):
    """One page of the list."""

    now: datetime
    places: dict[Place, int]  # how many of the runs that fit are in each place
    total: int  # how many that is, in the places that were asked for
    exact: bool  # False if no run has all the words, and these only come closest
    agents: list[str]  # all there are
    runs: list[Row]


class Questions(BaseModel):
    """Everything that needs a person, and what people have said before. The newest come first."""

    now: datetime
    waiting: list[Question]
    answered: list[Answered]
