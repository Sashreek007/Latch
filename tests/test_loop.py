import asyncio
import time
from uuid import UUID

import pytest
from psycopg import AsyncConnection
from psycopg.pq import TransactionStatus

from examples.support.tools import look_up_order
from latch.core.events import ActionPlanned, ActionSettled, Event, RunFinished, RunStarted
from latch.core.steps import MODEL, Answer, UseTool
from latch.models.scripted import ScriptedModel
from latch.store.runs import claim, history, start
from latch.worker.loop import Agent, step, take_a_turn, work
from tests.helpers import NOON, PretendClock, after, another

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


def new_agent(name: str = "support") -> Agent:
    """After a crash everything is new, so the tests never use an agent twice."""
    model = ScriptedModel([LOOK_UP, ANSWER])
    return Agent(name=name, model=model, tools={"look_up_order": look_up_order})


def ignore(run_id: UUID, number: int, event: Event) -> None:
    pass


async def finish(database: AsyncConnection, clock: PretendClock, agent: Agent) -> None:
    """Works until there's nothing left to claim."""
    while await take_a_turn(database, clock, lambda name: agent, ignore):
        pass


async def test_two_runs_take_turns_until_both_are_done(database: AsyncConnection) -> None:
    first = await start(database, STARTED, after(0))
    second = await start(database, STARTED, after(1))
    clock = PretendClock(after(2))
    told: list[tuple[UUID, int, Event]] = []

    def saved(run_id: UUID, number: int, event: Event) -> None:
        told.append((run_id, number, event))

    while await take_a_turn(database, clock, new_agent, saved):
        clock.advance(1)

    assert told == [
        (run_id, number, event)
        for number, event in enumerate(WHOLE_RUN[1:], 2)
        for run_id in (first, second)
    ]
    assert await history(database, first) == await history(database, second) == WHOLE_RUN
    cursor = await database.execute("SELECT status FROM runs")
    assert await cursor.fetchall() == [("done",), ("done",)]


async def test_every_run_gets_its_own_agent(database: AsyncConnection) -> None:
    await start(database, STARTED, after(0))
    await start(database, RunStarted(agent="refunds", task="I paid twice"), after(1))
    clock = PretendClock(after(2))
    asked: list[str] = []

    def find_agent(name: str) -> Agent:
        asked.append(name)
        return new_agent(name)

    await take_a_turn(database, clock, find_agent, ignore)
    await take_a_turn(database, clock, find_agent, ignore)

    assert asked == ["support", "refunds"]


async def test_many_workers_share_the_runs(database: AsyncConnection) -> None:
    runs = [await start(database, STARTED, NOON) for _ in range(5)]
    steps = [0, 0, 0]
    everyone = asyncio.Barrier(3)

    async def worker(number: int) -> None:
        async with await another(database) as mine:
            await everyone.wait()  # so that they all begin at the same moment
            while await take_a_turn(mine, PretendClock(), new_agent, ignore):
                steps[number] += 1

    await asyncio.gather(*(worker(number) for number in range(3)))

    assert [await history(database, run_id) for run_id in runs] == [WHOLE_RUN] * 5
    assert all(steps)


async def test_finds_a_run_that_comes_later(database: AsyncConnection) -> None:
    done = asyncio.Event()

    def saved(run_id: UUID, number: int, event: Event) -> None:
        if isinstance(event, RunFinished):
            done.set()

    began = time.monotonic()
    worker = asyncio.create_task(work(database, PretendClock(), new_agent, saved))
    await asyncio.sleep(0.2)  # it has looked by now, and found nothing

    async with await another(database) as mine:
        run_id = await start(mine, STARTED, NOON)
        async with asyncio.timeout(5):
            await done.wait()
        assert time.monotonic() - began > 0.9  # it looks once a second, not all the time
        assert await history(mine, run_id) == WHOLE_RUN

    worker.cancel()


@pytest.mark.parametrize("saved", range(1, 9))
async def test_a_new_worker_carries_on_after_any_event(
    database: AsyncConnection, saved: int
) -> None:
    run_id = await start(database, STARTED, NOON)
    for _ in range(saved - 1):
        await step(database, new_agent(), run_id)
    assert await history(database, run_id) == WHOLE_RUN[:saved]

    await finish(database, PretendClock(), new_agent())

    assert await history(database, run_id) == WHOLE_RUN


async def test_a_lost_result_is_looked_up_again(database: AsyncConnection) -> None:
    clock = PretendClock()
    run_id = await start(database, STARTED, NOON)
    asked: list[int] = []

    async def crashes_once(order: int) -> str:
        asked.append(order)
        if len(asked) == 1:
            raise RuntimeError("Crashed before the result was saved")
        return await look_up_order(order)

    agent = Agent("support", new_agent().model, {"look_up_order": crashes_once})
    with pytest.raises(RuntimeError):
        await finish(database, clock, agent)
    await finish(database, clock, agent)
    assert asked == [1042]  # the run is still borrowed

    clock.advance(30)
    await finish(database, clock, agent)

    assert asked == [1042, 1042]
    assert await history(database, run_id) == WHOLE_RUN


async def test_the_plan_is_saved_before_the_tool_is_used(database: AsyncConnection) -> None:
    run_id = await start(database, STARTED, NOON)
    seen: list[Event] = []

    async def looks_around(order: int) -> str:
        assert database.info.transaction_status == TransactionStatus.IDLE
        assert await claim(database, NOON) is None  # nobody else can take it
        seen.extend(await history(database, run_id))
        return await look_up_order(order)

    agent = Agent("support", new_agent().model, {"look_up_order": looks_around})
    await finish(database, PretendClock(), agent)

    assert seen == WHOLE_RUN[:4]
