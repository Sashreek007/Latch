"""Keeps one row for each action, so that nobody has to read all events to find one."""

from uuid import UUID

from psycopg import AsyncConnection

from latch.core.actions import ActionStatus, WrongMove, before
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
from latch.core.money import NOTHING
from latch.store import budgets


async def update(connection: AsyncConnection, run_id: UUID, event: Event) -> None:
    """Brings the event's action and its money up to date.

    Has to be in the transaction that saves the event. Raises NotEnough if there's no money left.
    """
    match event:
        case ActionPlanned(action_id=action_id, tool=tool):
            await connection.execute(
                "INSERT INTO actions (run_id, action_id, tool, status)"
                " VALUES (%s, %s, %s, 'planned')",
                [run_id, action_id, tool],
            )
        case ActionSent(action_id=action_id, hold=hold):
            await move(connection, run_id, action_id, "sent")
            if hold is not None:
                # If an earlier try has held money too, that may be gone. So it counts as spent.
                await budgets.settle(connection, run_id, action_id, cost=None)
                await budgets.hold(connection, run_id, action_id, hold.budget, hold.amount)
        case ActionSettled(action_id=action_id, outcome=outcome, cost=cost):
            await move(connection, run_id, action_id, "settled")
            if cost is None and outcome != "happened":
                cost = NOTHING
            await budgets.settle(connection, run_id, action_id, cost)
        case ActionUnsure(action_id=action_id, cost=cost):
            await move(connection, run_id, action_id, "unsure")
            if cost is not None:  # otherwise it may have happened, so its money stays held
                await budgets.settle(connection, run_id, action_id, cost)
        case PersonDecided(budget=budget, added=added):
            if budget is not None and added is not None:
                await budgets.add(connection, run_id, budget, added)
        case RunStarted() | RunFinished() | RunStopped() | RunCancelled():
            pass
        case TryFailed() | RunWaiting():
            pass


async def move(
    connection: AsyncConnection, run_id: UUID, action_id: str, status: ActionStatus
) -> None:
    """Raises WrongMove if the action can't go there from where it is now."""
    allowed = before(status)
    cursor = await connection.execute(
        "UPDATE actions SET status = %s WHERE run_id = %s AND action_id = %s AND status = ANY(%s)",
        [status, run_id, action_id, allowed],
    )
    if cursor.rowcount == 0:
        places = " or ".join(allowed) or "nothing"
        raise WrongMove(f"Action {action_id!r} can't be {status} now, only after {places}")
