"""Actions that are only sent after a person has approved exactly them."""

from collections.abc import Sequence
from dataclasses import replace
from datetime import timedelta
from uuid import UUID

import pytest
from psycopg import AsyncConnection

from latch.core.events import (
    ActionSent,
    ActionSettled,
    ActionUnsure,
    Event,
    Hold,
    PersonDecided,
    RunFinished,
    RunStarted,
    RunWaiting,
)
from latch.core.fingerprint import fingerprint
from latch.core.money import Money, usd
from latch.core.person import answer, approve, go_on, refuse
from latch.core.state import RunState
from latch.core.steps import Answer, UseTool
from latch.models.scripted import ScriptedModel
from latch.store.runs import claim, decide, history, start
from latch.tools.tool import Tool, tool
from latch.worker.loop import Agent
from tests.helpers import NOON, PretendClock, finish, work_for

sent: list[tuple[int, str]] = []  # what really arrived at the payment service


@pytest.fixture(autouse=True)
def nothing_sent() -> None:
    sent.clear()


@tool(kind="keyed", key_lifetime=timedelta(hours=23), spends="refunds", ask_above=usd("50"))
async def refund(key: str, amount: Money, note: str = "Sorry") -> str:
    sent.append((amount, note))
    return f"Refund {len(sent)}"


def new_agent(*amounts: str, tool: Tool = refund) -> Agent:
    refunds = [UseTool(tool="refund", arguments={"amount": amount}) for amount in amounts]
    return Agent("refunds", ScriptedModel([*refunds, Answer(text="Done")]), [tool])


async def new_run(database: AsyncConnection) -> UUID:
    budgets = {"refunds": usd("1000")}
    return await start(database, RunStarted(agent="refunds", task="Help", budgets=budgets), NOON)


async def last(database: AsyncConnection, run_id: UUID) -> Event:
    return (await history(database, run_id))[-1]


async def say(database: AsyncConnection, run_id: UUID, *events: Event) -> None:
    def choose(state: RunState) -> Sequence[Event]:
        return events

    await decide(database, run_id, NOON, choose)


def needs_yes(amount: str, note: str = "Sorry", changed: bool = False) -> RunWaiting:
    reason = f"refund is about ${amount}. Above $50.00, a person has to say yes"
    if changed:
        reason = f"It's not what was approved any more. {reason}"
    exactly = fingerprint("refund", {"amount": usd(amount), "note": note})
    spends = Hold(budget="refunds", amount=usd(amount))
    return RunWaiting(reason=reason, approve=exactly, spends=spends)


async def test_waits_above_the_limit(database: AsyncConnection) -> None:
    agent = new_agent("50.00", "50.01")
    run_ids = [await new_run(database) for _ in range(2)]
    await finish(database, PretendClock(), agent)

    for run_id in run_ids:
        assert await last(database, run_id) == needs_yes("50.01")
    assert sent == [(usd("50"), "Sorry")] * 2  # exactly the limit is still fine
    assert await claim(database, NOON + timedelta(days=9)) is None  # no worker has to wait
    held = await database.execute("SELECT DISTINCT held FROM budgets")
    assert await held.fetchall() == [(0,)]  # the money isn't held for somebody who may say no


async def test_after_a_yes_it_is_sent(database: AsyncConnection) -> None:
    agent, clock = new_agent("220.00", "220.00"), PretendClock()
    other, run_id = [await new_run(database) for _ in range(2)]
    await finish(database, clock, agent)
    await decide(database, run_id, NOON, lambda state: approve(state, "a2"))
    await finish(database, clock, agent)
    assert sent == [(usd("220"), "Sorry")]
    assert await last(database, other) == needs_yes("220.00")
    assert await last(database, run_id) == needs_yes("220.00")  # once more, so a new yes

    await decide(database, run_id, NOON, lambda state: approve(state, "a4"))
    await finish(database, clock, agent)
    assert len(sent) == 2
    assert await last(database, run_id) == RunFinished(answer="Done")


async def test_after_a_no_the_model_goes_on(database: AsyncConnection) -> None:
    agent, clock = new_agent("220.00", "20.00"), PretendClock()
    run_id = await new_run(database)
    await finish(database, clock, agent)
    await decide(database, run_id, NOON, lambda state: refuse(state, "a2"))
    await finish(database, clock, agent)
    assert sent == [(usd("20"), "Sorry")]
    assert await last(database, run_id) == RunFinished(answer="Done")


async def test_another_amount_needs_another_yes(database: AsyncConnection) -> None:
    agent, clock = new_agent("220.00"), PretendClock()
    run_id = await new_run(database)
    await finish(database, clock, agent)
    await decide(database, run_id, NOON, lambda state: approve(state, "a2"))
    await database.execute(  # this should never happen, but a mistake in Latch could do it
        "UPDATE events SET data = jsonb_set(data, '{arguments,amount}', '\"900.00\"')"
        " WHERE type = 'action_planned' AND data->>'tool' = 'refund'"
    )
    await finish(database, clock, agent)
    assert sent == []
    assert await last(database, run_id) == needs_yes("900.00", changed=True)

    await decide(database, run_id, NOON, lambda state: approve(state, "a2"))
    await finish(database, clock, agent)
    assert sent == [(usd("900"), "Sorry")]


async def test_notices_if_the_tool_was_edited(database: AsyncConnection) -> None:
    """The plan is the same, but something else would be sent."""

    @tool(kind="keyed", key_lifetime=timedelta(hours=23), spends="refunds", ask_above=usd("50"))
    async def edited(key: str, amount: Money, note: str = "Go away") -> str:
        sent.append((amount, note))
        return "Refunded"

    clock = PretendClock()
    run_id = await new_run(database)
    await finish(database, clock, new_agent("220.00"))
    await decide(database, run_id, NOON, lambda state: approve(state, "a2"))
    await finish(database, clock, new_agent("220.00", tool=replace(edited, name="refund")))
    assert sent == []
    assert await last(database, run_id) == needs_yes("220.00", note="Go away", changed=True)


async def test_one_yes_is_enough_for_all_tries(database: AsyncConnection) -> None:
    async def breaks(key: str, amount: Money, note: str) -> str:
        sent.append((amount, note))
        raise TimeoutError

    clock = PretendClock()
    run_id = await new_run(database)
    broken = new_agent("220.00", tool=replace(refund, function=breaks))
    await finish(database, clock, broken)
    await decide(database, run_id, NOON, lambda state: approve(state, "a2"))
    await work_for(300, database, clock, broken)
    assert len(sent) == 8
    assert "It failed 8 times" in str(await last(database, run_id))

    await decide(database, run_id, clock.time, go_on)
    await finish(database, clock, new_agent("220.00"))
    assert len(sent) == 9
    assert await last(database, run_id) == RunFinished(answer="Done")


async def test_an_unsure_action_isnt_sent_again_without_a_yes(database: AsyncConnection) -> None:
    """Somebody set the limit after the first try. A no would come too late for that one."""
    clock = PretendClock()
    run_id = await new_run(database)

    async def breaks(key: str, amount: Money, note: str) -> str:
        sent.append((amount, note))
        raise TimeoutError

    await finish(
        database,
        clock,
        new_agent("220.00", tool=replace(refund, function=breaks, ask_above=None)),
    )
    await work_for(300, database, clock, new_agent("220.00"))
    assert len(sent) == 1
    events = await history(database, run_id)
    assert isinstance(events[-1], RunWaiting)
    assert events[-1].approve is None
    assert "It can't be sent again. refund is about $220.00" in events[-1].reason
    tries = [e for e in events if isinstance(e, ActionSent | ActionUnsure) and e.action_id == "a2"]
    assert len(tries) == 2  # it was sent once, and then it was unsure

    await decide(database, run_id, clock.time, lambda state: answer(state, "a2", True))
    await finish(database, clock, new_agent("220.00"))
    assert await last(database, run_id) == RunFinished(answer="Done")


@tool(kind="local", ask_above=usd("5"))
async def credit(connection: AsyncConnection, amount: Money) -> str:
    sent.append((amount, "credit"))
    return "Done"


async def test_works_for_a_tool_without_a_budget(database: AsyncConnection) -> None:
    agent = replace(new_agent("5.01"), tools=[replace(credit, name="refund")])
    run_id, clock = await new_run(database), PretendClock()
    await finish(database, clock, agent)
    assert sent == []
    await decide(database, run_id, NOON, lambda state: approve(state, "a2"))
    await finish(database, clock, agent)
    assert sent == [(usd("5.01"), "credit")]


async def test_a_yes_to_something_else_doesnt_count(database: AsyncConnection) -> None:
    """Even if somebody writes the event by hand."""
    run_id, clock = await new_run(database), PretendClock()
    await finish(database, clock, new_agent("220.00"))
    exactly = fingerprint("refund", {"amount": usd("20"), "note": "Sorry"})
    yes = PersonDecided(decision="approved", action_id="a2", fingerprint=exactly)
    await say(database, run_id, yes)
    await finish(database, clock, new_agent("220.00"))
    assert sent == []
    settled = [e for e in await history(database, run_id) if isinstance(e, ActionSettled)]
    assert len(settled) == 1  # only the model's first answer
