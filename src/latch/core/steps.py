"""What to do next in a run. It only says so. The worker does it."""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Annotated, Literal

from pydantic import BaseModel, Field, JsonValue, TypeAdapter

from latch.core.events import ActionPlanned, Text
from latch.core.state import RunState

# Asking the model is an action like any other. This is the name of its tool.
MODEL = "model"


class UseTool(BaseModel, frozen=True, extra="forbid", allow_inf_nan=False):
    """The model wants us to use a tool."""

    type: Literal["use_tool"] = "use_tool"
    tool: str
    arguments: Mapping[str, JsonValue]


class Answer(BaseModel, frozen=True, extra="forbid"):
    """The model is finished, and this is its answer."""

    type: Literal["answer"] = "answer"
    text: Text


_reader: TypeAdapter[UseTool | Answer] = TypeAdapter(
    Annotated[UseTool | Answer, Field(discriminator="type")]
)


@dataclass(frozen=True)
class Plan:
    """Save that this is the next action. Don't do it yet."""

    tool: str
    arguments: Mapping[str, JsonValue]


@dataclass(frozen=True)
class Do:
    """Do the action that was planned."""

    action: ActionPlanned


@dataclass(frozen=True)
class Finish:
    answer: str


def next_step(state: RunState) -> Plan | Do | Finish | None:
    """None means that the run is done."""
    if state.status == "done":
        return None
    if state.open_action is not None:
        return Do(state.open_action)
    if state.last_tool != MODEL or state.last_result is None:
        return Plan(MODEL, {})

    match _reader.validate_json(state.last_result):
        case UseTool(tool=tool, arguments=arguments):
            return Plan(tool, arguments)
        case Answer(text=text):
            return Finish(text)
