"""Where a run is now. It follows from the run's events, so it can always be worked out again."""

from collections.abc import Iterable
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Literal

from latch.core.actions import ActionStatus
from latch.core.events import (
    ActionPlanned,
    ActionSent,
    ActionSettled,
    ActionUnsure,
    Event,
    Outcome,
    PersonDecided,
    RunFinished,
    RunStarted,
    RunStopped,
    RunWaiting,
    TryFailed,
)

Status = Literal["ready", "waiting", "done", "stopped"]


@dataclass(frozen=True)
class RunState:
    """What we need to know to choose the next step. Nobody can change it, only make a new one."""

    status: Status = "ready"
    open_action: ActionPlanned | None = None  # planned, but we don't know yet how it ended
    action_status: ActionStatus = "settled"  # where the last action is
    key_until: datetime | None = None  # how long the service remembers the last action's key
    certain_at: datetime | None = None  # when the last action can't arrive any more
    steps: int = 0  # how many actions have ended
    steps_before: int = 0  # how many of them had ended when a person helped the last time
    last_tool: str | None = None  # the tool of the last action that ended
    last_outcome: Outcome | None = None
    last_result: str | None = None
    failed_tries: int = 0  # since the last time that something worked
    last_problem: str | None = None  # why the last one failed


def apply(state: RunState, event: Event) -> RunState:
    """The state after this event. The old state stays as it was."""
    match event:
        case RunStarted():
            return replace(state, status="ready")
        case ActionPlanned():
            return replace(state, open_action=event, action_status="planned", failed_tries=0)
        case ActionSent(key_until=key_until, certain_at=certain_at):
            return replace(state, action_status="sent", key_until=key_until, certain_at=certain_at)
        case ActionUnsure(reason=reason):
            tries = state.failed_tries + 1
            return replace(state, action_status="unsure", failed_tries=tries, last_problem=reason)
        case TryFailed(reason=reason):
            return replace(state, failed_tries=state.failed_tries + 1, last_problem=reason)
        case ActionSettled():
            return replace(
                state,
                open_action=None,
                action_status="settled",
                steps=state.steps + 1,
                last_tool=state.open_action.tool if state.open_action else None,
                last_outcome=event.outcome,
                last_result=event.result,
                failed_tries=0,
            )
        case RunWaiting():
            return replace(state, status="waiting")
        case PersonDecided():
            return replace(state, status="ready", failed_tries=0, steps_before=state.steps)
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
