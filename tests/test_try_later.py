"""Services that are too busy, and say when to come back."""

from collections.abc import Iterator, Sequence
from datetime import datetime, timedelta

import httpx
import pytest
from psycopg import AsyncConnection

from examples.services.payments import Payments
from examples.support import tools
from latch.core.actions import TryLater
from latch.core.events import (
    ActionUnsure,
    Event,
    RunFinished,
    RunStarted,
    RunWaiting,
)
from latch.core.money import NOTHING, Money, usd
from latch.core.steps import Answer, UseTool
from latch.models.model import NotBilled, Reply
from latch.models.scripted import ScriptedModel
from latch.store.runs import history, start
from latch.tools.tool import tool
from latch.worker.loop import Agent
from tests.helpers import NOON, PretendClock, running, work_for

DONE = RunFinished(answer="Done")


async def test_waits_as_long_as_the_service_says(database: AsyncConnection) -> None:
    clock = PretendClock()
    tries: list[datetime] = []

    @tool(kind="read")
    async def busy_for_a_minute() -> str:
        tries.append(clock.time)
        if len(tries) < 3:
            raise TryLater("Too busy", timedelta(minutes=1))
        return "Here"

    script = [UseTool(tool="busy_for_a_minute", arguments={}), Answer(text="Done")]
    run_id = await start(database, RunStarted(agent="support", task="Help"), NOON)
    agent = Agent("support", ScriptedModel(script), [busy_for_a_minute])
    await work_for(200, database, clock, agent)

    events = await history(database, run_id)
    assert events.count(ActionUnsure(action_id="a2", reason="TryLater('Too busy')")) == 2
    assert events[-1] == DONE
    first, second, third = [(time - NOON).total_seconds() for time in tries]
    assert first == 0
    assert 61 <= second - first <= 63  # a minute, and the usual pause
    assert 62 <= third - second <= 64


@pytest.mark.parametrize(
    ("error", "left"),
    [
        (NotBilled("Overloaded"), "0.20"),
        (TryLater("Overloaded", timedelta(0)), "0.10"),  # nobody said that it was free
        (TimeoutError(), "0.10"),
    ],
)
async def test_a_try_that_was_surely_free_costs_nothing(
    database: AsyncConnection, error: Exception, left: str
) -> None:
    asked: list[int] = []

    class Model:
        async def most_it_can_cost(self, events: Sequence[Event]) -> Money:
            return usd("0.10")

        async def ask(self, events: Sequence[Event]) -> Reply:
            asked.append(1)
            if len(asked) == 1:
                raise error
            return Reply(Answer(text="Done"), NOTHING)

    started = RunStarted(agent="support", task="Help", budgets={"model": usd("0.20")})
    run_id = await start(database, started, NOON)
    await work_for(10, database, PretendClock(), Agent("support", Model(), []))

    assert (await history(database, run_id))[-1] == DONE
    cursor = await database.execute("SELECT most - spent - held FROM budgets")
    assert await cursor.fetchall() == [(usd(left),)]


async def test_a_long_outage_doesnt_use_up_the_budget(database: AsyncConnection) -> None:
    class Down:
        async def most_it_can_cost(self, events: Sequence[Event]) -> Money:
            return usd("0.20")

        async def ask(self, events: Sequence[Event]) -> Reply:
            raise NotBilled("Overloaded", timedelta(seconds=10))

    started = RunStarted(agent="support", task="Help", budgets={"model": usd("0.20")})
    run_id = await start(database, started, NOON)
    await work_for(300, database, PretendClock(), Agent("support", Down(), []))

    reason = "It failed 8 times. The last time: NotBilled('Overloaded')"
    assert (await history(database, run_id))[-1] == RunWaiting(reason=reason)
    cursor = await database.execute("SELECT held, spent FROM budgets")
    assert await cursor.fetchall() == [(0, 0)]


@pytest.fixture
def payments(monkeypatch: pytest.MonkeyPatch) -> Iterator[httpx.Client]:
    service = Payments(port=0)
    service.break_time = 1.5
    with running(service) as client:
        monkeypatch.setattr(tools, "PAYMENTS", str(client.base_url).rstrip("/"))
        yield client


async def test_the_shops_service_can_take_a_break(payments: httpx.Client) -> None:
    assert payments.post("/take-a-break").json() == "No work for 1.5 seconds"
    with pytest.raises(TryLater, match="Too busy") as busy:
        await tools.refund("key", 1042, usd("8"))
    assert busy.value.wait == timedelta(seconds=2)  # only whole seconds, so it rounds up
    assert payments.get("/").json() == []


@pytest.mark.parametrize(("status", "headers"), [(429, {}), (503, {"Retry-After": "7"})])
async def test_busy_is_not_a_no(
    monkeypatch: pytest.MonkeyPatch, status: int, headers: dict[str, str]
) -> None:
    """429 begins with a 4 too, but the model shouldn't look for another way."""

    async def request(*_: object, **__: object) -> httpx.Response:
        return httpx.Response(status, json={"error": "Too busy"}, headers=headers)

    monkeypatch.setattr(httpx.AsyncClient, "request", request)
    with pytest.raises(TryLater) as busy:
        await tools.refund("key", 1042, usd("8"))
    assert busy.value.wait == timedelta(seconds=int(headers.get("Retry-After", 0)))
