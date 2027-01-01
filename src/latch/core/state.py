"""Where a run is now. It follows from the run's events, so it can always be worked out again."""

from collections.abc import Iterable
from dataclasses import dataclass, replace
from typing import Literal

from latch.core.events import (
    ActionPlanned,
    ActionSent,
    ActionSettled,
    Event,
    RunFinished,
    RunStarted,
    RunStopped,
)

Status = Literal["ready", "done", "stopped"]


@dataclass(frozen=True)
class RunState:
    """What we need to know to choose the next step. Nobody can change it, only make a new one."""

    status: Status = "ready"
    open_action: ActionPlanned | None = None  # planned, but we don't know yet how it ended
    sent: bool = False  # it may have happened already
    steps: int = 0  # how many actions have ended
    last_tool: str | None = None  # the tool of the last action that ended
    last_result: str | None = None


def apply(state: RunState, event: Event) -> RunState:
    """The state after this event. The old state stays as it was."""
    match event:
        case RunStarted():
            return replace(state, status="ready")
        case ActionPlanned():
            return replace(state, open_action=event)
        case ActionSent():
            return replace(state, sent=True)
        case ActionSettled():
            return replace(
                state,
                open_action=None,
                sent=False,
                steps=state.steps + 1,
                last_tool=state.open_action.tool if state.open_action else None,
                last_result=event.result,
            )
        case RunFinished():
            return replace(state, status="done")
        case RunStopped():
            return replace(state, status="stopped")


def fold(events: Iterable[Event]) -> RunState:
    """Where the run is after all of these events."""
    state = RunState()
    for event in events:
        state = apply(state, event)
    return state
