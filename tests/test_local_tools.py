"""Tools that write to your own tables. The note and the event are saved together, or not at all."""

from collections.abc import Awaitable, Callable
from dataclasses import replace
from uuid import UUID

import pytest
from psycopg import AsyncConnection
from psycopg.errors import UniqueViolation
from psycopg.pq import TransactionStatus

from latch.core.actions import DidNotHappen, Refused
from latch.core.events import (
    ActionPlanned,
    ActionSent,
    ActionSettled,
    ActionUnsure,
    Event,
    Outcome,
    RunFinished,
    RunStarted,
)
from latch.core.steps import MODEL, Answer, UseTool
from latch.models.scripted import ScriptedModel
from latch.store.runs import LEASE, append, claim, history, start
from latch.tools.tool import tool
from latch.worker.loop import Agent, take_a_turn
from tests.helpers import NOON, PretendClock, after, another, finish, ignore, stop

STARTED = RunStarted(agent="notes", task="The handle is broken")
ADD_NOTE = UseTool(tool="add_note", arguments={"text": "The handle is broken"})
ANSWER = Answer(text="I wrote it down.")
WHOLE_RUN: list[Event] = [
    STARTED,
    ActionPlanned(action_id="a1", tool=MODEL, arguments={}),
    ActionSent(action_id="a1"),
    ActionSettled(action_id="a1", outcome="happened", result=ADD_NOTE.model_dump_json()),
    ActionPlanned(action_id="a2", tool="add_note", arguments=ADD_NOTE.arguments),
    ActionSettled(action_id="a2", outcome="happened", result="Noted"),  # it was never "sent"
    ActionPlanned(action_id="a3", tool=MODEL, arguments={}),
    ActionSent(action_id="a3"),
    ActionSettled(action_id="a3", outcome="happened", result=ANSWER.model_dump_json()),
    RunFinished(answer="I wrote it down."),
]


@tool(kind="local")
async def add_note(connection: AsyncConnection, text: str) -> str:
    await connection.execute("INSERT INTO notes VALUES (%s)", [text])
    return "Noted"


def new_agent(function: Callable[..., Awaitable[str]] = add_note.function) -> Agent:
    model = ScriptedModel([ADD_NOTE, ANSWER])
    return Agent("notes", model, [replace(add_note, function=function)])


@pytest.fixture
async def shop(database: AsyncConnection) -> AsyncConnection:
    """Latch's tables, and one that belongs to the shop."""
    await database.execute("CREATE TABLE notes (text text NOT NULL)")
    return database


async def notes(connection: AsyncConnection) -> list[str]:
    cursor = await connection.execute("SELECT text FROM notes")
    return [text for (text,) in await cursor.fetchall()]


async def start_at(shop: AsyncConnection, events: int) -> UUID:
    """A run that already has its first events. Nobody has it."""
    run_id = await start(shop, STARTED, NOON)
    for event in WHOLE_RUN[1:events]:
        await append(shop, run_id, 0, event, "ready")
    return run_id


async def test_the_note_and_the_event_appear_together(shop: AsyncConnection) -> None:
    run_ids = [await start(shop, STARTED, NOON) for _ in range(2)]
    told: list[tuple[int, int]] = []

    async with await another(shop) as outside:

        async def looks_around(connection: AsyncConnection, text: str) -> str:
            before = await notes(outside)
            result = await add_note(connection, text)
            assert connection.info.transaction_status == TransactionStatus.INTRANS
            assert await notes(outside) == before  # until the event is saved too
            return result

        def saved(run_id: UUID, number: int, event: Event) -> None:
            assert shop.info.transaction_status == TransactionStatus.IDLE  # it's certain now
            if isinstance(event, ActionSettled) and event.result == "Noted":
                told.append((run_ids.index(run_id), number))

        agent = new_agent(looks_around)
        while await take_a_turn(shop, PretendClock(), LEASE, lambda name: agent, saved, stop):
            pass

    assert [await history(shop, run_id) for run_id in run_ids] == [WHOLE_RUN] * 2
    assert sorted(told) == [(0, 6), (1, 6)]
    assert await notes(shop) == ["The handle is broken"] * 2
    cursor = await shop.execute("SELECT DISTINCT status FROM actions")
    assert await cursor.fetchall() == [("settled",)]


@pytest.mark.parametrize(
    ("no", "outcome"),
    [(Refused("It's too long"), "refused"), (DidNotHappen("Not today"), "did_not_happen")],
)
async def test_after_a_no_the_note_is_undone(
    shop: AsyncConnection, no: Exception, outcome: Outcome
) -> None:
    run_id = await start_at(shop, events=5)

    async def writes_then_says_no(connection: AsyncConnection, text: str) -> str:
        await add_note(connection, text)
        raise no

    assert await take_a_turn(
        shop, PretendClock(), LEASE, lambda name: new_agent(writes_then_says_no), ignore, stop
    )

    settled = ActionSettled(action_id="a2", outcome=outcome, result=str(no))
    assert await history(shop, run_id) == [*WHOLE_RUN[:5], settled]
    assert await notes(shop) == []


async def test_after_an_error_it_is_simply_done_again(shop: AsyncConnection) -> None:
    await shop.execute("ALTER TABLE notes ADD UNIQUE (text)")
    clock = PretendClock()
    run_id = await start(shop, STARTED, NOON)
    failures: list[type[Exception]] = []

    async def breaks_twice(connection: AsyncConnection, text: str) -> str:
        await add_note(connection, text)
        if not failures:
            raise TimeoutError
        if len(failures) == 1:
            await add_note(connection, text)  # Postgres refuses this one
        return "Noted"

    def failed(run_id: UUID, error: Exception) -> None:
        failures.append(type(error))

    agent = new_agent(breaks_twice)
    for expected in ([TimeoutError], [TimeoutError, UniqueViolation]):
        while await take_a_turn(shop, clock, LEASE, lambda name: agent, ignore, failed):
            pass
        assert failures == expected
        assert await history(shop, run_id) == WHOLE_RUN[:5]  # it isn't unsure, only planned
        assert await notes(shop) == []
        clock.advance(60)

    await finish(shop, clock, agent)
    assert await history(shop, run_id) == WHOLE_RUN
    assert await notes(shop) == ["The handle is broken"]


async def test_nobody_overtakes_a_slow_local_tool(shop: AsyncConnection) -> None:
    run_id = await start_at(shop, events=5)
    used: list[str] = []

    async with await another(shop) as other:

        async def takes_three_leases(connection: AsyncConnection, text: str) -> str:
            used.append(text)
            for seconds in (30, 60, 90):  # the heartbeat can't help, because its clock stands still
                assert await claim(other, after(seconds)) is None
            return await add_note(connection, text)

        agent = new_agent(takes_three_leases)
        assert await take_a_turn(shop, PretendClock(), LEASE, lambda name: agent, ignore, stop)

        assert used == ["The handle is broken"]
        assert await history(shop, run_id) == WHOLE_RUN[:6]
        assert await claim(other, NOON) is not None  # now anyone can have it


async def test_a_worker_that_lost_the_run_writes_nothing(shop: AsyncConnection) -> None:
    run_id = await start_at(shop, events=5)
    used: list[str] = []

    async def counts(connection: AsyncConnection, text: str) -> str:
        used.append(text)
        return await add_note(connection, text)

    async with await another(shop) as other:
        late = new_agent(counts)
        claimed: list[bool] = []

        def find_agent(name: str) -> Agent:
            # Between its claim and its first command, another worker takes the run.
            other.pgconn.exec_(b"UPDATE runs SET ticket = ticket + 1")
            claimed.append(True)
            return late

        assert await take_a_turn(shop, PretendClock(), LEASE, find_agent, ignore, stop)

    assert claimed == [True]
    assert used == []
    assert await history(shop, run_id) == WHOLE_RUN[:5]


@pytest.mark.parametrize("unsure", [True, False])
async def test_a_tool_that_became_local_later_stays_unsure(
    shop: AsyncConnection, unsure: bool
) -> None:
    run_id = await start_at(shop, events=5)
    sent: list[Event] = [ActionSent(action_id="a2")]  # when it still was another kind
    if unsure:
        sent.append(ActionUnsure(action_id="a2", reason="TimeoutError()"))
    for event in sent:
        await append(shop, run_id, 0, event, "ready")
    failures: list[str] = []

    while await take_a_turn(
        shop,
        PretendClock(),
        LEASE,
        lambda name: new_agent(),
        ignore,
        lambda _, error: failures.append(type(error).__name__),
    ):
        pass

    assert failures == ["StillUnsure"]
    assert await notes(shop) == []
