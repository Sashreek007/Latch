"""The tables for money."""

import asyncio
from uuid import UUID, uuid4

import pytest
from psycopg import AsyncConnection
from psycopg.errors import CheckViolation, ForeignKeyViolation, UniqueViolation

from latch.core.events import (
    ActionPlanned,
    ActionSent,
    ActionSettled,
    ActionUnsure,
    Event,
    Hold,
    Outcome,
    RunStarted,
)
from latch.core.money import Money, usd
from latch.store.budgets import NotEnough, hold
from latch.store.runs import append, history, start
from tests.helpers import NOON, another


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


async def add_hold(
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
    await add_hold(database, run_id)
    await add_hold(database, run_id, number=2)

    with pytest.raises(UniqueViolation):
        await add_hold(database, run_id)
    with pytest.raises(CheckViolation):
        await add_hold(database, run_id, number=3, amount=-5)
    for wrong_run, wrong_action in ((run_id, "a2"), (uuid4(), "a1")):
        with pytest.raises(ForeignKeyViolation):
            await add_hold(database, wrong_run, wrong_action)


async def planned_run(database: AsyncConnection, **budgets: str) -> UUID:
    run_id = await start(database, started(**budgets), NOON)
    planned = ActionPlanned(action_id="a1", tool="refund", arguments={})
    await append(database, run_id, 0, planned, "ready")
    return run_id


async def share(
    database: AsyncConnection, name: str, most: str, held: str = "0", spent: str = "0"
) -> None:
    await database.execute(
        "INSERT INTO budgets (name, most, held, spent) VALUES (%s, %s, %s, %s)",
        [name, usd(most), usd(held), usd(spent)],
    )


async def states(database: AsyncConnection) -> list[str]:
    cursor = await database.execute("SELECT status FROM actions ORDER BY action_id")
    return [status for (status,) in await cursor.fetchall()]


async def held(database: AsyncConnection) -> list[tuple[UUID | None, str, int]]:
    """How much is set aside in each budget."""
    cursor = await database.execute("SELECT run_id, name, held FROM budgets ORDER BY id")
    return await cursor.fetchall()


async def test_ten_runs_want_the_last_20_dollars(database: AsyncConnection) -> None:
    await share(database, "refunds", "100", held="30", spent="50")
    runs = [await planned_run(database) for _ in range(10)]
    everyone = asyncio.Barrier(10)

    async def ask(run_id: UUID) -> bool:
        async with await another(database) as mine, mine.transaction():
            await everyone.wait()  # so that they all ask at the same moment
            try:
                await hold(mine, run_id, "a1", "refunds", usd("20"))
            except NotEnough:
                return False
            return True

    got_it = await asyncio.gather(*(ask(run_id) for run_id in runs))

    assert got_it.count(True) == 1
    assert await held(database) == [(None, "refunds", usd("50"))]
    cursor = await database.execute("SELECT run_id, amount FROM holds")
    assert await cursor.fetchall() == [(runs[got_it.index(True)], usd("20"))]


async def test_every_cent_can_be_used_but_no_more(database: AsyncConnection) -> None:
    run_id = await planned_run(database, refunds="20")
    with pytest.raises(NotEnough, match=r"refunds has less than \$20.000001 left"):
        await hold(database, run_id, "a1", "refunds", Money(usd("20") + 1))
    assert await held(database) == [(run_id, "refunds", 0)]

    await hold(database, run_id, "a1", "refunds", usd("19.99"))
    await hold(database, run_id, "a1", "refunds", usd("0.01"))
    with pytest.raises(NotEnough):
        await hold(database, run_id, "a1", "refunds", Money(1))

    cursor = await database.execute("SELECT try, amount, status FROM holds ORDER BY try")
    assert await cursor.fetchall() == [(1, usd("19.99"), "held"), (2, usd("0.01"), "held")]


async def test_money_is_held_together_with_sending_or_not_at_all(
    database: AsyncConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_id = await planned_run(database, refunds="20")
    cents = [
        ActionSent(action_id="a1", hold=Hold(budget="refunds", amount=Money(n))) for n in (7, 9)
    ]

    def crash(event: Event) -> str:
        raise RuntimeError

    with monkeypatch.context() as now, pytest.raises(RuntimeError):
        now.setattr("latch.store.runs.to_json", crash)  # the event is saved after the money
        await append(database, run_id, 0, cents[0], "ready")
    assert await held(database) == [(run_id, "refunds", 0)]
    assert await states(database) == ["planned"]

    await append(database, run_id, 0, cents[1], "ready")
    assert await held(database) == [(run_id, "refunds", 9)]
    assert await states(database) == ["sent"]
    assert (await history(database, run_id))[-1] == cents[1]


async def test_without_the_money_nothing_is_sent(database: AsyncConnection) -> None:
    run_id = await planned_run(database, refunds="20")
    before = await history(database, run_id)
    for budget, problem in (("refunds", NotEnough), ("model", LookupError)):
        sent = ActionSent(action_id="a1", hold=Hold(budget=budget, amount=usd("20.01")))
        with pytest.raises(problem):
            await append(database, run_id, 0, sent, "ready")
        assert await states(database) == ["planned"]
        assert await history(database, run_id) == before


async def test_takes_the_money_from_the_right_budget(database: AsyncConnection) -> None:
    await share(database, "refunds", "1000")
    await share(database, "parcels", "1000")
    other = await planned_run(database, refunds="1000")
    mine = await planned_run(database, model="1000", refunds="1000")

    await hold(database, mine, "a1", "refunds", usd("7"))  # its own comes first
    await hold(database, mine, "a1", "parcels", usd("5"))  # there's only a shared one
    await hold(database, other, "a1", "parcels", usd("4"))

    assert await held(database) == [
        (None, "refunds", 0),
        (None, "parcels", usd("9")),
        (other, "refunds", 0),
        (mine, "model", 0),
        (mine, "refunds", usd("7")),
    ]
    with pytest.raises(LookupError, match="This run has no budget 'model'"):
        await hold(database, other, "a1", "model", Money(0))


async def money(database: AsyncConnection) -> list[tuple[int, int]]:
    """What's held and what's spent in each budget."""
    cursor = await database.execute("SELECT held, spent FROM budgets ORDER BY id")
    return await cursor.fetchall()


async def holds(database: AsyncConnection) -> list[tuple[str, int, int, str]]:
    cursor = await database.execute(
        "SELECT action_id, try, amount, status FROM holds ORDER BY budget_id, action_id, try"
    )
    return await cursor.fetchall()


async def send(database: AsyncConnection, run_id: UUID, action_id: str, dollars: str) -> None:
    sent = ActionSent(action_id=action_id, hold=Hold(budget="refunds", amount=usd(dollars)))
    if action_id != "a1":
        planned = ActionPlanned(action_id=action_id, tool="refund", arguments={})
        await append(database, run_id, 0, planned, "ready")
    await append(database, run_id, 0, sent, "ready")


@pytest.mark.parametrize(
    ("outcome", "status", "spent"),
    [("happened", "spent", "8"), ("did_not_happen", "released", "0"), ("refused", "released", "0")],
)
async def test_when_an_action_is_over_its_money_is_spent_or_free(
    database: AsyncConnection, outcome: Outcome, status: str, spent: str
) -> None:
    before, mine, after = [await planned_run(database, refunds="20") for _ in range(3)]
    for run_id in (before, mine, after):
        await send(database, run_id, "a1", "8")
    await send(database, mine, "a2", "5")
    settled = ActionSettled(action_id="a1", outcome=outcome, result="")

    await append(database, mine, 0, settled, "ready")

    assert await money(database) == [(usd("8"), 0), (usd("5"), usd(spent)), (usd("8"), 0)]
    assert await holds(database) == [
        ("a1", 1, usd("8"), "held"),
        ("a1", 1, usd("8"), status),
        ("a2", 1, usd("5"), "held"),
        ("a1", 1, usd("8"), "held"),
    ]


@pytest.mark.parametrize("outcome", ["happened", "did_not_happen", "refused"])
async def test_a_no_can_cost_something_too(database: AsyncConnection, outcome: Outcome) -> None:
    run_id = await planned_run(database, refunds="20")
    await send(database, run_id, "a1", "8")
    settled = ActionSettled(action_id="a1", outcome=outcome, result="", cost=usd("3"))
    await append(database, run_id, 0, settled, "ready")
    assert await money(database) == [(0, usd("3"))]
    assert await holds(database) == [("a1", 1, usd("8"), "spent")]


async def test_while_nobody_knows_the_money_stays_held(database: AsyncConnection) -> None:
    run_id = await planned_run(database, refunds="20")
    await send(database, run_id, "a1", "20")
    unsure = ActionUnsure(action_id="a1", reason="TimeoutError()")
    await append(database, run_id, 0, unsure, "ready")
    assert await money(database) == [(usd("20"), 0)]
    with pytest.raises(NotEnough):
        await send(database, run_id, "a2", "0.01")

    await append(database, run_id, 0, ActionSent(action_id="a1"), "ready")  # the same money
    settled = ActionSettled(action_id="a1", outcome="did_not_happen", result="")
    await append(database, run_id, 0, settled, "ready")
    assert await money(database) == [(0, 0)]
    planned = ActionSent(action_id="a2", hold=Hold(budget="refunds", amount=usd("20")))
    await append(database, run_id, 0, planned, "ready")  # now it's free for something else
    assert await money(database) == [(usd("20"), 0)]


async def test_the_money_and_the_result_are_saved_together(
    database: AsyncConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_id = await planned_run(database, refunds="20")
    await send(database, run_id, "a1", "8")
    settled = ActionSettled(action_id="a1", outcome="happened", result="Refunded")

    def crash(event: Event) -> str:
        raise RuntimeError

    with monkeypatch.context() as now, pytest.raises(RuntimeError):
        now.setattr("latch.store.runs.to_json", crash)
        await append(database, run_id, 0, settled, "ready")
    assert await money(database) == [(usd("8"), 0)]
    assert (await states(database), await holds(database)) == (
        ["sent"],
        [("a1", 1, usd("8"), "held")],
    )

    await append(database, run_id, 0, settled, "ready")
    assert await money(database) == [(0, usd("8"))]
