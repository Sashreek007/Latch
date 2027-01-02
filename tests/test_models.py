import asyncio
from collections.abc import Sequence

import pytest
from psycopg import AsyncConnection

from latch.core.events import MODEL, ActionPlanned, ActionSettled, Event, RunFinished, RunStarted
from latch.core.money import NOTHING, Money
from latch.core.steps import Answer, UseTool
from latch.models.model import NoAnswer, Reply
from latch.models.scripted import ScriptedModel
from latch.store.runs import history, start
from latch.worker.loop import Agent
from tests.helpers import NOON, PretendClock, finish

LOOK_UP = UseTool(tool="look_up_order", arguments={"order": 1042})
ANSWER = Answer(text="A new mug is on its way.")

# A run in which the model has given its first answer, and the tool has been used.
STARTED = RunStarted(agent="support", task="My mug arrived broken")
ASK = ActionPlanned(action_id="a1", tool=MODEL, arguments={})
EVENTS: list[Event] = [
    STARTED,
    ASK,
    ActionSettled(action_id="a1", outcome="happened", result=LOOK_UP.model_dump_json()),
    ActionPlanned(action_id="a2", tool="look_up_order", arguments={"order": 1042}),
    ActionSettled(action_id="a2", outcome="happened", result="One blue mug for $8.00, delivered"),
    ActionPlanned(action_id="a3", tool=MODEL, arguments={}),
]


async def test_any_class_with_the_two_methods_is_a_model(database: AsyncConnection) -> None:
    class Parrot:
        async def most_it_can_cost(self, events: Sequence[Event]) -> Money:
            return NOTHING

        async def ask(self, events: Sequence[Event]) -> Reply:
            assert isinstance(events[0], RunStarted)
            return Reply(Answer(text=events[0].task))

    run_ids = [await start(database, STARTED, NOON) for _ in range(2)]
    await finish(database, PretendClock(), Agent("support", Parrot(), []))
    for run_id in run_ids:
        assert (await history(database, run_id))[-1] == RunFinished(answer=STARTED.task)


async def test_follows_the_script() -> None:
    model = ScriptedModel([LOOK_UP, ANSWER])

    assert await model.ask([STARTED, ASK]) == Reply(LOOK_UP)
    assert await model.ask(EVENTS) == Reply(ANSWER)


async def test_a_new_one_carries_on_after_a_crash() -> None:
    assert await ScriptedModel([LOOK_UP, ANSWER]).ask(EVENTS) == Reply(ANSWER)


async def test_a_no_is_in_the_script_too() -> None:
    no = NoAnswer("I can't help with that")
    refused = ActionSettled(action_id="a1", outcome="refused", result=no.reason)
    asked_again = ActionPlanned(action_id="a2", tool=MODEL, arguments={})

    model = ScriptedModel([no, ANSWER])
    assert await model.ask([STARTED, ASK]) == Reply(no)
    assert await model.ask([STARTED, ASK, refused, asked_again]) == Reply(ANSWER)


async def test_the_same_question_gets_the_same_answer() -> None:
    model = ScriptedModel([LOOK_UP, ANSWER])

    assert await model.ask(EVENTS) == await model.ask(EVENTS)


async def test_can_be_stopped_while_it_waits() -> None:
    with pytest.raises(TimeoutError):
        async with asyncio.timeout(0.01):
            await ScriptedModel([ANSWER], wait=60).ask([STARTED, ASK])
