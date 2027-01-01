"""Works on runs, one step at a time. Everything it needs to know is in the run's events."""

import asyncio
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from uuid import UUID

from psycopg import AsyncConnection

from latch.core.events import ActionPlanned, ActionSettled, Event, RunFinished
from latch.core.state import apply, fold
from latch.core.steps import MODEL, Do, Finish, Plan, next_step
from latch.models.scripted import ScriptedModel
from latch.store.clock import Clock
from latch.store.runs import append, claim, history, put_back

LOOK_AGAIN = 1  # seconds, when there was nothing to claim


@dataclass(frozen=True)
class Agent:
    name: str
    model: ScriptedModel
    tools: Mapping[str, Callable[..., Awaitable[str]]]


async def work(
    connection: AsyncConnection,
    clock: Clock,
    find_agent: Callable[[str], Agent],
    saved: Callable[[UUID, int, Event], None],
) -> None:
    """Never ends by itself. Calls `saved` for each event, with its run and its number."""
    while True:
        if not await take_a_turn(connection, clock, find_agent, saved):
            await asyncio.sleep(LOOK_AGAIN)


async def take_a_turn(
    connection: AsyncConnection,
    clock: Clock,
    find_agent: Callable[[str], Agent],
    saved: Callable[[UUID, int, Event], None],
) -> bool:
    """Claims a run, does one step and puts it back. False means there was nothing to claim."""
    claimed = await claim(connection, await clock.now())
    if claimed is None:
        return False

    run_id, agent = claimed
    if done := await step(connection, find_agent(agent), run_id):
        saved(run_id, *done)
    await put_back(connection, run_id, await clock.now())
    return True


async def step(connection: AsyncConnection, agent: Agent, run_id: UUID) -> tuple[int, Event] | None:
    """Does the next step, saves it and gives it back. None means that the run is done."""
    events = await history(connection, run_id)
    state = fold(events)

    match next_step(state):
        case Plan(tool, arguments):
            event = ActionPlanned(action_id=f"a{state.steps + 1}", tool=tool, arguments=arguments)
        case Do(action):
            result = await do(agent, action, events)
            event = ActionSettled(action_id=action.action_id, outcome="happened", result=result)
        case Finish(answer):
            event = RunFinished(answer=answer)
        case None:
            return None

    number = await append(connection, run_id, event, apply(state, event).status)
    return number, event


async def do(agent: Agent, action: ActionPlanned, events: Sequence[Event]) -> str:
    if action.tool == MODEL:
        reply = await agent.model.ask(events)
        return reply.model_dump_json()
    return await agent.tools[action.tool](**action.arguments)
