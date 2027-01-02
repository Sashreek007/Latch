"""The facts that Latch writes down about a run.

An event says what already happened, so it never changes. A run's list of events only grows.
"""

import re
from dataclasses import dataclass
from datetime import datetime
from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, Field, JsonValue, TypeAdapter

from latch.core.money import Money


def _storable(text: str) -> str:
    """Puts a � where Postgres can't store the character: a zero, or half of an emoji."""
    return re.sub(r"[\x00\ud800-\udfff]", "�", text)


def _all_storable(value: JsonValue) -> JsonValue:
    match value:
        case str():
            return _storable(value)
        case list():
            return [_all_storable(item) for item in value]
        case dict():
            return {_storable(key): _all_storable(item) for key, item in value.items()}
        case _:
            return value


# Text from outside. Saving it must never fail, because what it says already happened.
Text = Annotated[str, AfterValidator(_storable)]
Arguments = Annotated[dict[str, JsonValue], AfterValidator(_all_storable)]


# Asking the model is an action like any other. This is the name of its tool.
MODEL = "model"

# How an action can end. There's no word for "unsure" here, because then it hasn't ended.
Outcome = Literal["happened", "did_not_happen", "refused"]


class ToolDescription(BaseModel, frozen=True, extra="forbid"):
    """What the model is told about a tool."""

    name: str
    description: str
    arguments: dict[str, JsonValue]  # a JSON schema, which says what the model may write


class RunStarted(BaseModel, frozen=True, extra="forbid"):
    """What the model is told is saved too, so it stays the same if somebody edits the agent."""

    type: Literal["run_started"] = "run_started"
    agent: str
    task: Text
    budgets: dict[str, Money] = {}  # the most that the run may spend, by name
    instructions: str = ""
    tools: list[ToolDescription] = []


class ActionPlanned(BaseModel, frozen=True, extra="forbid", allow_inf_nan=False):
    """The next action is chosen. Nothing has been sent yet."""

    type: Literal["action_planned"] = "action_planned"
    action_id: str
    tool: Text
    arguments: Arguments


class Hold(BaseModel, frozen=True, extra="forbid"):
    """Money that's set aside, so that nobody else can spend it."""

    budget: str
    amount: Money


class ActionSent(BaseModel, frozen=True, extra="forbid"):
    """The action is about to be sent. From now on it may have happened, even after a crash."""

    type: Literal["action_sent"] = "action_sent"
    action_id: str
    key_until: datetime | None = None  # the service may have forgotten the key after this
    certain_at: datetime | None = None  # it can't arrive any more after this
    hold: Hold | None = None


class ActionSettled(BaseModel, frozen=True, extra="forbid"):
    """We know for certain how an action ended."""

    type: Literal["action_settled"] = "action_settled"
    action_id: str
    outcome: Outcome
    result: Text
    cost: Money | None = None  # None means what was held for it, if it happened
    reply: Arguments | None = None  # the model's whole reply, in its own format


class ActionUnsure(BaseModel, frozen=True, extra="forbid"):
    """It was sent, but there was no clear answer. So it may have happened, or not."""

    type: Literal["action_unsure"] = "action_unsure"
    action_id: str
    reason: Text
    cost: Money | None = None  # if at least that is certain


class TryFailed(BaseModel, frozen=True, extra="forbid"):
    """A step ended with an error, but nothing was sent. So it can simply be done again."""

    type: Literal["try_failed"] = "try_failed"
    reason: Text


class EmptyBudget(BaseModel, frozen=True, extra="forbid"):
    """There isn't enough left in it for the next step."""

    name: str
    shared: bool  # by all runs, so it isn't only about this one


class RunWaiting(BaseModel, frozen=True, extra="forbid"):
    """Latch can't go on by itself. Nobody works on the run until a person has helped."""

    type: Literal["run_waiting"] = "run_waiting"
    reason: Text
    empty: EmptyBudget | None = None  # if it waits for money
    approve: str | None = None  # if it waits for a yes, the fingerprint of the action
    spends: Hold | None = None  # and the money that a yes would set aside


class PersonDecided(BaseModel, frozen=True, extra="forbid"):
    """A person has helped, so the run can go on. Or nobody wants it any more."""

    type: Literal["person_decided"] = "person_decided"
    decision: Literal["happened", "did_not_happen", "go_on", "approved", "refused", "cancel"]
    action_id: str | None = None  # the action that it's about, if it's about one
    fingerprint: str | None = None  # the yes only counts for exactly this
    budget: str | None = None  # the run may spend more from this one
    added: Money | None = None  # so much more
    by: Text | None = None  # who it was, or None for the decisions from before


class RunFinished(BaseModel, frozen=True, extra="forbid"):
    type: Literal["run_finished"] = "run_finished"
    answer: Text


class RunStopped(BaseModel, frozen=True, extra="forbid"):
    """Latch gave up on the run. Nobody works on it any more."""

    type: Literal["run_stopped"] = "run_stopped"
    reason: str


class RunCancelled(BaseModel, frozen=True, extra="forbid"):
    """A person didn't want the run any more. All its actions are settled."""

    type: Literal["run_cancelled"] = "run_cancelled"


# One of these. A new kind of event has to be added here too.
Event = (
    RunStarted
    | ActionPlanned
    | ActionSent
    | ActionSettled
    | ActionUnsure
    | TryFailed
    | RunWaiting
    | PersonDecided
    | RunFinished
    | RunStopped
    | RunCancelled
)


@dataclass(frozen=True)
class SavedEvent:
    """An event, and what was saved with it."""

    number: int  # the run's first event has number 1
    at: datetime
    worker: str | None  # who saved it, or None if it was a person
    ticket: int | None
    event: Event


# Looks at `type` first, to know which kind of event to make.
_reader: TypeAdapter[Event] = TypeAdapter(Annotated[Event, Field(discriminator="type")])


def to_json(event: Event) -> str:
    return event.model_dump_json()


def from_json(text: str) -> Event:
    """Raises a ValidationError if the text isn't exactly one of the events."""
    return _reader.validate_json(text)
