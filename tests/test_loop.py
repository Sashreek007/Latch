import pytest
from psycopg import AsyncConnection
from psycopg.pq import TransactionStatus

from examples.support.tools import look_up_order
from latch.core.events import ActionPlanned, ActionSettled, Event, RunFinished, RunStarted
from latch.core.steps import MODEL, Answer, UseTool
from latch.models.scripted import ScriptedModel
from latch.store.runs import history, start
from latch.worker.loop import Agent, step, work

LOOK_UP = UseTool(tool="look_up_order", arguments={"order": 1042})
ANSWER = Answer(text="It was delivered.")

STARTED = RunStarted(agent="support", task="Where is order 1042?")
WHOLE_RUN: list[Event] = [
    STARTED,
    ActionPlanned(action_id="a1", tool=MODEL, arguments={}),
    ActionSettled(action_id="a1", outcome="happened", result=LOOK_UP.model_dump_json()),
    ActionPlanned(action_id="a2", tool="look_up_order", arguments={"order": 1042}),
    ActionSettled(action_id="a2", outcome="happened", result="One blue mug, delivered"),
    ActionPlanned(action_id="a3", tool=MODEL, arguments={}),
    ActionSettled(action_id="a3", outcome="happened", result=ANSWER.model_dump_json()),
    RunFinished(answer="It was delivered."),
]


def new_agent() -> Agent:
    """After a crash everything is new, so the tests never use an agent twice."""
    model = ScriptedModel([LOOK_UP, ANSWER])
    return Agent(name="support", model=model, tools={"look_up_order": look_up_order})


def ignore(number: int, event: Event) -> None:
    pass


async def test_works_until_the_run_is_done(database: AsyncConnection) -> None:
    run_id = await start(database, STARTED)
    told: list[tuple[int, Event]] = [(1, STARTED)]

    await work(database, new_agent(), run_id, lambda number, event: told.append((number, event)))

    assert told == list(enumerate(WHOLE_RUN, 1))

    assert await history(database, run_id) == WHOLE_RUN
    cursor = await database.execute("SELECT status FROM runs")
    assert await cursor.fetchall() == [("done",)]


@pytest.mark.parametrize("saved", range(1, 9))
async def test_a_new_worker_carries_on_after_any_event(
    database: AsyncConnection, saved: int
) -> None:
    run_id = await start(database, STARTED)
    for _ in range(saved - 1):
        await step(database, new_agent(), run_id)
    assert await history(database, run_id) == WHOLE_RUN[:saved]

    await work(database, new_agent(), run_id, ignore)

    assert await history(database, run_id) == WHOLE_RUN


async def test_a_lost_result_is_looked_up_again(database: AsyncConnection) -> None:
    run_id = await start(database, STARTED)
    asked: list[int] = []

    async def crashes_once(order: int) -> str:
        asked.append(order)
        if len(asked) == 1:
            raise RuntimeError("Crashed before the result was saved")
        return await look_up_order(order)

    agent = Agent("support", new_agent().model, {"look_up_order": crashes_once})
    with pytest.raises(RuntimeError):
        await work(database, agent, run_id, ignore)
    await work(database, agent, run_id, ignore)

    assert asked == [1042, 1042]
    assert await history(database, run_id) == WHOLE_RUN


async def test_the_plan_is_saved_before_the_tool_is_used(database: AsyncConnection) -> None:
    run_id = await start(database, STARTED)
    seen: list[Event] = []

    async def looks_around(order: int) -> str:
        assert database.info.transaction_status == TransactionStatus.IDLE
        seen.extend(await history(database, run_id))
        return await look_up_order(order)

    agent = Agent("support", new_agent().model, {"look_up_order": looks_around})
    await work(database, agent, run_id, ignore)

    assert seen == WHOLE_RUN[:4]
