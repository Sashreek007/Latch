"""Works on a run, one step at a time. Everything it needs to know is in the run's events."""

from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from uuid import UUID

from psycopg import AsyncConnection

from latch.core.events import ActionPlanned, ActionSettled, Event, RunFinished
from latch.core.state import apply, fold
from latch.core.steps import MODEL, Do, Finish, Plan, next_step
from latch.models.scripted import ScriptedModel
from latch.store.runs import append, history


@dataclass(frozen=True)
class Agent:
    name: str
    model: ScriptedModel
    tools: Mapping[str, Callable[..., Awaitable[str]]]


async def work(
    connection: AsyncConnection,
    agent: Agent,
    run_id: UUID,
    saved: Callable[[int, Event], None],
) -> None:
    """Goes on until the run is done. Calls `saved` for each event, with its number."""
    while done := await step(connection, agent, run_id):
        saved(*done)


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
