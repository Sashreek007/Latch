"""The facts that Latch writes down about a run.

An event says what already happened, so it never changes. A run's list of events only grows.
"""

from collections.abc import Mapping
from typing import Literal

from pydantic import BaseModel, JsonValue


class RunStarted(BaseModel, frozen=True):
    type: Literal["run_started"] = "run_started"
    agent: str
    task: str


class ActionPlanned(BaseModel, frozen=True):
    """The next action is chosen. Nothing has been sent yet."""

    type: Literal["action_planned"] = "action_planned"
    action_id: str
    tool: str
    arguments: Mapping[str, JsonValue]


class ActionSettled(BaseModel, frozen=True):
    """We know for certain how an action ended."""

    type: Literal["action_settled"] = "action_settled"
    action_id: str
    outcome: Literal["happened", "did_not_happen", "refused"]
    result: str


class RunFinished(BaseModel, frozen=True):
    type: Literal["run_finished"] = "run_finished"
    answer: str


# One of these. A new kind of event has to be added here too.
Event = RunStarted | ActionPlanned | ActionSettled | RunFinished
