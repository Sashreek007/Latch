"""What a run spends, also when its tries go wrong."""

import asyncio
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from datetime import timedelta
from uuid import UUID

import pytest
from psycopg import AsyncConnection

from latch.core.events import (
    MODEL,
    ActionSent,
    ActionSettled,
    EmptyBudget,
    Event,
    Hold,
    RunFinished,
    RunStarted,
    RunWaiting,
)
from latch.core.money import Money, usd
from latch.core.person import go_on
from latch.core.steps import Answer, UseTool
from latch.models.model import NoAnswer, Reply
from latch.models.scripted import ScriptedModel
from latch.store.budgets import share
from latch.store.runs import decide, history, start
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


@pytest.mark.tables_by_hand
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


async def test_without_enough_money_the_model_is_told(database: AsyncConnection) -> None:
    paid: list[int] = []

    async def pay(key: str, amount: Money) -> str:
        paid.append(amount)
        return "Refunded"

    def ask_for(dollars: str) -> UseTool:
        return UseTool(tool="refund", arguments={"amount": dollars})

    script = [ask_for("220"), ask_for("220"), ask_for("80"), Answer(text="Done")]
    run_id = await new_run(database, refunds="300")
    agent = Agent("refunds", ScriptedModel(script), [replace(refund, function=pay)])
    await finish(database, PretendClock(), agent)  # the clock stands still, so nobody waited

    assert paid == [usd("220"), usd("80")]
    events = await history(database, run_id)
    settled = [e for e in events if isinstance(e, ActionSettled) and e.action_id in ("a2", "a4")]
    no = "This run's budget for refunds has $80.00 left, and this needs $220.00. Nothing was sent."
    assert settled == [
        ActionSettled(action_id="a2", outcome="happened", result="Refunded"),
        ActionSettled(action_id="a4", outcome="refused", result=no),
    ]
    assert ActionSent(action_id="a4") not in events
    assert await budget(database, run_id, "refunds") == (0, usd("300"))
    assert events[-1] == RunFinished(answer="Done")


@pytest.mark.tables_by_hand
async def test_without_money_for_the_model_the_run_waits(database: AsyncConnection) -> None:
    other = await new_run(database, model="1", refunds="300")
    run_id = await new_run(database, model="0.12", refunds="300")
    await database.execute("UPDATE runs SET status = 'waiting' WHERE id = %s", [other])
    model = ScriptedModel(SCRIPT, most=usd("0.10"), price=usd("0.03"))
    agent, clock = Agent("refunds", model, [refund]), PretendClock()
    await finish(database, clock, agent)

    reason = "This run's budget for model has $0.09 left, and this needs $0.10"
    empty = EmptyBudget(name="model", shared=False)
    assert (await history(database, run_id))[-1] == RunWaiting(reason=reason, empty=empty)
    assert await budget(database, run_id, MODEL) == (0, usd("0.03"))

    await decide(database, run_id, NOON, lambda state: go_on(state, usd("0.01")))
    await finish(database, clock, agent)
    assert (await history(database, run_id))[-1] == RunFinished(answer="Done")
    assert await budget(database, run_id, MODEL) == (0, usd("0.06"))
    cursor = await database.execute("SELECT most FROM budgets WHERE name = 'model' ORDER BY id")
    assert await cursor.fetchall() == [(usd("1"),), (usd("0.13"),)]  # only this run got more


async def test_a_shared_budget_can_run_out_too(database: AsyncConnection) -> None:
    await share(database, MODEL, usd("0.15"))
    runs = [await new_run(database, model="1") for _ in range(2)]
    agent = Agent("refunds", ScriptedModel([Answer(text="Hi")], most=usd("0.10")), [])
    await finish(database, PretendClock(), agent)

    done, last = sorted(
        [(await history(database, run_id))[-1] for run_id in runs], key=lambda e: e.type
    )
    reason = "The budget that all runs share for model has $0.05 left, and this needs $0.10"
    assert last == RunWaiting(reason=reason, empty=EmptyBudget(name="model", shared=True))
    assert done == RunFinished(answer="Hi")

    await share(database, MODEL, usd("0.20"))
    for run_id in runs:
        if last in await history(database, run_id):
            await decide(database, run_id, NOON, go_on)
    await finish(database, PretendClock(), agent)
    assert [(await history(database, run_id))[-1] for run_id in runs] == [done] * 2


async def test_a_lost_reply_can_empty_the_budget(database: AsyncConnection) -> None:
    """The second try may not use the money of the first one, because that may be gone."""
    run_id = await new_run(database, model="0.15")
    problems: list[BaseException | None] = [TimeoutError()]
    model = Model([Answer(text="Hi")], most=usd("0.10"), price=usd("0.01"), problems=problems)
    agent, clock = Agent("refunds", model, []), PretendClock()
    await work_for(10, database, clock, agent)
    last = (await history(database, run_id))[-1]
    assert isinstance(last, RunWaiting)
    assert last.empty == EmptyBudget(name="model", shared=False)
    assert await holds(database, run_id) == [("a1", 1, usd("0.10"), "held")]

    await decide(database, run_id, clock.time, lambda state: go_on(state, usd("0.05")))
    await work_for(10, database, clock, agent)
    assert await budget(database, run_id, MODEL) == (0, usd("0.11"))
    assert (await history(database, run_id))[-1] == RunFinished(answer="Hi")


async def test_a_later_try_without_money_is_no_clear_no(database: AsyncConnection) -> None:
    """The first report may have been bought, so the model can't hear that nothing happened."""

    @tool(kind="read", spends="reports")
    async def buy_report(amount: Money) -> str:
        raise TimeoutError

    buy = UseTool(tool="buy_report", arguments={"amount": "2"})
    run_id = await new_run(database, reports="3")
    agent = Agent("refunds", ScriptedModel([buy, Answer(text="Done")]), [buy_report])
    await work_for(200, database, PretendClock(), agent)

    events = await history(database, run_id)
    assert isinstance(events[-1], RunWaiting)
    assert [e.type for e in events[6:]] == ["action_unsure", *["try_failed"] * 7, "run_waiting"]
    assert await budget(database, run_id, "reports") == (usd("2"), 0)


async def test_a_bill_thats_too_high_makes_the_run_wait(database: AsyncConnection) -> None:
    run_id = await new_run(database, model="1", refunds="300")
    model = ScriptedModel(SCRIPT, most=usd("0.10"), price=usd("0.25"))
    agent = Agent("refunds", model, [refund])
    await finish(database, PretendClock(), agent)

    events = await history(database, run_id)
    reason = "model cost $0.25, and only $0.10 was held"
    assert events[-1] == RunWaiting(reason=reason)
    assert [e.type for e in events[-2:]] == ["action_settled", "run_waiting"]  # no refund yet
    assert await budget(database, run_id, MODEL) == (0, usd("0.25"))

    await decide(database, run_id, NOON, go_on)
    await finish(database, PretendClock(), agent)
    # The last answer was too expensive as well, but after it there's nothing left to pay for.
    assert (await history(database, run_id))[-1] == RunFinished(answer="Done")
    assert await budget(database, run_id, MODEL) == (0, usd("0.50"))


async def test_a_no_from_the_model_has_a_price_too(database: AsyncConnection) -> None:
    run_id = await new_run(database, model="1")
    script = [NoAnswer("It can't help with that")]
    agent = Agent("refunds", ScriptedModel(script, most=usd("0.10"), price=usd("0.03")), [])
    await finish(database, PretendClock(), agent)
    assert await budget(database, run_id, MODEL) == (0, usd("0.03"))


async def test_a_model_that_costs_money_needs_a_budget(database: AsyncConnection) -> None:
    run_id = await new_run(database, refunds="300")
    asked: list[BaseException | None] = [AssertionError("It was asked")]
    agent = Agent("refunds", Model(SCRIPT, most=usd("0.01"), problems=asked), [refund])
    await work_for(200, database, PretendClock(), agent)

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
