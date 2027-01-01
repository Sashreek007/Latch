"""Works on runs, one step at a time. Everything it needs to know is in the run's events."""

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from contextlib import suppress
from dataclasses import dataclass
from datetime import timedelta
from functools import partial
from uuid import UUID

from psycopg import AsyncConnection, OperationalError

from latch.core.actions import DidNotHappen, Refused, StillUnsure
from latch.core.events import (
    ActionPlanned,
    ActionSent,
    ActionSettled,
    ActionUnsure,
    Event,
    RunFinished,
    RunStopped,
)
from latch.core.state import Status, apply, fold
from latch.core.steps import MODEL, Do, Doubt, Finish, Plan, Stop, next_step
from latch.models.scripted import ScriptedModel
from latch.store.clock import Clock
from latch.store.runs import LostLease, append, claim, history, put_back, renew
from latch.tools.tool import Kind, Tool, WrongRequest, find

LOOK_AGAIN = 1  # seconds, when there was nothing to claim
TRY_AGAIN = timedelta(minutes=1)  # when a run had an error


@dataclass(frozen=True)
class Agent:
    name: str
    model: ScriptedModel
    tools: Sequence[Tool]

    def __post_init__(self) -> None:
        names = [tool.name for tool in self.tools]
        for name in names:
            if names.count(name) > 1:
                raise ValueError(f"The agent {self.name!r} has two tools called {name!r}")


async def work(
    connection: AsyncConnection,
    clock: Clock,
    lease: timedelta,
    find_agent: Callable[[str], Agent],
    saved: Callable[[UUID, int, Event], None],
    failed: Callable[[UUID, Exception], None],
) -> None:
    """Calls `saved` for each event, and `failed` when a run has an error.

    Only ends with an OperationalError, when Postgres is gone.
    """
    while True:
        if not await take_a_turn(connection, clock, lease, find_agent, saved, failed):
            await clock.sleep(LOOK_AGAIN)


async def take_a_turn(
    connection: AsyncConnection,
    clock: Clock,
    lease: timedelta,
    find_agent: Callable[[str], Agent],
    saved: Callable[[UUID, int, Event], None],
    failed: Callable[[UUID, Exception], None],
) -> bool:
    """Claims a run, does one step and puts it back. False means there was nothing to claim."""
    claiming = asyncio.create_task(claim(connection, await clock.now(), lease))
    try:
        claimed = await asyncio.shield(claiming)
        if claimed is None:
            return False

        run_id, agent_name, ticket = claimed
        try:
            async with asyncio.TaskGroup() as tasks:
                heartbeat = tasks.create_task(keep_lease(connection, clock, lease, run_id, ticket))
                await step(connection, find_agent(agent_name), run_id, ticket, saved)
                heartbeat.cancel()
        except ExceptionGroup as group:
            error = group.exceptions[0]  # a TaskGroup wraps every error, so take it out again
            if isinstance(error, LostLease):
                return True  # the step was stopped, and the run is somebody else's problem now
            # If Postgres is gone, this fails too, and the worker has to connect again.
            await put_back(connection, run_id, ticket, await clock.now() + TRY_AGAIN)
            failed(run_id, error)
            return True

        await put_back(connection, run_id, ticket, await clock.now())
    except asyncio.CancelledError:  # somebody pressed Ctrl-C
        with suppress(OperationalError):  # if Postgres is gone, the lease has to run out
            if claimed := await claiming:  # even if that was in the middle of the claim
                run_id, _, ticket = claimed
                await put_back(connection, run_id, ticket, await clock.now())
        raise
    return True


async def keep_lease(
    connection: AsyncConnection, clock: Clock, lease: timedelta, run_id: UUID, ticket: int
) -> None:
    """The heartbeat. It renews the lease long before it ends, until somebody cancels it.

    Raises LostLease if another worker has the run. Then the TaskGroup stops the step too.
    """
    while True:
        await clock.sleep(lease.total_seconds() / 3)
        await renew(connection, run_id, ticket, await clock.now(), lease)


async def step(
    connection: AsyncConnection,
    agent: Agent,
    run_id: UUID,
    ticket: int,
    saved: Callable[[UUID, int, Event], None],
) -> None:
    """Does the next step and saves it. Does nothing if the run is over."""
    events = await history(connection, run_id)
    state = fold(events)

    match next_step(state):
        case Plan(tool, arguments):
            event = ActionPlanned(action_id=f"a{state.steps + 1}", tool=tool, arguments=arguments)
        case Doubt(action_id):
            reason = "It was sent, but no result was saved"
            event = ActionUnsure(action_id=action_id, reason=reason)
        case Do(ActionPlanned(action_id=action_id, tool=name) as action, unsure):
            try:
                kind, send = prepare(agent, action, events)
            except WrongRequest as problem:
                if unsure:  # somebody changed the tool after it was sent
                    raise
                outcome, result = "refused", str(problem)
            else:
                if unsure and kind != "read":
                    raise StillUnsure(f"Nobody knows if {name} happened, so it isn't sent again")
                # Write it down first, so that a crash leaves a trace.
                sending = ActionSent(action_id=action_id)
                await save(connection, run_id, ticket, sending, state.status, saved)
                try:
                    outcome, result = "happened", str(await send())
                except DidNotHappen as no:
                    outcome, result = "did_not_happen", str(no)
                except Refused as no:
                    outcome, result = "refused", str(no)
                except Exception as error:  # a timeout, for example, so it may have happened
                    doubt = ActionUnsure(action_id=action_id, reason=repr(error))
                    await save(connection, run_id, ticket, doubt, state.status, saved)
                    raise
            # After a clear no, the model decides what to do next.
            event = ActionSettled(action_id=action_id, outcome=outcome, result=result)
        case Finish(answer):
            event = RunFinished(answer=answer)
        case Stop(reason):
            event = RunStopped(reason=reason)
        case None:
            return

    await save(connection, run_id, ticket, event, apply(state, event).status, saved)


async def save(
    connection: AsyncConnection,
    run_id: UUID,
    ticket: int,
    event: Event,
    status: Status,
    saved: Callable[[UUID, int, Event], None],
) -> None:
    saving = asyncio.create_task(append(connection, run_id, ticket, event, status))
    try:
        number = await asyncio.shield(saving)
    except asyncio.CancelledError:
        await saving  # Ctrl-C has to wait until this is saved
        raise
    saved(run_id, number, event)


def prepare(
    agent: Agent, action: ActionPlanned, events: Sequence[Event]
) -> tuple[Kind, Callable[[], Awaitable[str]]]:
    """Checks the action. Returns its kind, and what has to be called to do it.

    Raises a WrongRequest if the agent has no such tool, or the arguments don't fit.
    """
    if action.tool == MODEL:  # asking it twice costs a bit, but does no harm
        return "read", partial(ask, agent.model, events)
    tool = find(agent.tools, action.tool)
    return tool.kind, partial(tool, **tool.check(action.arguments))


async def ask(model: ScriptedModel, events: Sequence[Event]) -> str:
    return (await model.ask(events)).model_dump_json()
