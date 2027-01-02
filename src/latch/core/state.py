"""Where a run is now. It follows from the run's events, so it can always be worked out again."""

from collections.abc import Iterable
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Literal

from latch.core.actions import ActionStatus
from latch.core.events import (
    MODEL,
    ActionPlanned,
    ActionSent,
    ActionSettled,
    ActionUnsure,
    EmptyBudget,
    Event,
    Outcome,
    PersonDecided,
    RunCancelled,
    RunFinished,
    RunStarted,
    RunStopped,
    RunWaiting,
    TryFailed,
)
from latch.core.money import Money, in_dollars

Status = Literal["ready", "waiting", "done", "stopped", "cancelled"]


@dataclass(frozen=True)
class RunState:
    """What we need to know to choose the next step. Nobody can change it, only make a new one."""

    status: Status = "ready"
    open_action: ActionPlanned | None = None  # planned, but we don't know yet how it ended
    action_status: ActionStatus = "settled"  # where the last action is
    key_until: datetime | None = None  # how long the service remembers the last action's key
    certain_at: datetime | None = None  # when the last action can't arrive any more
    held: Money | None = None  # the money that's set aside for the last action
    steps: int = 0  # how many actions have ended
    steps_before: int = 0  # how many of them had ended when a person helped the last time
    last_tool: str | None = None  # the tool of the last action that ended
    last_outcome: Outcome | None = None
    last_result: str | None = None
    failed_tries: int = 0  # since the last time that something worked
    last_problem: str | None = None  # why the last one failed
    trouble: str | None = None  # a person has to see this before the next step
    empty: EmptyBudget | None = None  # the run waits because this has run out
    approve: str | None = None  # the run waits for a yes to the action with this fingerprint
    approved: str | None = None  # the action with this fingerprint got a yes
    cancel_asked: bool = False  # the run ends as soon as nothing is open any more


def apply(state: RunState, event: Event) -> RunState:
    """The state after this event. The old state stays as it was."""
    match event:
        case RunStarted():
            return replace(state, status="ready")
        case ActionPlanned():
            return replace(
                state,
                open_action=event,
                action_status="planned",
                failed_tries=0,
                held=None,
                approved=None,  # a yes was only for the action before
            )
        case ActionSent(key_until=key_until, certain_at=certain_at, hold=hold):
            return replace(
                state,
                action_status="sent",
                key_until=key_until,
                certain_at=certain_at,
                held=hold.amount if hold else state.held,  # a later try may use the same money
            )
        case ActionUnsure(reason=reason, cost=cost):
            return replace(
                state,
                action_status="unsure",
                held=state.held if cost is None else None,
                failed_tries=state.failed_tries + 1,
                last_problem=reason,
            )
        case TryFailed(reason=reason):
            return replace(state, failed_tries=state.failed_tries + 1, last_problem=reason)
        case ActionSettled(outcome=outcome, cost=cost):
            tool = state.open_action.tool if state.open_action else None
            trouble = None
            if cost is not None and state.held is not None and cost > state.held:
                most = in_dollars(state.held)  # so our limits can't be trusted
                trouble = f"{tool} cost ${in_dollars(cost)}, and only ${most} was held"
            if tool == MODEL and outcome != "happened":  # asking again at once would cost the same
                trouble = f"The model gave no answer. {event.result}"
            return replace(
                state,
                open_action=None,
                action_status="settled",
                steps=state.steps + 1,
                last_tool=tool,
                last_outcome=outcome,
                last_result=event.result,
                failed_tries=0,
                trouble=trouble,
            )
        case RunWaiting(empty=empty, approve=approve):
            return replace(state, status="waiting", empty=empty, approve=approve)
        case PersonDecided(decision=decision, fingerprint=fingerprint):
            return replace(
                state,
                status="ready",
                failed_tries=0,
                steps_before=state.steps,
                trouble=None,
                empty=None,
                approve=None,
                approved=fingerprint or state.approved,  # other decisions don't undo a yes
                cancel_asked=state.cancel_asked or decision == "cancel",
            )
        case RunFinished():
            return replace(state, status="done")
        case RunStopped():
            return replace(state, status="stopped")
        case RunCancelled():
            return replace(state, status="cancelled")


def fold(events: Iterable[Event]) -> RunState:
    """Where the run is after all of these events."""
    state = RunState()
    for event in events:
        state = apply(state, event)
    return state
