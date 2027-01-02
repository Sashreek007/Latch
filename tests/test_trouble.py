"""The lab can make a worker die at any place where it saves something."""

import pytest
from psycopg import AsyncConnection

from crashlab.clock import NOON, PretendClock, Time
from crashlab.trouble import Trouble, WorkerDied, around_the_worker
from latch.core.events import ActionUnsure, RunFinished, RunStarted
from latch.core.steps import Answer, UseTool
from latch.models.scripted import ScriptedModel
from latch.store.runs import LEASE, history, start
from latch.tools.tool import tool
from latch.worker import loop
from latch.worker.loop import Agent, take_a_turn
from tests.helpers import ignore, stop


@tool(kind="read")
async def look(order: int) -> str:
    """Look up an order."""
    return f"Order {order} is one blue mug"


AGENT = Agent(
    name="lab",
    model=ScriptedModel([UseTool(tool="look", arguments={"order": 7}), Answer(text="One mug")]),
    tools=[look],
)
PLAN = ["before saving action_planned", "after saving action_planned", "before giving the run back"]
DO = [
    "before saving action_sent",
    "after saving action_sent",
    "before saving action_settled",
    "after saving action_settled",
    "before giving the run back",
]
FINISH = ["before saving run_finished", "after saving run_finished", "before giving the run back"]
PLACES = [*PLAN, *DO] * 3 + FINISH  # ask the model, look, ask the model

STARTED = RunStarted(agent="lab", task="What is order 7?")


async def work(database: AsyncConnection, trouble: Trouble) -> int:
    """Works until nothing is left. After a crash, somebody else takes over. Counts the crashes."""
    clock = PretendClock(Time())
    crashes, busy = 0, True
    while busy:
        try:
            with around_the_worker(trouble):
                busy = await take_a_turn(database, clock, LEASE, {"lab": AGENT}, ignore, stop)
        except* WorkerDied:
            crashes += 1
            clock.time.pass_by(LEASE.total_seconds())  # until then, the dead one has the run
    return crashes


async def test_knows_every_place(database: AsyncConnection) -> None:
    await start(database, STARTED, NOON)
    trouble = Trouble()
    assert await work(database, trouble) == 0
    assert trouble.places == PLACES


@pytest.mark.parametrize("place", range(1, len(PLACES) + 1))
async def test_dies_at_any_place(database: AsyncConnection, place: int) -> None:
    run_id = await start(database, STARTED, NOON)
    trouble = Trouble(crashes=[place])
    assert await work(database, trouble) == 1
    assert trouble.places[:place] == PLACES[:place]

    events = await history(database, run_id)
    assert events[-1] == RunFinished(answer="One mug")
    # Only between these two places, nobody knows if something has happened.
    died = trouble.places[place - 1]
    unsure = died in ("after saving action_sent", "before saving action_settled")
    assert sum(isinstance(event, ActionUnsure) for event in events) == unsure


async def test_nothing_in_latch_can_catch_it(database: AsyncConnection) -> None:
    await start(database, STARTED, NOON)
    errors: list[Exception] = []
    with pytest.raises(BaseExceptionGroup) as caught, around_the_worker(Trouble(crashes=[1])):
        await take_a_turn(
            database,
            PretendClock(Time()),
            LEASE,
            {"lab": AGENT},
            ignore,
            lambda run_id, error: errors.append(error),
        )
    assert caught.group_contains(WorkerDied, match="at place 1, before saving action_planned")
    assert not errors


async def test_leaves_latch_as_it_was() -> None:
    before = (loop.append, loop.put_back)
    with pytest.raises(WorkerDied), around_the_worker(Trouble()):
        assert (loop.append, loop.put_back) != before
        raise WorkerDied
    assert (loop.append, loop.put_back) == before
