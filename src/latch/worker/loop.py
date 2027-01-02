"""Works on runs, one step at a time. Everything it needs to know is in the run's events."""

import asyncio
import random
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from functools import partial
from uuid import UUID

from psycopg import AsyncConnection, OperationalError

from latch.core.actions import DidNotHappen, Found, Refused, StillUnsure, TryLater
from latch.core.events import (
    MODEL,
    ActionPlanned,
    ActionSent,
    ActionSettled,
    ActionUnsure,
    Event,
    Hold,
    RunFinished,
    RunStarted,
    RunStopped,
    RunWaiting,
    TryFailed,
)
from latch.core.fingerprint import fingerprint
from latch.core.money import NOTHING, Money
from latch.core.retry import pause
from latch.core.settle import AskPerson, LookUp, SendAgain, WaitUntil, settle
from latch.core.state import RunState, apply, fold
from latch.core.steps import Cancel, Do, Doubt, Finish, Plan, Stop, Wait, next_step
from latch.models.model import Model, NoAnswer, NotBilled
from latch.store.budgets import NotEnough
from latch.store.clock import Clock
from latch.store.runs import LostLease, append, claim, history, lock, put_back, renew
from latch.tools.tool import Tool, WrongRequest, find

LOOK_AGAIN = 1  # seconds, when there was nothing to claim
LOOK_LATER = timedelta(minutes=1)  # when a run has an error that can't even be saved
ASK_WITHIN = timedelta(minutes=2)  # the model. Each tool has its own limit.
SEND_WITHIN = timedelta(seconds=5)  # after it was saved as sent. Later could be too late.


@dataclass(frozen=True)
class Agent:
    name: str
    model: Model
    tools: Sequence[Tool]
    budgets: Mapping[str, Money] = field(default_factory=dict[str, Money])  # for each run
    instructions: str = ""  # who the model is, and how it should behave

    def __post_init__(self) -> None:
        names = [tool.name for tool in self.tools]
        for name in names:
            if names.count(name) > 1:
                raise ValueError(f"The agent {self.name!r} has two tools called {name!r}")

    def new_run(self, task: str) -> RunStarted:
        """The first event of a run."""
        return RunStarted(
            agent=self.name,
            task=task,
            budgets=dict(self.budgets),
            instructions=self.instructions,
            tools=[tool.describe() for tool in self.tools],
        )


@dataclass(frozen=True)
class Turn:
    """One worker's turn with one run. Without the right ticket it can't save anything."""

    connection: AsyncConnection
    clock: Clock
    run_id: UUID
    ticket: int
    saved: Callable[[UUID, int, Event], None]

    async def save(self, state: RunState, event: Event) -> None:
        """Saves what happened next in a run that was in this state."""
        self.saved(self.run_id, await self.append(state, event), event)

    async def append(self, state: RunState, event: Event) -> int:
        """The same, but in a transaction, where it isn't certain yet. So it tells nobody."""
        status = apply(state, event).status
        return await append(self.connection, self.run_id, self.ticket, event, status)


async def work(
    connection: AsyncConnection,
    clock: Clock,
    lease: timedelta,
    agents: Mapping[str, Agent],
    saved: Callable[[UUID, int, Event], None],
    failed: Callable[[UUID, Exception], None],
    stopping: Callable[[], None],
    worker: str | None = None,
) -> None:
    """Only takes runs of these agents. Others may have a worker of their own.

    Calls `saved` for each event, and `failed` if a run has an error that can't be saved. What it
    does is saved under the name `worker`.

    Only ends with an OperationalError, when Postgres is gone, or after Ctrl-C. If it has to finish
    a turn before that, it calls `stopping`.
    """
    while True:
        turn = asyncio.create_task(
            take_a_turn(connection, clock, lease, agents, saved, failed, worker)
        )
        try:
            found_a_run = await asyncio.shield(turn)
        except asyncio.CancelledError:  # somebody pressed Ctrl-C
            if not turn.done():
                stopping()
                with suppress(OperationalError):
                    await turn  # maybe it's in the middle of a refund. A second Ctrl-C ends it too.
            raise
        if not found_a_run:
            await clock.sleep(LOOK_AGAIN)


async def take_a_turn(
    connection: AsyncConnection,
    clock: Clock,
    lease: timedelta,
    agents: Mapping[str, Agent],
    saved: Callable[[UUID, int, Event], None],
    failed: Callable[[UUID, Exception], None],
    worker: str | None = None,
) -> bool:
    """Claims a run, does one step and puts it back. False means there was nothing to claim."""
    claimed = await claim(connection, await clock.now(), lease, agents.keys(), worker)
    if claimed is None:
        return False

    run_id, agent_name, ticket = claimed
    turn = Turn(connection, clock, run_id, ticket, saved)
    try:
        async with asyncio.TaskGroup() as tasks:
            heartbeat = tasks.create_task(keep_lease(connection, clock, lease, run_id, ticket))
            wake_at = await step(turn, agents[agent_name])
            heartbeat.cancel()
    except ExceptionGroup as group:
        # Something may have been stopped in the middle of a save. Without this, the connection
        # stays in that broken transaction, and can't do anything else.
        await connection.rollback()
        # A TaskGroup wraps every error, so take it out again.
        await try_later(turn, group.exceptions[0], failed)
        return True
    except asyncio.CancelledError:  # somebody pressed Ctrl-C twice
        await connection.rollback()
        await put_back(connection, run_id, ticket, await clock.now())
        raise

    await put_back(connection, run_id, ticket, wake_at or await clock.now())
    return True


async def try_later(
    turn: Turn, error: Exception, failed: Callable[[UUID, Exception], None]
) -> None:
    """Saves what went wrong, and puts the run to sleep for a while."""
    try:
        state = fold(await history(turn.connection, turn.run_id))
        if state.open_action is not None and state.action_status == "sent":
            # A timeout, for example. So it may have happened.
            action_id = state.open_action.action_id
            cost = NOTHING if isinstance(error, NotBilled) else None
            problem = ActionUnsure(action_id=action_id, reason=repr(error), cost=cost)
        else:
            problem = TryFailed(reason=repr(error))
        await turn.save(state, problem)
        state = apply(state, problem)
        todo = next_step(state)
        if isinstance(todo, Wait):  # this was the last try, so don't let the person wait too
            await turn.save(state, RunWaiting(reason=todo.reason))
        sleep = pause(state.failed_tries, random.random())
        if isinstance(error, TryLater):
            sleep += error.wait
    except OperationalError:  # Postgres is gone, so the worker has to connect again
        raise
    except LostLease:  # the run is somebody else's problem now
        return
    except Exception:  # for example if this version of Latch can't read the run's events
        failed(turn.run_id, error)
        sleep = LOOK_LATER
    await put_back(turn.connection, turn.run_id, turn.ticket, await turn.clock.now() + sleep)


async def keep_lease(
    connection: AsyncConnection, clock: Clock, lease: timedelta, run_id: UUID, ticket: int
) -> None:
    """The heartbeat. It renews the lease long before it ends, until somebody cancels it.

    Raises LostLease if another worker has the run. Then the TaskGroup stops the step too.
    """
    while True:
        await clock.sleep(lease.total_seconds() / 3)
        await renew(connection, run_id, ticket, await clock.now(), lease)


async def step(turn: Turn, agent: Agent) -> datetime | None:
    """Does the next step and saves it. Does nothing if the run is over.

    If it's too early for the next step, this returns when it isn't any more.
    """
    events = await history(turn.connection, turn.run_id)
    state = fold(events)

    match next_step(state):
        case Plan(tool, arguments):
            action_id = f"a{state.steps + 1}"
            plan = ActionPlanned(action_id=action_id, tool=tool, arguments=arguments)
            await turn.save(state, plan)
            # Then do it right away. We still have the run, so nobody can have changed anything.
            return await do(turn, agent, [*events, plan], apply(state, plan), plan, unsure=False)
        case Doubt(action_id):
            reason = "It was sent, but no result was saved"
            await turn.save(state, ActionUnsure(action_id=action_id, reason=reason))
        case Do(action, unsure):
            return await do(turn, agent, events, state, action, unsure)
        case Wait(reason):
            await turn.save(state, RunWaiting(reason=reason))
        case Finish(answer):
            await turn.save(state, RunFinished(answer=answer))
        case Stop(reason):
            await turn.save(state, RunStopped(reason=reason))
        case Cancel(event):
            await turn.save(state, event)
        case None:
            pass
    return None


async def do(
    turn: Turn,
    agent: Agent,
    events: Sequence[Event],
    state: RunState,
    action: ActionPlanned,
    unsure: bool,
) -> datetime | None:
    """Checks the action, does it in the way that fits its kind, and saves how it ended.

    If an earlier try may still arrive, this does nothing and returns when that's over.
    """
    action_id = action.action_id
    if action.tool == MODEL:
        return await ask(turn, agent.model, events, state, action_id)
    try:
        tool = find(agent.tools, action.tool)
        arguments = tool.check(action.arguments)
    except WrongRequest as problem:
        if unsure:  # somebody changed the tool after it was sent
            raise
        refused = ActionSettled(action_id=action_id, outcome="refused", result=str(problem))
        return await turn.save(state, refused)

    # Never change how a key is made. Runs that are in the middle of a try would get a new one.
    key = f"{turn.run_id}-{action_id}"
    if unsure:
        match settle(tool.name, tool.kind, state, await turn.clock.now()):
            case SendAgain():
                pass
            case WaitUntil(time):
                return time
            case LookUp():
                assert tool.lookup is not None  # every tool of this kind has one
                answer = await within(tool.time_limit, tool.lookup(key, **arguments))
                if isinstance(answer, Found):
                    return await turn.save(state, happened(action_id, answer.result))
                # It wasn't found, and it can't arrive any more.
                if state.cancel_asked:
                    gone = DidNotHappen("It never arrived, and then the run was cancelled")
                    return await turn.save(state, said_no(action_id, gone))
                # So go on, and send it again.
            case AskPerson(reason):
                return await turn.save(state, RunWaiting(reason=reason))

    why = tool.needs_yes(arguments)
    exactly = fingerprint(tool.name, arguments)  # of what's really going to be sent
    if why is not None and state.approved != exactly:
        if unsure:  # an earlier try may have happened, so a no would come too late
            raise StillUnsure(f"It can't be sent again. {why}")
        if state.approved is not None:
            why = f"It's not what was approved any more. {why}"
        waiting = RunWaiting(reason=why, approve=exactly, spends=tool.cost(arguments))
        return await turn.save(state, waiting)

    # A later try doesn't need more money. The action happens once at most, so it costs that once.
    # Only a tool that reads may happen twice, so that one has to pay for each try.
    hold = tool.cost(arguments) if tool.kind == "read" or not unsure else None

    async def call(*first: object) -> str:
        return await within(tool.time_limit, tool(*first, **arguments))

    try:
        if tool.kind == "local":
            await do_here(turn, state, action_id, partial(call, turn.connection))
        elif tool.kind in ("keyed", "lookup"):
            await do_outside(turn, state, action_id, tool, hold, partial(call, key))
        else:
            await do_outside(turn, state, action_id, tool, hold, call)
    except (DidNotHappen, Refused) as no:  # the model decides what to do next
        await turn.save(state, said_no(action_id, no))
    except NotEnough as problem:
        if unsure:  # an earlier try may have happened, so this isn't a clear no
            raise
        reason = f"{problem}. Nothing was sent."
        await turn.save(state, ActionSettled(action_id=action_id, outcome="refused", result=reason))
    return None


async def ask(
    turn: Turn, model: Model, events: Sequence[Event], state: RunState, action_id: str
) -> None:
    """Asking twice does no harm, but each try can be billed. So each one holds its own money."""
    most = await within(ASK_WITHIN, model.most_it_can_cost(events))
    hold = Hold(budget=MODEL, amount=most) if most > NOTHING else None
    try:
        await turn.save(state, ActionSent(action_id=action_id, hold=hold))
    except NotEnough as problem:  # so the model can't be asked what to do about it
        return await turn.save(state, RunWaiting(reason=str(problem), empty=problem.empty))
    reply = await within(ASK_WITHIN, model.ask(events))
    if isinstance(reply.step, NoAnswer):
        outcome, result = "refused", reply.step.reason
    else:
        outcome, result = "happened", reply.step.model_dump_json()
    answered = ActionSettled(
        action_id=action_id, outcome=outcome, result=result, cost=reply.cost, reply=reply.whole
    )
    await turn.save(state, answered)


async def within[T](limit: timedelta, call: Awaitable[T]) -> T:
    """Stops waiting after this time. That doesn't mean that nothing happened."""
    timer = asyncio.timeout(limit.total_seconds())
    try:
        async with timer:
            return await call
    except TimeoutError:
        if timer.expired():
            raise TimeoutError(f"It took longer than {limit.total_seconds():g} seconds") from None
        raise  # the tool gave up by itself


def happened(action_id: str, result: object) -> ActionSettled:
    return ActionSettled(action_id=action_id, outcome="happened", result=str(result))


def said_no(action_id: str, no: DidNotHappen | Refused) -> ActionSettled:
    outcome = "refused" if isinstance(no, Refused) else "did_not_happen"
    return ActionSettled(action_id=action_id, outcome=outcome, result=str(no))


async def do_here(
    turn: Turn, state: RunState, action_id: str, call: Callable[[], Awaitable[str]]
) -> None:
    """What the tool writes is saved together with the event, or not at all. So it's never unsure.

    The run stays locked until then, because Postgres only shows a new lease after a transaction.
    """
    async with turn.connection.transaction():
        await lock(turn.connection, turn.run_id, turn.ticket)
        event = happened(action_id, await call())
        number = await turn.append(state, event)
    turn.saved(turn.run_id, number, event)


async def do_outside(
    turn: Turn,
    state: RunState,
    action_id: str,
    tool: Tool,
    hold: Hold | None,
    call: Callable[[], Awaitable[str]],
) -> None:
    """Writes it down first, so that a crash leaves a trace."""
    again = state.action_status == "unsure"
    now = await turn.clock.now()
    latest = now + SEND_WITHIN
    key_until, certain_at = None, None
    if tool.key_lifetime is not None:
        # The service has known the key since the first try, so that's when its time began.
        key_until = state.key_until if again else now + tool.key_lifetime
    if tool.late_window is not None:
        certain_at = latest + tool.late_window
    sent = ActionSent(action_id=action_id, key_until=key_until, certain_at=certain_at, hold=hold)
    await turn.save(state, sent)

    try:
        if await turn.clock.now() > latest:  # maybe the computer was asleep
            raise DidNotHappen("It wasn't sent, because the worker stood still for too long")
        result = await call()
    except DidNotHappen as no:
        if again and tool.kind == "keyed":  # this try can't speak for the ones before
            raise StillUnsure(f"Only this try is certain that it didn't happen: {no}") from no
        raise
    await turn.save(state, happened(action_id, result))
