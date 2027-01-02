"""A person cancels a run. What was sent can't be taken back, so first Latch finds out about it."""

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from datetime import timedelta
from uuid import UUID

import pytest
from psycopg import AsyncConnection

from latch.cli.app import describe
from latch.core.actions import Found, NotFound
from latch.core.cancel import cancel
from latch.core.events import (
    MODEL,
    ActionPlanned,
    ActionSent,
    ActionSettled,
    ActionUnsure,
    Event,
    Hold,
    PersonDecided,
    RunCancelled,
    RunFinished,
    RunStarted,
    RunStopped,
    RunWaiting,
)
from latch.core.money import NOTHING, Money, usd
from latch.core.person import NoQuestion, answer, go_on
from latch.core.settle import Kind
from latch.core.state import fold
from latch.core.steps import Answer, Cancel, Do, Doubt, UseTool, next_step
from latch.models.model import NotBilled, Reply
from latch.models.scripted import ScriptedModel
from latch.store import budgets, runs
from latch.store.runs import Busy, LostLease, append, claim, decide, history, start
from latch.tools.tool import Tool, tool
from latch.worker.loop import Agent
from tests.helpers import NOON, PretendClock, after, another, work_for

STARTED = RunStarted(agent="shop", task="Help")
QUESTION = ActionPlanned(action_id="a1", tool=MODEL, arguments={})
PAY = ActionPlanned(action_id="a1", tool="pay", arguments={"amount": "8.00"})
CENTS = Hold(budget=MODEL, amount=usd("0.02"))
SENT = ActionSent(action_id="a1", hold=CENTS)
UNSURE = ActionUnsure(action_id="a1", reason="TimeoutError()")
PAID = ActionSettled(action_id="a1", outcome="happened", result="Paid")
WISH = PersonDecided(decision="cancel")
NOTHING_SENT = ActionSettled(
    action_id="a1", outcome="refused", result="The run was cancelled. Nothing was sent."
)


def no_answer(cost: Money | None) -> ActionSettled:
    result = "The run was cancelled, so nobody needs the answer."
    return ActionSettled(action_id="a1", outcome="refused", result=result, cost=cost)


@pytest.mark.parametrize(
    ("before", "saved"),
    [
        ([], [WISH, RunCancelled()]),
        ([PAY], [WISH, NOTHING_SENT, RunCancelled()]),
        ([PAY, RunWaiting(reason="$8", approve="9f3a")], [WISH, NOTHING_SENT, RunCancelled()]),
        ([PAY, SENT], [WISH]),
        ([PAY, SENT, UNSURE], [WISH]),
        ([PAY, SENT, UNSURE, RunWaiting(reason="Nobody knows")], [WISH]),
        ([PAY, SENT, PAID], [WISH, RunCancelled()]),
        ([RunStopped(reason="It wasn't finished")], [WISH, RunCancelled()]),
        ([QUESTION, SENT], [WISH]),
        ([QUESTION, SENT, UNSURE], [WISH, no_answer(CENTS.amount), RunCancelled()]),
        (  # the model said that this question costs nothing
            [QUESTION, SENT, UNSURE.model_copy(update={"cost": NOTHING})],
            [WISH, no_answer(None), RunCancelled()],
        ),
    ],
)
def test_it_ends_at_once_unless_something_was_sent(before: list[Event], saved: list[Event]) -> None:
    state = fold([STARTED, *before])
    assert cancel(state) == saved
    assert fold([STARTED, *before, *saved]).status in ("ready", "cancelled")


def test_after_the_wish_nothing_new_begins() -> None:
    sent: list[Event] = [STARTED, PAY, SENT, WISH]
    assert next_step(fold(sent)) == Doubt("a1")
    assert next_step(fold([*sent, UNSURE])) == Do(PAY, unsure=True)  # find out how it ended
    assert next_step(fold([*sent, PAID])) == Cancel(RunCancelled())
    assert next_step(fold([*sent, PAID, RunCancelled()])) is None

    asked: list[Event] = [STARTED, QUESTION, SENT, WISH]
    no = no_answer(CENTS.amount)
    assert next_step(fold([*asked, UNSURE])) == Cancel(no)
    assert next_step(fold([*asked, UNSURE, no])) == Cancel(RunCancelled())
    hello = PAID.model_copy(update={"result": Answer(text="Hello").model_dump_json()})
    assert next_step(fold([*asked, hello])) == Cancel(RunCancelled())  # the answer is too late


@pytest.mark.parametrize("end", [RunFinished(answer="Done"), RunCancelled()])
def test_it_can_be_too_late(end: Event) -> None:
    with pytest.raises(NoQuestion, match="It's too late to cancel this run. It's (done|cancelled)"):
        cancel(fold([STARTED, end]))


def test_a_second_cancel_only_helps_a_run_that_waits() -> None:
    wished: list[Event] = [STARTED, PAY, SENT, WISH]
    with pytest.raises(NoQuestion, match="Somebody has cancelled this run already"):
        cancel(fold(wished))

    failed = [*wished, *[UNSURE] * 8, RunWaiting(reason="It failed 8 times")]
    assert next_step(fold([*failed, *cancel(fold(failed))])) == Do(PAY, unsure=True)
    for help_it in (answer(fold(failed), "a1", happened=True), go_on(fold(failed))):
        assert fold([*failed, *help_it]).cancel_asked  # other decisions don't undo it

    # If a cancel comes at the same moment as the eighth error, a question to the model can wait.
    asked = [STARTED, QUESTION, SENT, WISH, UNSURE, RunWaiting(reason="It failed 8 times")]
    assert cancel(fold(asked))[-1] == RunCancelled()


# From here on with Postgres and a worker.


@dataclass
class Service:
    """Gets payments. While it has the first one, something happens, and it can lose the reply."""

    meanwhile: Callable[[], Awaitable[None]]
    loses: bool = False  # the reply
    arrives: bool = True
    keys: list[str] = field(default_factory=list[str])  # one for each request
    paid: set[str] = field(default_factory=set[str])

    async def pay(self, key: str) -> str:
        self.keys.append(key)
        first = len(self.keys) == 1
        if self.arrives or not first:
            self.paid.add(key)
        if first:
            await self.meanwhile()
            if self.loses:
                raise TimeoutError
        return "Paid"


def agent(kind: Kind, service: Service) -> Agent:
    """Its model wants to pay $8, two times."""

    async def find(key: str, amount: Money) -> Found | NotFound:
        return Found("Paid") if key in service.paid else NotFound()

    async def with_key(key: str, amount: Money) -> str:
        return await service.pay(key)

    async def without_key(amount: Money) -> str:
        return await service.pay("")

    async def local(connection: AsyncConnection, amount: Money) -> str:
        return await service.pay("")

    for function in (with_key, without_key, local):
        function.__name__ = "pay"
    day, minute = timedelta(days=1), timedelta(minutes=1)
    tools: dict[Kind, Tool] = {
        "keyed": tool(kind="keyed", key_lifetime=day, spends="refunds")(with_key),
        "lookup": tool(kind="lookup", lookup=find, late_window=minute, spends="refunds")(with_key),
        "blind": tool(kind="blind", spends="refunds")(without_key),
        "local": tool(kind="local")(local),
    }
    wants = UseTool(tool="pay", arguments={"amount": "8.00"})
    return Agent("shop", ScriptedModel([wants, wants, Answer(text="Done")]), [tools[kind]])


@pytest.fixture
async def person(database: AsyncConnection) -> AsyncIterator[AsyncConnection]:
    """A person isn't in the worker's transaction, so they have a connection of their own."""
    async with await another(database) as connection:
        yield connection


async def new_run(database: AsyncConnection, **limits: str) -> UUID:
    most = {name: usd(limit) for name, limit in limits.items()}
    return await start(database, RunStarted(agent="shop", task="Help", budgets=most), NOON)


async def ask_it_to_stop(person: AsyncConnection, run_id: UUID) -> list[str]:
    saved = await decide(person, run_id, NOON, cancel, by="Ann")
    return in_words([event for _, event in saved])


def in_words(events: Sequence[Event]) -> list[str]:
    return [describe(0, event).split(maxsplit=1)[1] for event in events]


async def what_happened(database: AsyncConnection, run_id: UUID) -> list[str]:
    """Since the payment was planned."""
    return in_words((await history(database, run_id))[4:])


async def spent(database: AsyncConnection, run_id: UUID) -> list[tuple[Money, Money]]:
    return [(each.spent, each.held) for each in await budgets.overview(database, run_id)]


PLAN = "action_planned  pay {'amount': '8.00'}"
HOLDS = "action_sent     holds $8.00 of refunds"
CANCEL = "person_decided  cancel, by Ann"
TIMEOUT = "action_unsure   TimeoutError()"


@pytest.mark.parametrize("kind", ["keyed", "lookup", "blind"])
async def test_the_result_of_what_was_sent_is_saved_first(
    database: AsyncConnection, person: AsyncConnection, kind: Kind
) -> None:
    run_id = await new_run(database, refunds="100")

    async def meanwhile() -> None:
        assert await ask_it_to_stop(person, run_id) == [CANCEL]

    service = Service(meanwhile)
    await work_for(3, database, PretendClock(), agent(kind, service))

    assert await what_happened(database, run_id) == [
        PLAN, HOLDS, CANCEL, "action_settled  happened: 'Paid'", "run_cancelled"
    ]  # fmt: skip
    assert len(service.keys) == 1
    assert await spent(database, run_id) == [(usd("8"), NOTHING)]


async def test_with_a_key_it_is_sent_again(
    database: AsyncConnection, person: AsyncConnection
) -> None:
    run_id = await new_run(database, refunds="100")

    async def meanwhile() -> None:
        await ask_it_to_stop(person, run_id)

    service = Service(meanwhile, loses=True)
    await work_for(30, database, PretendClock(), agent("keyed", service))

    assert await what_happened(database, run_id) == [
        PLAN, HOLDS, CANCEL, TIMEOUT,
        "action_sent", "action_settled  happened: 'Paid'", "run_cancelled",
    ]  # fmt: skip
    assert service.keys == [f"{run_id}-a2"] * 2  # the same key, so it's one payment
    assert await spent(database, run_id) == [(usd("8"), NOTHING)]


@pytest.mark.parametrize("arrives", [True, False])
async def test_with_a_lookup_it_is_never_sent_again(
    database: AsyncConnection, person: AsyncConnection, arrives: bool
) -> None:
    run_id = await new_run(database, refunds="100")

    async def meanwhile() -> None:
        await ask_it_to_stop(person, run_id)

    service = Service(meanwhile, loses=True, arrives=arrives)
    clock = PretendClock()
    await work_for(60, database, clock, agent("lookup", service))
    before = [PLAN, HOLDS, CANCEL, TIMEOUT]
    assert await what_happened(database, run_id) == before  # it could still arrive
    await work_for(10, database, clock, agent("lookup", service))

    gone = "did_not_happen: 'It never arrived, and then the run was cancelled'"
    end = f"action_settled  {"happened: 'Paid'" if arrives else gone}"
    assert await what_happened(database, run_id) == [*before, end, "run_cancelled"]
    assert len(service.keys) == 1
    assert await spent(database, run_id) == [(usd("8") if arrives else NOTHING, NOTHING)]


async def test_if_only_a_person_can_know_it_they_are_asked(
    database: AsyncConnection, person: AsyncConnection
) -> None:
    run_id = await new_run(database, refunds="100")

    async def meanwhile() -> None:
        await ask_it_to_stop(person, run_id)

    service, clock = Service(meanwhile, loses=True), PretendClock()
    await work_for(30, database, clock, agent("blind", service))
    asks = "run_waiting     Nobody knows if pay happened"
    assert await what_happened(database, run_id) == [PLAN, HOLDS, CANCEL, TIMEOUT, asks]

    await decide(person, run_id, clock.time, lambda state: answer(state, "a2", True), by="Ann")
    await work_for(3, database, clock, agent("blind", service))

    assert (await what_happened(database, run_id))[5:] == [
        "person_decided  happened a2, by Ann",
        "action_settled  happened: 'A person looked, and it happened'",
        "run_cancelled",
    ]
    assert len(service.keys) == 1


async def test_cancels_while_nobody_has_the_run(
    database: AsyncConnection, person: AsyncConnection
) -> None:
    run_id = await new_run(database)

    assert await ask_it_to_stop(person, run_id) == [CANCEL, "run_cancelled"]

    assert await claim(database, after(99)) is None
    assert (await runs.overview(database, NOON))[0][3] == "cancelled"
    with pytest.raises(NoQuestion, match="too late"):
        await ask_it_to_stop(person, run_id)


async def test_a_worker_that_is_about_to_send_is_stopped(
    database: AsyncConnection, person: AsyncConnection
) -> None:
    run_id = await new_run(database)
    await claim(database, NOON, worker="Bob")
    await append(database, run_id, 1, PAY, "ready")

    nothing = "action_settled  refused: 'The run was cancelled. Nothing was sent.'"
    assert await ask_it_to_stop(person, run_id) == [CANCEL, nothing, "run_cancelled"]

    with pytest.raises(LostLease):
        await append(database, run_id, 1, ActionSent(action_id="a1"), "ready")


async def test_a_worker_that_is_sending_keeps_the_run(
    database: AsyncConnection, person: AsyncConnection
) -> None:
    run_id = await new_run(database)
    await claim(database, NOON, worker="Bob")
    for event in (PAY, ActionSent(action_id="a1")):
        await append(database, run_id, 1, event, "ready")

    await ask_it_to_stop(person, run_id)
    await append(database, run_id, 1, PAID, "ready")

    cursor = await database.execute("SELECT worker FROM events ORDER BY seq")
    saved_by = [worker for (worker,) in await cursor.fetchall()]
    assert saved_by == [None, "Bob", "Bob", None, "Bob"]  # the cancel isn't Bob's work
    assert await claim(database, after(29)) is None
    assert await claim(database, after(30)) is not None


async def test_waits_for_a_local_tool_but_not_forever(
    database: AsyncConnection, person: AsyncConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_id = await new_run(database)
    waiting: list[asyncio.Task[list[str]]] = []

    async def meanwhile() -> None:
        monkeypatch.setattr(runs, "PATIENCE", timedelta(seconds=0.1))
        with pytest.raises(Busy, match="Try again"):
            await ask_it_to_stop(person, run_id)
        monkeypatch.undo()
        waiting.append(asyncio.create_task(ask_it_to_stop(person, run_id)))
        await asyncio.sleep(0.1)

    await work_for(1, database, PretendClock(), agent("local", Service(meanwhile)))

    assert await waiting[0] == [CANCEL, "run_cancelled"]
    done = ["action_settled  happened: 'Paid'", CANCEL, "run_cancelled"]
    assert await what_happened(database, run_id) == [PLAN, *done]


@pytest.mark.parametrize(
    ("error", "cost"),
    [(None, usd("0.03")), (TimeoutError(), usd("0.10")), (NotBilled("Too busy"), NOTHING)],
)
async def test_the_model_isnt_asked_again(
    database: AsyncConnection, person: AsyncConnection, error: Exception | None, cost: Money
) -> None:
    run_id = await new_run(database, model="1")
    asked: list[int] = []

    class Cancelled(ScriptedModel):
        async def ask(self, events: Sequence[Event]) -> Reply:
            asked.append(len(events))
            await ask_it_to_stop(person, run_id)
            if error is not None:
                raise error
            return await super().ask(events)

    model = Cancelled([Answer(text="Done")], most=usd("0.10"), price=usd("0.03"))
    await work_for(30, database, PretendClock(), Agent("shop", model, []))

    assert len(asked) == 1
    assert (await history(database, run_id))[-1] == RunCancelled()
    assert await spent(database, run_id) == [(cost, NOTHING)]
