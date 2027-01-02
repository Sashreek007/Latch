"""The tables for money."""

from uuid import UUID, uuid4

import pytest
from psycopg import AsyncConnection
from psycopg.errors import CheckViolation, ForeignKeyViolation, UniqueViolation

from latch.core.events import ActionPlanned, RunStarted
from latch.core.money import Money, usd
from latch.store.runs import append, history, start
from tests.helpers import NOON


def started(**budgets: str) -> RunStarted:
    return RunStarted(
        agent="refunds",
        task="My mug arrived broken",
        budgets={name: usd(most) for name, most in budgets.items()},
    )


async def test_each_run_gets_its_own_budgets(database: AsyncConnection) -> None:
    big = await start(database, started(refunds="300", model="0.50"), NOON)
    small = await start(database, started(refunds="20"), NOON)
    none = await start(database, started(), NOON)

    cursor = await database.execute("SELECT run_id, name, most, held, spent FROM budgets")
    assert sorted(await cursor.fetchall()) == sorted(
        [
            (big, "refunds", 300_000_000, 0, 0),
            (big, "model", 500_000, 0, 0),
            (small, "refunds", 20_000_000, 0, 0),
        ]
    )
    assert await history(database, big) == [started(refunds="300", model="0.50")]
    assert await history(database, none) == [started()]


async def test_a_run_never_starts_without_its_budgets(database: AsyncConnection) -> None:
    wrong = RunStarted(agent="refunds", task="Help", budgets={"a": usd("1"), "b": Money(-1)})
    with pytest.raises(CheckViolation):
        await start(database, wrong, NOON)

    for table in ("runs", "events", "budgets"):
        cursor = await database.execute(f"SELECT count(*) FROM {table}".encode())
        assert await cursor.fetchone() == (0,), table


@pytest.mark.parametrize("shared", [True, False])
async def test_a_name_belongs_to_one_budget(database: AsyncConnection, shared: bool) -> None:
    run_id = await start(database, started(), NOON)
    other = await start(database, started(), NOON)
    add = "INSERT INTO budgets (run_id, name, most) VALUES (%s, 'refunds', 20)"
    await database.execute(add, [None if shared else run_id])
    await database.execute(add, [other])

    with pytest.raises(UniqueViolation):
        await database.execute(add, [None if shared else run_id])


@pytest.mark.parametrize("column", ["most", "held", "spent"])
async def test_no_amount_is_ever_below_zero(database: AsyncConnection, column: str) -> None:
    await start(database, started(refunds="20"), NOON)
    with pytest.raises(CheckViolation):
        await database.execute(f"UPDATE budgets SET {column} = -1".encode())


async def hold(
    database: AsyncConnection, run_id: UUID, action_id: str = "a1", number: int = 1, amount: int = 5
) -> None:
    await database.execute(
        "INSERT INTO holds (run_id, action_id, try, budget_id, amount, status)"
        " SELECT %s, %s, %s, id, %s, 'held' FROM budgets",
        [run_id, action_id, number, amount],
    )


async def test_a_hold_belongs_to_one_try_of_an_action(database: AsyncConnection) -> None:
    run_id = await start(database, started(refunds="20"), NOON)
    planned = ActionPlanned(action_id="a1", tool="refund", arguments={})
    await append(database, run_id, 0, planned, "ready")
    await hold(database, run_id)
    await hold(database, run_id, number=2)

    with pytest.raises(UniqueViolation):
        await hold(database, run_id)
    with pytest.raises(CheckViolation):
        await hold(database, run_id, number=3, amount=-5)
    for wrong_run, wrong_action in ((run_id, "a2"), (uuid4(), "a1")):
        with pytest.raises(ForeignKeyViolation):
            await hold(database, wrong_run, wrong_action)
