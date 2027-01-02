import asyncio

import pytest

from latch.core.events import ActionPlanned, ActionSettled, Event, RunStarted
from latch.core.steps import MODEL, Answer, UseTool
from latch.models.reply import Reply
from latch.models.scripted import ScriptedModel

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
    ActionSettled(action_id="a2", outcome="happened", result="One blue mug, delivered"),
    ActionPlanned(action_id="a3", tool=MODEL, arguments={}),
]


async def test_follows_the_script() -> None:
    model = ScriptedModel([LOOK_UP, ANSWER])

    assert await model.ask([STARTED, ASK]) == Reply(LOOK_UP)
    assert await model.ask(EVENTS) == Reply(ANSWER)


async def test_a_new_one_carries_on_after_a_crash() -> None:
    assert await ScriptedModel([LOOK_UP, ANSWER]).ask(EVENTS) == Reply(ANSWER)


async def test_a_call_that_failed_was_no_answer() -> None:
    refused = ActionSettled(action_id="a1", outcome="refused", result="Too many questions")
    asked_again = ActionPlanned(action_id="a2", tool=MODEL, arguments={})

    model = ScriptedModel([LOOK_UP, ANSWER])
    assert await model.ask([STARTED, ASK, refused, asked_again]) == Reply(LOOK_UP)


async def test_the_same_question_gets_the_same_answer() -> None:
    model = ScriptedModel([LOOK_UP, ANSWER])

    assert await model.ask(EVENTS) == await model.ask(EVENTS)


async def test_can_be_stopped_while_it_waits() -> None:
    with pytest.raises(TimeoutError):
        async with asyncio.timeout(0.01):
            await ScriptedModel([ANSWER], wait=60).ask([STARTED, ASK])
