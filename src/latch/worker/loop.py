"""Works on runs, one step at a time. Everything it needs to know is in the run's events."""

import asyncio
from collections.abc import Callable, Sequence
from contextlib import suppress
from dataclasses import dataclass
from datetime import timedelta
from uuid import UUID

from psycopg import AsyncConnection, OperationalError

from latch.core.events import ActionPlanned, ActionSettled, Event, RunFinished, RunStopped
from latch.core.state import apply, fold
from latch.core.steps import MODEL, Do, Finish, Plan, Stop, next_step
from latch.models.scripted import ScriptedModel
from latch.store.clock import Clock
from latch.store.runs import LostLease, append, claim, history, put_back, renew
from latch.tools.tool import Tool, WrongRequest, find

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
                done = await step(connection, find_agent(agent_name), run_id, ticket)
                heartbeat.cancel()
        except ExceptionGroup as group:
            error = group.exceptions[0]  # a TaskGroup wraps every error, so take it out again
            if isinstance(error, LostLease):
                return True  # the step was stopped, and the run is somebody else's problem now
            # If Postgres is gone, this fails too, and the worker has to connect again.
            await put_back(connection, run_id, ticket, await clock.now() + TRY_AGAIN)
            failed(run_id, error)
            return True

        if done:
            saved(run_id, *done)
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
    connection: AsyncConnection, agent: Agent, run_id: UUID, ticket: int
) -> tuple[int, Event] | None:
    """Does the next step, saves it and gives it back. None means there was nothing to do."""
    events = await history(connection, run_id)
    state = fold(events)

    match next_step(state):
        case Plan(tool, arguments):
            event = ActionPlanned(action_id=f"a{state.steps + 1}", tool=tool, arguments=arguments)
        case Do(action):
            event = await do(agent, action, events)
        case Finish(answer):
            event = RunFinished(answer=answer)
        case Stop(reason):
            event = RunStopped(reason=reason)
        case None:
            return None

    status = apply(state, event).status
    saving = asyncio.create_task(append(connection, run_id, ticket, event, status))
    try:
        number = await asyncio.shield(saving)
    except asyncio.CancelledError:
        await saving  # Ctrl-C has to wait until this is saved
        raise
    return number, event


async def do(agent: Agent, action: ActionPlanned, events: Sequence[Event]) -> ActionSettled:
    """Asks the model or uses the tool, and says how that ended."""
    if action.tool == MODEL:
        reply = await agent.model.ask(events)
        return ActionSettled(
            action_id=action.action_id, outcome="happened", result=reply.model_dump_json()
        )
    try:
        tool = find(agent.tools, action.tool)
        arguments = tool.check(action.arguments)
    except WrongRequest as problem:  # nothing was sent, and the model can try something else
        return ActionSettled(action_id=action.action_id, outcome="refused", result=str(problem))
    result = await tool(**arguments)
    return ActionSettled(action_id=action.action_id, outcome="happened", result=result)
