"""What to do next in a run. It only says so. The worker does it."""

from dataclasses import dataclass
from typing import Annotated, Literal

from pydantic import BaseModel, Field, TypeAdapter

from latch.core.cancel import ending
from latch.core.events import MODEL, ActionPlanned, Arguments, Event, Text
from latch.core.retry import MAX_TRIES
from latch.core.state import RunState

MAX_STEPS = 50  # a run that needs more is probably going in circles


class UseTool(BaseModel, frozen=True, extra="forbid", allow_inf_nan=False):
    """The model wants us to use a tool."""

    type: Literal["use_tool"] = "use_tool"
    tool: Text
    arguments: Arguments


class Answer(BaseModel, frozen=True, extra="forbid"):
    """The model is finished, and this is its answer."""

    type: Literal["answer"] = "answer"
    text: Text


_reader: TypeAdapter[UseTool | Answer] = TypeAdapter(
    Annotated[UseTool | Answer, Field(discriminator="type")]
)


@dataclass(frozen=True)
class Plan:
    """Save that this is the next action, before anybody does it."""

    tool: str
    arguments: Arguments


@dataclass(frozen=True)
class Do:
    """Do the action that was planned."""

    action: ActionPlanned
    unsure: bool  # an earlier try may have happened


@dataclass(frozen=True)
class Doubt:
    """Save that nobody knows how this action ended."""

    action_id: str


@dataclass(frozen=True)
class Wait:
    """Save that a person has to help."""

    reason: str


@dataclass(frozen=True)
class Finish:
    answer: str


@dataclass(frozen=True)
class Stop:
    reason: str


@dataclass(frozen=True)
class Cancel:
    """Save this. A person has cancelled the run, and nothing that was sent is open any more."""

    event: Event


def next_step(state: RunState) -> Plan | Do | Doubt | Wait | Finish | Stop | Cancel | None:
    """None means that there's nothing left to do."""
    if state.status != "ready":
        return None
    if state.cancel_asked and (events := ending(state)):
        return Cancel(events[0])
    if state.failed_tries >= MAX_TRIES:
        return Wait(f"It failed {MAX_TRIES} times. The last time: {state.last_problem}")
    if state.open_action is not None:
        if state.action_status == "sent":  # by a worker that never saved a result
            return Doubt(state.open_action.action_id)
        return Do(state.open_action, unsure=state.action_status == "unsure")

    plan = Plan(MODEL, {})
    answered = state.last_tool == MODEL and state.last_outcome == "happened"
    if answered and state.last_result is not None:
        reply = _reader.validate_json(state.last_result)
        if isinstance(reply, Answer):
            return Finish(reply.text)
        plan = Plan(reply.tool, reply.arguments)

    if state.trouble is not None:
        return Wait(state.trouble)
    if state.steps - state.steps_before >= MAX_STEPS:
        return Stop(f"It wasn't finished after {state.steps} steps")
    return plan
