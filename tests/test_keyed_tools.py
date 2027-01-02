"""Tools with a key. Latch sends it again, and the service can tell that it's a repeat."""

from collections.abc import Awaitable, Callable, Iterator
from dataclasses import replace
from datetime import timedelta
from typing import Any
from uuid import UUID

import httpx
import pytest
from psycopg import AsyncConnection

from examples.services.payments import Payments
from examples.support import tools
from examples.support.tools import refund
from latch.core.actions import DidNotHappen
from latch.core.events import (
    MODEL,
    ActionPlanned,
    ActionSent,
    ActionSettled,
    ActionUnsure,
    Event,
    Hold,
    RunFinished,
    RunStarted,
    RunWaiting,
)
from latch.core.money import Money, usd
from latch.core.person import go_on
from latch.core.steps import Answer, UseTool
from latch.models.scripted import ScriptedModel
from latch.store.runs import append, decide, history, start
from latch.worker.loop import Agent
from tests.helpers import NOON, PretendClock, after, another, running, work_for

STARTED = RunStarted(agent="refunds", task="My mug arrived broken", budgets={"refunds": usd("300")})
REFUND = UseTool(tool="refund", arguments={"order": 1042, "amount": "8.00"})
ANSWER = Answer(text="You get your $8 back.")
SENT = ActionSent(
    action_id="a2",
    key_until=NOON + timedelta(hours=23),
    hold=Hold(budget="refunds", amount=usd("8")),
)
AGAIN = SENT.model_copy(update={"hold": None})  # the same time, and the money is already held
BEFORE: list[Event] = [
    STARTED,
    ActionPlanned(action_id="a1", tool=MODEL, arguments={}),
    ActionSent(action_id="a1"),
    ActionSettled(action_id="a1", outcome="happened", result=REFUND.model_dump_json()),
    ActionPlanned(action_id="a2", tool="refund", arguments=REFUND.arguments),
    SENT,
]
AFTER: list[Event] = [
    ActionPlanned(action_id="a3", tool=MODEL, arguments={}),
    ActionSent(action_id="a3"),
    ActionSettled(action_id="a3", outcome="happened", result=ANSWER.model_dump_json()),
    RunFinished(answer="You get your $8 back."),
]


def settled(result: str, outcome: Any = "happened") -> ActionSettled:
    return ActionSettled(action_id="a2", outcome=outcome, result=result)


def unsure(reason: str) -> ActionUnsure:
    return ActionUnsure(action_id="a2", reason=reason)


def new_agent(function: Callable[..., Awaitable[str]] = refund.function) -> Agent:
    model = ScriptedModel([REFUND, ANSWER])
    return Agent("refunds", model, [replace(refund, function=function)])


async def start_at(database: AsyncConnection, events: int) -> UUID:
    """A run that already has its first events. Nobody has it."""
    run_id = await start(database, STARTED, NOON)
    for event in BEFORE[1:events]:
        await append(database, run_id, 0, event, "ready")
    return run_id


@pytest.fixture
def payments(monkeypatch: pytest.MonkeyPatch) -> Iterator[httpx.Client]:
    """A real payment service for the real tool, but it isn't patient."""
    with running(Payments(port=0)) as client:
        monkeypatch.setattr(tools, "PAYMENTS", str(client.base_url).rstrip("/"))
        monkeypatch.setattr(tools, "TIMEOUT", 0.3)
        yield client


async def test_a_lost_reply_is_only_one_refund(
    database: AsyncConnection, payments: httpx.Client
) -> None:
    payments.post("/lose-next-reply")
    run_ids = [await start(database, STARTED, NOON) for _ in range(2)]
    await work_for(120, database, PretendClock(), new_agent())

    runs = [await history(database, run_id) for run_id in run_ids]
    lost, fine = sorted(runs, key=len, reverse=True)
    timeout = unsure("ReadTimeout('')")
    assert lost == [*BEFORE, timeout, AGAIN, settled("Refund r1: $8.00 for order 1042"), *AFTER]
    assert fine == [*BEFORE, settled("Refund r2: $8.00 for order 1042"), *AFTER]
    assert payments.get("/").json() == [  # one for each run, because the keys are different
        {"id": "r1", "order": 1042, "amount": "8.00"},
        {"id": "r2", "order": 1042, "amount": "8.00"},
    ]


async def test_a_crash_is_only_one_refund(
    database: AsyncConnection, payments: httpx.Client
) -> None:
    run_id = await start(database, STARTED, NOON)
    clock = PretendClock()

    async def crashes_after_the_refund(key: str, order: int, amount: Money) -> str:
        await refund(key, order, amount)
        raise SystemExit

    with pytest.raises(SystemExit):
        await work_for(1, database, clock, new_agent(crashes_after_the_refund))
    clock.advance(30)
    await work_for(5, database, clock, new_agent())

    lost = unsure("It was sent, but no result was saved")
    assert await history(database, run_id) == [
        *BEFORE, lost, AGAIN, settled("Refund r1: $8.00 for order 1042"), *AFTER
    ]  # fmt: skip
    assert len(payments.get("/").json()) == 1


async def test_each_action_has_its_own_key(database: AsyncConnection) -> None:
    run_ids = [await start(database, STARTED, NOON) for _ in range(2)]
    keys: list[str] = []

    async def breaks_often(key: str, order: int, amount: Money) -> str:
        keys.append(key)
        if keys.count(key) < 3:
            raise TimeoutError
        return "Refunded"

    twice = replace(new_agent(breaks_often), model=ScriptedModel([REFUND, REFUND, ANSWER]))
    await work_for(500, database, PretendClock(), twice)

    # Written out, because a new version of Latch has to make the same keys.
    both = [f"{run_id}-{action_id}" for run_id in run_ids for action_id in ("a2", "a4")]
    assert sorted(keys) == sorted(both * 3)
    assert [(await history(database, run_id))[-1] for run_id in run_ids] == [AFTER[-1]] * 2


async def test_a_later_try_cant_speak_for_the_first(database: AsyncConnection) -> None:
    run_id = await start_at(database, events=5)
    answers = [DidNotHappen("No line"), TimeoutError(), DidNotHappen("No line"), "Refunded"]

    async def each_time_different(key: str, order: int, amount: Money) -> str:
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    agent = replace(new_agent(each_time_different), model=ScriptedModel([REFUND, REFUND, ANSWER]))
    sent, again = (event.model_copy(update={"action_id": "a4"}) for event in (SENT, AGAIN))
    await work_for(300, database, PretendClock(), agent)

    events = await history(database, run_id)
    assert events[5:7] == [SENT, settled("No line", "did_not_happen")]  # there was no try before it
    assert events[11:17] == [
        sent,
        ActionUnsure(action_id="a4", reason="TimeoutError()"),
        again,
        ActionUnsure(
            action_id="a4",
            reason='StillUnsure("Only this try is certain that it didn\'t happen: No line")',
        ),
        again,
        ActionSettled(action_id="a4", outcome="happened", result="Refunded"),
    ]


async def test_the_service_may_refuse_a_later_try(
    database: AsyncConnection, payments: httpx.Client
) -> None:
    payments.post("/lose-next-reply")
    cash = UseTool(tool="refund", arguments={"order": 1044, "amount": "8.00"})
    agent = replace(new_agent(), model=ScriptedModel([cash, ANSWER]))
    run_id = await start(database, STARTED, NOON)
    await work_for(120, database, PretendClock(), agent)

    events = await history(database, run_id)
    assert events[5:9] == [
        SENT,
        unsure("ReadTimeout('')"),
        AGAIN,
        settled("Order 1044 was paid in cash", "refused"),  # the same key, so the same answer
    ]
    assert payments.get("/").json() == []


async def test_a_service_that_isnt_there_leaves_it_unsure(
    database: AsyncConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(tools, "PAYMENTS", "http://127.0.0.1:9")
    run_id = await start_at(database, events=5)
    await work_for(1, database, PretendClock(), new_agent())
    [sent, problem] = (await history(database, run_id))[5:]
    assert sent == SENT
    assert isinstance(problem, ActionUnsure)
    assert problem.reason.startswith("ConnectError")


@pytest.mark.parametrize("crash", [True, False])
async def test_an_old_key_is_never_sent_again(database: AsyncConnection, crash: bool) -> None:
    """Nobody worked for almost a day, and the service may have forgotten the key."""
    in_time, too_late = [await start_at(database, events=6) for _ in range(2)]
    if not crash:
        for run_id in (in_time, too_late):
            await append(database, run_id, 0, unsure("TimeoutError()"), "ready")
    used: list[str] = []

    async def counts(key: str, order: int, amount: Money) -> str:
        used.append(key)
        return "Refunded"

    hours = timedelta(hours=23).total_seconds()
    async with await another(database) as other:
        await other.execute("UPDATE runs SET wake_at = %s WHERE id = %s", [after(hours), too_late])
    clock = PretendClock(after(hours - 1))
    await work_for(1, database, clock, new_agent(counts))
    assert used == [f"{in_time}-a2"]
    assert (await history(database, in_time))[7:9] == [AGAIN, settled("Refunded")]

    await work_for(60, database, clock, new_agent(counts))
    assert used == [f"{in_time}-a2"]
    reason = "Nobody knows if refund happened, and its key is too old by now"
    assert (await history(database, too_late))[7:] == [RunWaiting(reason=reason)]


async def test_a_new_action_gets_a_new_key_time(database: AsyncConnection) -> None:
    run_id = await start(database, STARTED, NOON)
    clock = PretendClock()

    async def takes_a_day(key: str, order: int, amount: Money) -> str:
        clock.advance(24 * 3600)
        return "Refunded"

    agent = replace(new_agent(takes_a_day), model=ScriptedModel([REFUND, REFUND, ANSWER]))
    await work_for(1, database, clock, agent)

    sent = [e for e in await history(database, run_id) if isinstance(e, ActionSent)]
    later = SENT.model_copy(update={"action_id": "a4", "key_until": after((24 + 23) * 3600)})
    assert [event for event in sent if event.key_until] == [SENT, later]


async def test_eight_more_tries_still_have_the_same_key(
    database: AsyncConnection, payments: httpx.Client
) -> None:
    """The service did it the first time, but its replies got lost."""
    run_id = await start(database, STARTED, NOON)
    clock = PretendClock()
    keys: list[str] = []
    lost = 15

    async def loses_replies(key: str, order: int, amount: Money) -> str:
        keys.append(key)
        result = await refund(key, order, amount)
        if len(keys) <= lost:
            raise TimeoutError
        return result

    await work_for(200, database, clock, new_agent(loses_replies))
    assert len(keys) == 8
    await decide(database, run_id, clock.time, go_on)
    await work_for(200, database, clock, new_agent(loses_replies))

    assert keys == [f"{run_id}-a2"] * 16
    events = await history(database, run_id)
    assert events[-1] == AFTER[-1]
    # The key's time still begins with the first try, and that one held the money for all of them.
    assert (events.count(SENT), events.count(AGAIN)) == (1, 15)
    assert len(payments.get("/").json()) == 1
