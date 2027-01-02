"""What a run spends, also when its tries go wrong."""

import asyncio
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from datetime import timedelta
from uuid import UUID

import pytest
from psycopg import AsyncConnection

from latch.core.events import (
    ActionSent,
    ActionSettled,
    Event,
    Hold,
    RunFinished,
    RunStarted,
    RunWaiting,
)
from latch.core.money import Money, usd
from latch.core.steps import MODEL, Answer, UseTool
from latch.models.reply import Reply
from latch.models.scripted import ScriptedModel
from latch.store.runs import history, start
from latch.tools.tool import tool
from latch.worker.loop import Agent
from tests.helpers import NOON, PretendClock, another, finish, work_for

SCRIPT = [UseTool(tool="refund", arguments={"amount": "220"}), Answer(text="Done")]
NO_ANSWER = SystemExit(), TimeoutError(), None  # the third try works


@dataclass(frozen=True)
class Model(ScriptedModel):
    """Costs money, and has one of these problems at each call, as long as there are any."""

    problems: list[BaseException | None] = field(default_factory=list[BaseException | None])

    async def ask(self, events: Sequence[Event]) -> Reply:
        reply = await super().ask(events)
        problem = self.problems.pop(0) if self.problems else None
        if problem is not None:
            raise problem
        return reply


@tool(kind="keyed", key_lifetime=timedelta(hours=23), spends="refunds")
async def refund(key: str, amount: Money) -> str:
    return "Refunded"


async def new_run(database: AsyncConnection, **budgets: str) -> UUID:
    amounts = {name: usd(most) for name, most in budgets.items()}
    return await start(database, RunStarted(agent="refunds", task="Help", budgets=amounts), NOON)


async def budget(database: AsyncConnection, run_id: UUID, name: str) -> tuple[int, int]:
    """What's held and what's spent."""
    cursor = await database.execute(
        "SELECT held, spent FROM budgets WHERE run_id = %s AND name = %s", [run_id, name]
    )
    [row] = await cursor.fetchall()
    return row


async def holds(database: AsyncConnection, run_id: UUID) -> list[tuple[str, int, int, str]]:
    cursor = await database.execute(
        "SELECT action_id, try, amount, status FROM holds WHERE run_id = %s"
        " ORDER BY action_id, try",
        [run_id],
    )
    return await cursor.fetchall()


async def test_each_try_of_the_model_costs_money(database: AsyncConnection) -> None:
    other = await new_run(database, model="1", refunds="300")
    run_id = await new_run(database, model="1", refunds="300")
    await database.execute("UPDATE runs SET status = 'waiting' WHERE id = %s", [other])
    most, price = usd("0.10"), usd("0.03")
    model = Model(SCRIPT, most=most, price=price, problems=list(NO_ANSWER))
    agent, clock = Agent("refunds", model, [refund]), PretendClock()

    with pytest.raises(SystemExit):
        await finish(database, clock, agent)
    assert await budget(database, run_id, MODEL) == (most, 0)  # nobody knows if it was billed
    clock.advance(60)
    await finish(database, clock, agent)  # a timeout
    assert await budget(database, run_id, MODEL) == (most, most)
    await work_for(10, database, clock, agent)

    assert await holds(database, run_id) == [
        ("a1", 1, most, "spent"),
        ("a1", 2, most, "spent"),
        ("a1", 3, most, "spent"),
        ("a2", 1, usd("220"), "spent"),
        ("a3", 1, most, "spent"),
    ]
    assert await budget(database, run_id, MODEL) == (0, 2 * most + 2 * price)
    assert await budget(database, run_id, "refunds") == (0, usd("220"))
    assert await budget(database, other, MODEL) == (0, 0)
    settled = [e for e in await history(database, run_id) if isinstance(e, ActionSettled)]
    assert [event.cost for event in settled] == [price, None, price]


@pytest.mark.parametrize(
    ("price", "spent", "status"),
    [
        (None, "0.10", "spent"),  # it didn't say, so it's the most
        (usd("0.25"), "0.25", "spent"),  # more than we thought, but that's what it was
        (usd("0"), "0", "released"),
    ],
)
async def test_the_real_cost_is_saved(
    database: AsyncConnection, price: Money | None, spent: str, status: str
) -> None:
    run_id = await new_run(database, model="1")
    model = ScriptedModel([Answer(text="Hi")], most=usd("0.10"), price=price)
    await finish(database, PretendClock(), Agent("refunds", model, []))

    assert await budget(database, run_id, MODEL) == (0, usd(spent))
    assert await holds(database, run_id) == [("a1", 1, usd("0.10"), status)]


async def test_all_tries_of_a_tool_share_one_hold(database: AsyncConnection) -> None:
    """With one for each try, the second one would find only $80."""
    run_id = await new_run(database, refunds="300")
    problems: list[BaseException | None] = list(NO_ANSWER)
    held: list[tuple[int, int]] = []

    async def breaks_twice(key: str, amount: Money) -> str:
        held.append(await budget(database, run_id, "refunds"))
        if problem := problems.pop(0):
            raise problem
        return "Refunded"

    agent = Agent("refunds", ScriptedModel(SCRIPT), [replace(refund, function=breaks_twice)])
    clock = PretendClock()
    with pytest.raises(SystemExit):
        await finish(database, clock, agent)
    clock.advance(60)
    await work_for(10, database, clock, agent)

    assert held == [(usd("220"), 0)] * 3
    assert await holds(database, run_id) == [("a2", 1, usd("220"), "spent")]
    assert await budget(database, run_id, "refunds") == (0, usd("220"))
    sent = [e.hold for e in await history(database, run_id) if isinstance(e, ActionSent)]
    assert sent == [None, Hold(budget="refunds", amount=usd("220")), None, None, None]
    assert (await history(database, run_id))[-1] == RunFinished(answer="Done")


async def test_a_tool_that_reads_pays_for_each_try(database: AsyncConnection) -> None:
    problems: list[BaseException | None] = [TimeoutError(), None]

    @tool(kind="read", spends="reports")
    async def buy_report(amount: Money) -> str:
        if problem := problems.pop(0):
            raise problem
        return "All good"

    buy = UseTool(tool="buy_report", arguments={"amount": "2"})
    run_id = await new_run(database, reports="10")
    agent = Agent("refunds", ScriptedModel([buy, Answer(text="Done")]), [buy_report])
    await work_for(10, database, PretendClock(), agent)

    assert await holds(database, run_id) == [
        ("a2", 1, usd("2"), "spent"),
        ("a2", 2, usd("2"), "spent"),
    ]
    assert await budget(database, run_id, "reports") == (0, usd("4"))


async def test_a_model_that_costs_money_needs_a_budget(database: AsyncConnection) -> None:
    run_id = await new_run(database, refunds="300")
    asked: list[BaseException | None] = [AssertionError("It was asked")]
    agent = Agent("refunds", Model(SCRIPT, most=usd("0.01"), problems=asked), [refund])
    await work_for(60, database, PretendClock(), agent)

    last = (await history(database, run_id))[-1]
    assert isinstance(last, RunWaiting)
    assert "This run has no budget 'model'" in last.reason
    assert len(asked) == 1


async def test_two_runs_dont_mix_up_their_money(database: AsyncConnection) -> None:
    """They work at the same time, and both have an action called a1."""
    runs = [await new_run(database, model=most) for most in ("1", "2")]
    answers = asyncio.Barrier(2)

    class Together(ScriptedModel):
        async def ask(self, events: Sequence[Event]) -> Reply:
            await answers.wait()
            return await super().ask(events)

    agent = Agent("refunds", Together([Answer(text="Hi")], most=usd("0.10")), [])
    async with await another(database) as other:
        await asyncio.gather(
            *(finish(each, PretendClock(), agent) for each in (database, other)),
        )
    assert [await budget(database, run_id, MODEL) for run_id in runs] == [(0, usd("0.10"))] * 2
