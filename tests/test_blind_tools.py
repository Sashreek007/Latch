"""Tools that nobody can ask. Latch never uses them twice by itself."""

from collections.abc import Iterator, Sequence
from dataclasses import replace

import httpx
import pytest
from psycopg import AsyncConnection

from examples.services.emails import Emails
from examples.support import tools
from examples.support.agent import emails
from examples.support.tools import send_email
from latch.core.events import (
    MODEL,
    ActionPlanned,
    ActionSent,
    ActionSettled,
    ActionUnsure,
    Event,
    RunFinished,
    RunStarted,
    RunWaiting,
)
from latch.core.person import answer
from latch.core.state import fold
from latch.core.steps import Answer, UseTool
from latch.models.model import Reply
from latch.models.scripted import ScriptedModel
from latch.store.runs import decide, history, start
from latch.worker.loop import Agent
from tests.helpers import NOON, PretendClock, running, work_for

STARTED = RunStarted(agent="emails", task="My mug arrived broken")
EMAIL = UseTool(tool="send_email", arguments={"order": 1042, "text": "Sorry for the mug!"})
ANSWER = Answer(text="I wrote to the customer.")
AGENT = replace(emails, model=ScriptedModel([EMAIL, ANSWER]))
SENT = ActionSent(action_id="a2")
BEFORE: list[Event] = [
    STARTED,
    ActionPlanned(action_id="a1", tool=MODEL, arguments={}),
    ActionSent(action_id="a1"),
    ActionSettled(action_id="a1", outcome="happened", result=EMAIL.model_dump_json()),
    ActionPlanned(action_id="a2", tool="send_email", arguments=EMAIL.arguments),
    SENT,
]
WAITING = RunWaiting(reason="Nobody knows if send_email happened")


@pytest.fixture
def service(monkeypatch: pytest.MonkeyPatch) -> Iterator[httpx.Client]:
    """A real email service for the real tool, but it isn't patient."""
    with running(Emails(port=0)) as client:
        monkeypatch.setattr(tools, "EMAILS", str(client.base_url).rstrip("/"))
        monkeypatch.setattr(tools, "TIMEOUT", 0.3)
        yield client


async def test_after_a_lost_reply_a_person_has_to_look(
    database: AsyncConnection, service: httpx.Client
) -> None:
    service.post("/lose-next-reply")
    run_ids = [await start(database, STARTED, NOON) for _ in range(2)]
    await work_for(300, database, PretendClock(), AGENT)

    runs = [await history(database, run_id) for run_id in run_ids]
    lost, fine = sorted(runs, key=len)
    unsure = ActionUnsure(action_id="a2", reason="ReadTimeout('')")
    assert lost == [*BEFORE, unsure, WAITING]
    assert fine[6].model_dump()["result"] == "Email e2 to the customer of order 1042"
    assert fine[-1] == RunFinished(answer="I wrote to the customer.")
    assert service.get("/").json() == [  # one for each run
        {"id": "e1", **EMAIL.arguments},
        {"id": "e2", **EMAIL.arguments},
    ]


async def test_without_a_line_nobody_has_to_look(
    database: AsyncConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(tools, "EMAILS", "http://127.0.0.1:9")
    run_id = await start(database, STARTED, NOON)
    await work_for(1, database, PretendClock(), AGENT)

    events = await history(database, run_id)
    reason = "The email service can't be reached at the moment"
    no = ActionSettled(action_id="a2", outcome="did_not_happen", result=reason)
    assert events[:7] == [*BEFORE, no]
    assert events[-1] == RunFinished(answer="I wrote to the customer.")


async def test_the_service_may_refuse(database: AsyncConnection, service: httpx.Client) -> None:
    no_address = UseTool(tool="send_email", arguments={"order": 1044, "text": "Sorry!"})
    agent = replace(AGENT, model=ScriptedModel([no_address, ANSWER]))
    run_id = await start(database, STARTED, NOON)
    await work_for(1, database, PretendClock(), agent)

    reason = "Nobody knows the customer's address for order 1044"
    no = ActionSettled(action_id="a2", outcome="refused", result=reason)
    assert (await history(database, run_id))[6] == no
    assert service.get("/").json() == []


class AsksAgain(ScriptedModel):
    """A model that reads the results. If the email wasn't sent, it wants to send it again."""

    async def ask(self, events: Sequence[Event]) -> Reply:
        last = fold(events)
        done = (last.last_tool, last.last_outcome) == ("send_email", "happened")
        return Reply(ANSWER if done else EMAIL)


@pytest.mark.parametrize("arrived", [True, False])
async def test_the_model_hears_what_the_person_found_out(
    database: AsyncConnection, service: httpx.Client, arrived: bool
) -> None:
    tries: list[int] = []

    async def no_reply_at_first(order: int, text: str) -> str:
        tries.append(order)
        if len(tries) > 1 or arrived:
            await send_email(order, text)
        if len(tries) == 1:
            raise TimeoutError
        return "Sent"

    tool = replace(send_email, function=no_reply_at_first)
    agent = Agent("emails", AsksAgain([]), [tool])
    clock = PretendClock()
    run_id = await start(database, STARTED, NOON)
    await work_for(300, database, clock, agent)
    assert (await history(database, run_id))[-1] == WAITING

    await decide(database, run_id, clock.time, lambda state: answer(state, "a2", arrived))
    await work_for(1, database, clock, agent)
    assert (await history(database, run_id))[-1] == RunFinished(answer=ANSWER.text)
    assert tries == ([1042] if arrived else [1042, 1042])
    assert service.get("/").json() == [{"id": "e1", **EMAIL.arguments}]  # one, either way
