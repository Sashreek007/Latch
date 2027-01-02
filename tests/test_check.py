"""`latch check` works out from the events how the tables have to look."""

import asyncio
from uuid import UUID, uuid4

import pytest
from psycopg import AsyncConnection
from psycopg.conninfo import make_conninfo
from typer.testing import CliRunner

from latch.cli.app import app
from latch.core.events import RunFinished
from latch.core.money import Money, usd
from latch.core.steps import Answer, UseTool
from latch.models.scripted import ScriptedModel
from latch.store.check import check
from latch.store.database import LOCAL
from latch.store.runs import history, start
from latch.tools.tool import tool
from latch.worker.loop import Agent
from tests.helpers import NOON, PretendClock, another, finish

by_hand = pytest.mark.tables_by_hand


@tool(kind="blind", spends="refunds")
async def refund(amount: Money) -> str:
    """Pay money back."""
    return "Done"


AGENT = Agent(
    name="support",
    model=ScriptedModel(
        [UseTool(tool="refund", arguments={"amount": "8.00"}), Answer(text="Done")],
        most=usd("0.10"),
        price=usd("0.03"),
    ),
    tools=[refund],
    budgets={"model": usd("1"), "refunds": usd("300")},
)


async def finished_run(database: AsyncConnection) -> UUID:
    """A run with a good ending. There's another one, so that nothing may mix them up."""
    other = Agent("other", AGENT.model, AGENT.tools, {"model": usd("2"), "refunds": usd("9")})
    await start(database, other.new_run("Refund it"), NOON)
    run_id = await start(database, AGENT.new_run("Refund it"), NOON)
    await finish(database, PretendClock(), AGENT)
    assert (await history(database, run_id))[-1] == RunFinished(answer="Done")
    assert await check(database, run_id) == []
    return run_id


DAMAGE = {
    "UPDATE runs SET status = 'ready' WHERE id = %s": [
        "Run status: ready in the table, done after the events"
    ],
    "UPDATE runs SET next_seq = next_seq + 1 WHERE id = %s": [
        "Run next event: 13 in the table, 12 after the events"
    ],
    "UPDATE runs SET ticket = 1 WHERE id = %s": [
        "The run has ticket 1, but Event 11 before it has 7"
    ],
    "UPDATE events SET ticket = 1 WHERE seq = 7 AND run_id = %s": [
        "Event 7 has ticket 1, but Event 6 before it has 4"
    ],
    "UPDATE events SET seq = 12 WHERE seq = 11 AND run_id = %s": ["An event is missing in between"],
    "UPDATE actions SET status = 'sent' WHERE action_id = 'a2' AND run_id = %s": [
        "Action a2: refund, sent in the table, refund, settled after the events"
    ],
    "UPDATE actions SET tool = 'look' WHERE action_id = 'a2' AND run_id = %s": [
        "Action a2: look, settled in the table, refund, settled after the events"
    ],
    "UPDATE budgets SET held = 10000 WHERE name = 'refunds' AND run_id = %s": [
        "Budget refunds: $0.01 held and $8.00 spent of $300.00 in the table,"
        " $0.00 held and $8.00 spent of $300.00 after the events"
    ],
    "DELETE FROM holds WHERE action_id = 'a2' AND run_id = %s": [
        "Money for a2, try 1, from refunds: missing in the table, $8.00 spent after the events"
    ],
    "UPDATE holds SET status = 'held' WHERE action_id = 'a1' AND run_id = %s": [
        "Money for a1, try 1, from model: $0.10 held in the table, $0.10 spent after the events"
    ],
}


@by_hand
@pytest.mark.parametrize("damage", DAMAGE)
async def test_finds_every_difference(database: AsyncConnection, damage: str) -> None:
    run_id = await finished_run(database)
    await database.execute(damage.encode(), [run_id])
    assert await check(database, run_id) == DAMAGE[damage]


@by_hand
async def test_events_from_before_have_no_ticket(database: AsyncConnection) -> None:
    run_id = await finished_run(database)
    await database.execute("UPDATE events SET ticket = NULL WHERE seq < 6")
    assert await check(database, run_id) == []


async def test_a_worker_may_be_busy_at_the_same_time(database: AsyncConnection) -> None:
    run_id = await start(database, AGENT.new_run("Refund it"), NOON)
    async with await another(database) as second:
        work = asyncio.create_task(finish(database, PretendClock(), AGENT))
        checks = 0
        while not work.done():
            assert await check(second, run_id) == []
            checks += 1
        await work
    assert checks > 3


@by_hand
async def test_the_command(database: AsyncConnection, monkeypatch: pytest.MonkeyPatch) -> None:
    run_id = await finished_run(database)
    address = make_conninfo(LOCAL, dbname=database.info.dbname)
    monkeypatch.setenv("LATCH_DATABASE_URL", address)

    def command(each: UUID) -> tuple[int, str]:
        result = CliRunner().invoke(app, ["check", str(each)])
        return result.exit_code, result.output

    assert await asyncio.to_thread(command, run_id) == (0, "The tables fit the events.\n")
    nobody = uuid4()
    assert await asyncio.to_thread(command, nobody) == (1, f"There is no run {nobody}\n")
    await database.execute("UPDATE runs SET status = 'ready', next_seq = 1")
    code, output = await asyncio.to_thread(command, run_id)
    assert code == 1
    assert output.splitlines() == [
        "Run next event: 1 in the table, 12 after the events",
        "Run status: ready in the table, done after the events",
    ]
