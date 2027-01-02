import asyncio
from datetime import datetime
from uuid import UUID, uuid4

import pytest
from psycopg import AsyncConnection

from latch.core.events import (
    ActionPlanned,
    ActionSent,
    ActionSettled,
    ActionUnsure,
    Event,
    RunFinished,
    RunStarted,
    RunStopped,
    RunWaiting,
)
from latch.core.person import NoQuestion, answer
from latch.core.state import apply, fold
from latch.store.runs import (
    LostLease,
    append,
    claim,
    decide,
    history,
    overview,
    put_back,
    renew,
    start,
)
from tests.helpers import NOON, after, another

STARTED = RunStarted(agent="support", task="My mug arrived broken")
PLANNED = ActionPlanned(action_id="a1", tool="look_up_order", arguments={"order": 1042})
SETTLED = ActionSettled(action_id="a1", outcome="happened", result="A blue mug")
FINISHED = RunFinished(answer="A new mug is on its way.")
STOPPED = RunStopped(reason="It wasn't finished")


@pytest.fixture
async def run_id(database: AsyncConnection) -> UUID:
    """A run that has just started."""
    return await start(database, STARTED, NOON)


async def saved(database: AsyncConnection) -> list[tuple[str, int, str]]:
    """The run's status and next number, once for each of its events."""
    cursor = await database.execute(
        "SELECT status, next_seq, type FROM runs LEFT JOIN events ON run_id = id ORDER BY seq"
    )
    return await cursor.fetchall()


async def test_starts_with_one_event(database: AsyncConnection) -> None:
    await start(database, STARTED, NOON)

    assert await saved(database) == [("ready", 2, "run_started")]


async def test_saves_the_event_and_the_status(database: AsyncConnection, run_id: UUID) -> None:
    assert await append(database, run_id, 0, PLANNED, "ready") == 2
    assert await append(database, run_id, 0, FINISHED, "done") == 3

    assert await saved(database) == [
        ("done", 4, "run_started"),
        ("done", 4, "action_planned"),
        ("done", 4, "run_finished"),
    ]


async def test_leaves_other_runs_alone(database: AsyncConnection, run_id: UUID) -> None:
    other = await start(database, STARTED, NOON)
    await append(database, run_id, 0, FINISHED, "done")

    cursor = await database.execute("SELECT status, next_seq FROM runs WHERE id = %s", [other])
    assert await cursor.fetchone() == ("ready", 2)


async def test_many_writers_never_share_a_number(database: AsyncConnection, run_id: UUID) -> None:
    async def write() -> int:
        async with await another(database) as mine:
            return await append(mine, run_id, 0, STARTED, "ready")

    numbers = await asyncio.gather(*(write() for _ in range(10)))

    assert sorted(numbers) == list(range(2, 12))


async def test_needs_a_run(database: AsyncConnection) -> None:
    with pytest.raises(LostLease):
        await append(database, uuid4(), 0, PLANNED, "ready")


@pytest.mark.parametrize("odd", ["\x00", "\ud83d"], ids=["zero", "half an emoji"])
async def test_a_result_with_an_odd_character_can_be_saved(
    database: AsyncConnection, run_id: UUID, odd: str
) -> None:
    settled = ActionSettled(action_id="a1", outcome="happened", result=f"a{odd}b")
    await append(database, run_id, 0, PLANNED, "ready")
    await append(database, run_id, 0, settled, "ready")

    cursor = await database.execute("SELECT data ->> 'result' FROM events WHERE seq = 3")
    assert await cursor.fetchone() == ("a�b",)


def crash(event: Event) -> str:
    raise RuntimeError(f"Crashed before {event.type} was saved")


async def test_a_crash_between_the_two_saves_leaves_neither(
    database: AsyncConnection, run_id: UUID, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("latch.store.runs.to_json", crash)

    with pytest.raises(RuntimeError):
        await append(database, run_id, 0, FINISHED, "done")

    assert await saved(database) == [("ready", 2, "run_started")]


async def test_a_crash_while_starting_leaves_no_run(
    database: AsyncConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("latch.store.runs.to_json", crash)

    with pytest.raises(RuntimeError):
        await start(database, STARTED, NOON)

    assert await saved(database) == []


async def test_history_gives_the_events_back_in_order(
    database: AsyncConnection, run_id: UUID
) -> None:
    await append(database, await start(database, STARTED, NOON), 0, FINISHED, "done")  # another run
    await append(database, run_id, 0, PLANNED, "ready")
    await append(database, run_id, 0, SETTLED, "ready")
    await append(database, run_id, 0, FINISHED, "done")
    # Postgres may return rows in any order. This makes it start with event 2.
    await database.execute("UPDATE events SET at = now() WHERE seq = 1")
    await database.execute("SET enable_indexscan = off")
    await database.execute("SET enable_bitmapscan = off")

    assert await history(database, run_id) == [STARTED, PLANNED, SETTLED, FINISHED]


async def test_history_needs_a_run(database: AsyncConnection) -> None:
    with pytest.raises(LookupError):
        await history(database, uuid4())


async def test_a_new_worker_knows_what_the_old_one_knew(
    database: AsyncConnection, run_id: UUID
) -> None:
    known = fold([STARTED])

    for event in (PLANNED, SETTLED, FINISHED):
        known = apply(known, event)
        await append(database, run_id, 0, event, known.status)

        assert fold(await history(database, run_id)) == known
        assert (await saved(database))[0][0] == known.status


async def test_claims_the_run_that_has_waited_longest(database: AsyncConnection) -> None:
    first = await start(database, STARTED, after(0))
    second = await start(database, RunStarted(agent="refunds", task="I paid twice"), after(1))
    # Postgres may return rows in any order. This makes it start with the second run.
    await database.execute("UPDATE runs SET agent = agent WHERE id = %s", [first])

    assert await claim(database, after(2)) == (first, "support", 1)
    await put_back(database, first, 1, after(3))
    assert await claim(database, after(4)) == (second, "refunds", 1)
    assert await claim(database, after(4)) == (first, "support", 2)
    assert await claim(database, after(4)) is None

    await put_back(database, second, 1, after(5))
    assert await claim(database, after(6)) == (second, "refunds", 2)
    assert await claim(database, after(6)) is None  # the first one is still borrowed


async def test_a_claim_ends_after_30_seconds(database: AsyncConnection) -> None:
    run_id = await start(database, STARTED, NOON)

    assert await claim(database, NOON) == (run_id, "support", 1)
    assert await claim(database, after(29.9)) is None
    assert await claim(database, after(30)) == (run_id, "support", 2)


async def test_renews_only_its_own_run(database: AsyncConnection) -> None:
    first = await start(database, STARTED, after(0))
    second = await start(database, STARTED, after(1))
    assert await claim(database, after(2)) == (first, "support", 1)
    assert await claim(database, after(2)) == (second, "support", 1)

    await renew(database, first, 1, after(20))

    assert await claim(database, after(49.9)) == (second, "support", 2)
    assert await claim(database, after(49.9)) is None
    assert await claim(database, after(50)) == (first, "support", 2)


async def who_has_it(database: AsyncConnection, run_id: UUID) -> tuple[str | None, datetime | None]:
    """The worker that has the run, and when it last said that it's still there."""
    cursor = await database.execute("SELECT worker, heard_at FROM runs WHERE id = %s", [run_id])
    [row] = await cursor.fetchall()
    return row


async def test_the_run_knows_who_has_it(database: AsyncConnection, run_id: UUID) -> None:
    assert await who_has_it(database, run_id) == (None, None)

    await claim(database, NOON, worker="Ann")
    assert await who_has_it(database, run_id) == ("Ann", NOON)
    await renew(database, run_id, 1, after(10))
    assert await who_has_it(database, run_id) == ("Ann", after(10))

    await claim(database, after(40), worker="Bob")  # Ann hasn't said anything for 30 seconds
    assert await who_has_it(database, run_id) == ("Bob", after(40))
    await put_back(database, run_id, 1, after(41))  # Ann is late, so this does nothing
    assert await who_has_it(database, run_id) == ("Bob", after(40))

    await put_back(database, run_id, 2, after(42))
    assert await who_has_it(database, run_id) == (None, None)


async def test_cannot_save_to_a_run_that_another_worker_has(
    database: AsyncConnection, run_id: UUID
) -> None:
    await claim(database, NOON)
    assert await claim(database, after(40)) == (run_id, "support", 2)

    with pytest.raises(LostLease):
        await append(database, run_id, 1, FINISHED, "done")
    assert await saved(database) == [("ready", 2, "run_started")]

    assert await append(database, run_id, 2, PLANNED, "ready") == 2


async def test_cannot_renew_a_run_that_another_worker_has(
    database: AsyncConnection, run_id: UUID
) -> None:
    await claim(database, NOON)
    await renew(database, run_id, 1, after(40))  # late, but nobody else wanted the run

    assert await claim(database, after(80)) == (run_id, "support", 2)
    with pytest.raises(LostLease):
        await renew(database, run_id, 1, after(81))
    await renew(database, run_id, 2, after(81))


async def test_cannot_put_back_a_run_that_another_worker_has(
    database: AsyncConnection, run_id: UUID
) -> None:
    await claim(database, NOON)
    assert await claim(database, after(40)) == (run_id, "support", 2)

    await put_back(database, run_id, 1, after(41))

    assert await claim(database, after(41)) is None


async def test_never_claims_a_run_that_has_ended_or_is_asleep(database: AsyncConnection) -> None:
    done = await start(database, STARTED, NOON)
    await append(database, done, 0, FINISHED, "done")
    stopped = await start(database, STARTED, NOON)
    await append(database, stopped, 0, STOPPED, "stopped")
    asleep = await start(database, STARTED, after(60))

    assert await claim(database, after(59.9)) is None
    assert await claim(database, after(60)) == (asleep, "support", 1)
    assert await claim(database, after(60)) is None


async def test_many_workers_never_get_the_same_run(database: AsyncConnection) -> None:
    runs = {await start(database, STARTED, NOON) for _ in range(20)}
    everyone = asyncio.Barrier(25)

    async def ask() -> UUID | None:
        async with await another(database) as mine:
            await everyone.wait()  # so that they all ask at the same moment
            found = await claim(mine, NOON)
            return found[0] if found else None

    found = await asyncio.gather(*(ask() for _ in range(25)))

    assert found.count(None) == 5
    assert set(found) - {None} == runs


async def test_nobody_waits_for_a_slow_worker(database: AsyncConnection, run_id: UUID) -> None:
    other = await start(database, STARTED, NOON)

    async with await another(database) as slow, slow.transaction():
        assert await claim(slow, NOON) == (run_id, "support", 1)  # it isn't finished with that yet

        async with asyncio.timeout(2):
            assert await claim(database, NOON) == (other, "support", 1)


EMAIL = ActionPlanned(action_id="a1", tool="send_email", arguments={})
WAITING: list[Event] = [
    EMAIL,
    ActionSent(action_id="a1"),
    ActionUnsure(action_id="a1", reason="TimeoutError()"),
    RunWaiting(reason="Nobody knows if send_email happened"),
]


async def waiting_run(database: AsyncConnection) -> tuple[UUID, int]:
    """Its worker has just saved that it's waiting, and still has it. Returns the ticket too."""
    run_id = await start(database, STARTED, NOON)
    claimed = await claim(database, NOON)
    assert claimed is not None
    state = fold([STARTED])
    for event in WAITING:
        state = apply(state, event)
        await append(database, run_id, claimed[2], event, state.status)
    return run_id, claimed[2]


async def test_claims_only_runs_of_these_agents(database: AsyncConnection) -> None:
    for number, agent in enumerate(("refunds", "support", "emails")):
        started = RunStarted(agent=agent, task="Help")
        await start(database, started, after(number))
    assert await claim(database, after(9), agents=[]) is None
    assert await claim(database, after(9), agents=["support, emails", "Support"]) is None

    async def names(*agents: str) -> list[str]:
        found: list[str] = []
        while claimed := await claim(database, after(9), agents=agents):
            found.append(claimed[1])
        return found

    assert await names("emails", "support", "nobody") == ["support", "emails"]  # the oldest first
    assert await names("refunds") == ["refunds"]


async def test_only_the_first_person_counts(database: AsyncConnection) -> None:
    other, _ = await waiting_run(database)
    run_id, _ = await waiting_run(database)
    everyone = asyncio.Barrier(6)

    async def person(number: int) -> int | str:
        async with await another(database) as mine:
            await everyone.wait()  # so that they all begin at the same moment
            try:
                await decide(mine, run_id, NOON, lambda state: answer(state, "a1", number % 2 == 0))
            except NoQuestion as error:
                return str(error)
            return number

    first, *late = sorted(await asyncio.gather(*(person(n) for n in range(6))), key=str)
    assert isinstance(first, int)
    assert late == ["Nobody has to find out anything for this run. It's ready."] * 5
    decided = answer(fold([STARTED, *WAITING]), "a1", first % 2 == 0)
    assert await history(database, run_id) == [STARTED, *WAITING, *decided]
    assert await history(database, other) == [STARTED, *WAITING]


async def test_after_an_answer_the_run_is_ready_at_once(database: AsyncConnection) -> None:
    run_id, ticket = await waiting_run(database)
    saved = await decide(database, run_id, after(1), lambda state: answer(state, "a1", True), "Ann")
    decided, settled = answer(fold([STARTED, *WAITING]), "a1", True)
    assert saved == [(6, decided.model_copy(update={"by": "Ann"})), (7, settled)]
    assert (await history(database, run_id))[5:] == [event for _, event in saved]

    await put_back(database, run_id, ticket, after(20))  # its old worker is a bit slow
    with pytest.raises(LostLease):
        await append(database, run_id, ticket, WAITING[-1], "waiting")
    assert await claim(database, after(0.9)) is None
    assert await claim(database, after(1)) == (run_id, "support", ticket + 2)


async def test_each_event_says_which_worker_saved_it(database: AsyncConnection) -> None:
    run_id = await start(database, STARTED, NOON)
    await claim(database, NOON, worker="Ann")
    for event in WAITING[:2]:
        await append(database, run_id, 1, event, "ready")
    await claim(database, after(40), worker="Bob")
    with pytest.raises(LostLease):  # Ann wakes up
        await append(database, run_id, 1, WAITING[2], "ready")
    await append(database, run_id, 2, WAITING[2], "ready")
    await append(database, run_id, 2, WAITING[3], "waiting")

    # Bob hasn't put it back yet, but what the person decides isn't his work.
    await decide(database, run_id, after(50), lambda state: answer(state, "a1", True))

    cursor = await database.execute("SELECT type, worker FROM events ORDER BY seq")
    assert await cursor.fetchall() == [
        ("run_started", None),
        ("action_planned", "Ann"),
        ("action_sent", "Ann"),
        ("action_unsure", "Bob"),
        ("run_waiting", "Bob"),
        ("person_decided", None),
        ("action_settled", None),
    ]
    assert await who_has_it(database, run_id) == (None, None)


async def test_a_wrong_answer_changes_nothing(database: AsyncConnection, run_id: UUID) -> None:
    claimed = await claim(database, NOON)
    assert claimed is not None
    with pytest.raises(NoQuestion):
        await decide(database, run_id, after(99), lambda state: answer(state, "a1", True))
    with pytest.raises(LookupError, match="There is no run"):
        await decide(database, uuid4(), NOON, lambda state: answer(state, "a1", True))

    await renew(database, run_id, claimed[2], NOON)  # the worker still has the run
    assert await overview(database, NOON) == [(run_id, "support", 1, "borrowed")]


async def test_the_overview_says_where_each_run_is(database: AsyncConnection) -> None:
    left_behind = await start(database, STARTED, NOON)
    await claim(database, NOON)  # by a worker that dies

    # A run that has ended is still borrowed for a moment, until its worker puts it back.
    done = await start(database, STARTED, NOON)
    await claim(database, after(20))
    await append(database, done, 1, FINISHED, "done")
    stopped = await start(database, STARTED, NOON)
    await claim(database, after(20))
    await append(database, stopped, 1, STOPPED, "stopped")

    borrowed = await start(database, STARTED, NOON)
    await claim(database, after(20))
    refund = await start(database, RunStarted(agent="refunds", task="I paid twice"), NOON)
    asleep = await start(database, STARTED, after(60))
    # Postgres may return rows in any order. This makes the oldest run the last one.
    await database.execute("UPDATE runs SET agent = agent WHERE id = %s", [left_behind])
    await database.execute("UPDATE events SET at = at WHERE run_id = %s", [left_behind])

    assert await overview(database, after(45)) == [
        (left_behind, "support", 1, "ready"),
        (done, "support", 2, "done"),
        (stopped, "support", 2, "stopped"),
        (borrowed, "support", 1, "borrowed"),
        (refund, "refunds", 1, "ready"),
        (asleep, "support", 1, "asleep"),
    ]
    later = await overview(database, after(60))
    places = [place for *_, place in later]
    assert places == ["ready", "done", "stopped", "ready", "ready", "ready"]
