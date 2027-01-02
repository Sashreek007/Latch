"""One run that uses all five tools, while everything goes wrong that can go wrong."""

from collections.abc import Callable, Iterator
from contextlib import ExitStack
from dataclasses import replace
from pathlib import Path
from typing import Any

import httpx
import pytest
from psycopg import AsyncConnection

from examples.services.emails import Emails
from examples.services.payments import Payments
from examples.services.warehouse import Warehouse
from examples.support import tools
from examples.support.agent import SORRY, big_refunds, everything
from latch.core.events import ActionSettled, PersonDecided, RunFinished, RunStarted, RunWaiting
from latch.core.person import answer, refuse
from latch.store.runs import decide, history, start
from latch.tools.tool import Tool
from tests.helpers import NOON, PretendClock, finish, running, with_wait, work_for


@pytest.fixture
def services(monkeypatch: pytest.MonkeyPatch) -> Iterator[dict[str, httpx.Client]]:
    """All three are real, and each one loses its first reply."""
    monkeypatch.setattr(tools, "TIMEOUT", 0.3)
    with ExitStack[bool | None]() as stack:
        clients: dict[str, httpx.Client] = {}
        for service in (Payments(port=0), Warehouse(port=0), Emails(port=0)):
            name = type(service).__name__.upper()
            clients[name] = client = stack.enter_context(running(service))
            monkeypatch.setattr(tools, name, str(client.base_url).rstrip("/"))
            client.post("/lose-next-reply")
        yield clients


def dies_once(tool: Tool) -> Tool:
    """The tool does its work, but the first time, its worker dies before it can save that."""
    used: list[int] = []
    function: Callable[..., Any] = tool.function

    async def dies(*first: Any, **arguments: Any) -> str:
        result: str = await function(*first, **arguments)
        used.append(1)
        if len(used) == 1:
            raise SystemExit
        return result

    return replace(tool, function=dies)


async def test_everything_happens_once(
    database: AsyncConnection, services: dict[str, httpx.Client]
) -> None:
    await database.execute((Path(tools.__file__).parent / "tables.sql").read_bytes())
    look_up_order, add_note, *others = everything.tools
    agent = replace(
        with_wait(everything, 0),
        tools=[dies_once(look_up_order), dies_once(add_note), *others],
    )
    clock = PretendClock()
    started = RunStarted(agent="everything", task="It's broken", budgets=dict(everything.budgets))
    run_id = await start(database, started, NOON)

    for _ in range(2):  # in the order lookup, and in the note
        with pytest.raises(SystemExit):
            await work_for(1, database, clock, agent)
        clock.advance(30)
    await work_for(200, database, clock, agent)
    reason = "Nobody knows if send_email happened"
    assert (await history(database, run_id))[-1] == RunWaiting(reason=reason)

    assert len(services["EMAILS"].get("/").json()) == 1  # so that's what the person sees
    await decide(database, run_id, clock.time, lambda state: answer(state, "a10", True))
    await work_for(1, database, clock, agent)

    events = await history(database, run_id)
    assert events[-1] == RunFinished(answer="You get your $8 back, and a new mug is on its way.")
    assert events.count(PersonDecided(decision="happened", action_id="a10")) == 1
    settled = [event for event in events if isinstance(event, ActionSettled)]
    assert [event.outcome for event in settled] == ["happened"] * 11
    assert [event.result for event in settled[1::2]] == [
        "One blue mug for $8.00, delivered",
        "Noted for order 1042",
        "Refund r1: $8.00 for order 1042",
        "Parcel p1: a new mug for order 1042",
        "A person looked, and it happened",
    ]

    for service in services.values():
        assert [done["order"] for done in service.get("/").json()] == [1042]
    cursor = await database.execute("SELECT order_number, text FROM notes")
    assert await cursor.fetchall() == [(1042, "The handle is broken")]


async def test_after_a_no_the_agent_doesnt_say_that_its_done(database: AsyncConnection) -> None:
    started = RunStarted(agent="big_refunds", task="All broken", budgets=dict(big_refunds.budgets))
    run_id = await start(database, started, NOON)
    agent, clock = with_wait(big_refunds, 0), PretendClock()
    await finish(database, clock, agent)
    await decide(database, run_id, NOON, lambda state: refuse(state, "a2"))
    await finish(database, clock, agent)
    assert (await history(database, run_id))[-1] == RunFinished(answer=SORRY.text)
