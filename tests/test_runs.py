import asyncio
from datetime import timedelta
from typing import LiteralString
from uuid import UUID, uuid4

import pytest
from psycopg import AsyncConnection

from latch.core.events import ActionPlanned, ActionSettled, Event, RunFinished, RunStarted
from latch.core.state import apply, fold
from latch.store.runs import append, claim, history, overview, put_back, start
from tests.helpers import another

STARTED = RunStarted(agent="support", task="My mug arrived broken")
PLANNED = ActionPlanned(action_id="a1", tool="look_up_order", arguments={"order": 1042})
SETTLED = ActionSettled(action_id="a1", outcome="happened", result="A blue mug")
FINISHED = RunFinished(answer="A new mug is on its way.")


@pytest.fixture
async def run_id(database: AsyncConnection) -> UUID:
    """A run that has just started."""
    return await start(database, STARTED)


async def saved(database: AsyncConnection) -> list[tuple[str, int, str]]:
    """The run's status and next number, once for each of its events."""
    cursor = await database.execute(
        "SELECT status, next_seq, type FROM runs LEFT JOIN events ON run_id = id ORDER BY seq"
    )
    return await cursor.fetchall()


async def test_starts_with_one_event(database: AsyncConnection) -> None:
    await start(database, STARTED)

    assert await saved(database) == [("ready", 2, "run_started")]


async def test_saves_the_event_and_the_status(database: AsyncConnection, run_id: UUID) -> None:
    assert await append(database, run_id, PLANNED, "ready") == 2
    assert await append(database, run_id, FINISHED, "done") == 3

    assert await saved(database) == [
        ("done", 4, "run_started"),
        ("done", 4, "action_planned"),
        ("done", 4, "run_finished"),
    ]


async def test_leaves_other_runs_alone(database: AsyncConnection, run_id: UUID) -> None:
    other = await start(database, STARTED)
    await append(database, run_id, FINISHED, "done")

    cursor = await database.execute("SELECT status, next_seq FROM runs WHERE id = %s", [other])
    assert await cursor.fetchone() == ("ready", 2)


async def test_many_writers_never_share_a_number(database: AsyncConnection, run_id: UUID) -> None:
    async def write() -> int:
        async with await another(database) as mine:
            return await append(mine, run_id, PLANNED, "ready")

    numbers = await asyncio.gather(*(write() for _ in range(10)))

    assert sorted(numbers) == list(range(2, 12))


async def test_needs_a_run(database: AsyncConnection) -> None:
    with pytest.raises(LookupError):
        await append(database, uuid4(), PLANNED, "ready")


@pytest.mark.parametrize("odd", ["\x00", "\ud83d"], ids=["zero", "half an emoji"])
async def test_a_result_with_an_odd_character_can_be_saved(
    database: AsyncConnection, run_id: UUID, odd: str
) -> None:
    settled = ActionSettled(action_id="a1", outcome="happened", result=f"a{odd}b")
    await append(database, run_id, settled, "ready")

    cursor = await database.execute("SELECT data ->> 'result' FROM events WHERE seq = 2")
    assert await cursor.fetchone() == ("a�b",)


def crash(event: Event) -> str:
    raise RuntimeError(f"Crashed before {event.type} was saved")


async def test_a_crash_between_the_two_saves_leaves_neither(
    database: AsyncConnection, run_id: UUID, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("latch.store.runs.to_json", crash)

    with pytest.raises(RuntimeError):
        await append(database, run_id, FINISHED, "done")

    assert await saved(database) == [("ready", 2, "run_started")]


async def test_a_crash_while_starting_leaves_no_run(
    database: AsyncConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("latch.store.runs.to_json", crash)

    with pytest.raises(RuntimeError):
        await start(database, STARTED)

    assert await saved(database) == []


async def test_history_gives_the_events_back_in_order(
    database: AsyncConnection, run_id: UUID
) -> None:
    await append(database, await start(database, STARTED), FINISHED, "done")  # another run
    await append(database, run_id, PLANNED, "ready")
    await append(database, run_id, SETTLED, "ready")
    await append(database, run_id, FINISHED, "done")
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
        await append(database, run_id, event, known.status)

        assert fold(await history(database, run_id)) == known
        assert (await saved(database))[0][0] == known.status


async def test_claims_the_run_that_has_waited_longest(database: AsyncConnection) -> None:
    first = await start(database, STARTED)
    second = await start(database, RunStarted(agent="refunds", task="I paid twice"))
    # Postgres may return rows in any order. This makes it start with the second run.
    await database.execute("UPDATE runs SET agent = agent WHERE id = %s", [first])

    assert await claim(database) == (first, "support")
    await put_back(database, first)
    assert await claim(database) == (second, "refunds")
    assert await claim(database) == (first, "support")
    assert await claim(database) is None

    await put_back(database, second)
    assert await claim(database) == (second, "refunds")
    assert await claim(database) is None  # the first one is still borrowed


async def test_claims_only_a_run_that_is_ready(database: AsyncConnection) -> None:
    async def add(change: LiteralString) -> UUID:
        run_id = await start(database, STARTED)
        await database.execute(f"UPDATE runs SET {change} WHERE id = %s", [run_id])
        return run_id

    await add("status = 'done'")
    await add("wake_at = now() + interval '1 minute'")
    await add("lease_ends_at = now() + interval '1 minute'")
    left_behind = await add("lease_ends_at = now() - interval '1 second'")

    assert await claim(database) == (left_behind, "support")
    assert await claim(database) is None


async def test_a_claim_is_for_30_seconds(database: AsyncConnection, run_id: UUID) -> None:
    other = await start(database, STARTED)
    await claim(database)

    cursor = await database.execute(
        "SELECT id, lease_ends_at - now() FROM runs ORDER BY lease_ends_at NULLS LAST"
    )
    (claimed, left), not_claimed = await cursor.fetchall()

    assert claimed == run_id
    assert timedelta(seconds=25) < left <= timedelta(seconds=30)
    assert not_claimed == (other, None)


async def test_many_workers_never_get_the_same_run(database: AsyncConnection) -> None:
    runs = {await start(database, STARTED) for _ in range(20)}
    everyone = asyncio.Barrier(25)

    async def ask() -> UUID | None:
        async with await another(database) as mine:
            await everyone.wait()  # so that they all ask at the same moment
            found = await claim(mine)
            return found[0] if found else None

    found = await asyncio.gather(*(ask() for _ in range(25)))

    assert found.count(None) == 5
    assert set(found) - {None} == runs


async def test_nobody_waits_for_a_slow_worker(database: AsyncConnection, run_id: UUID) -> None:
    other = await start(database, STARTED)

    async with await another(database) as slow, slow.transaction():
        assert await claim(slow) == (run_id, "support")  # and it isn't finished with that yet

        async with asyncio.timeout(2):
            assert await claim(database) == (other, "support")


async def test_the_overview_says_where_each_run_is(database: AsyncConnection) -> None:
    done, borrowed, asleep, left_behind, ready = [await start(database, STARTED) for _ in range(5)]
    refund = await start(database, RunStarted(agent="refunds", task="I paid twice"))

    async def change(run_id: UUID, what: LiteralString) -> None:
        await database.execute(f"UPDATE runs SET {what} WHERE id = %s", [run_id])

    # A run that's done is still borrowed for a moment, until its worker puts it back.
    await change(done, "lease_ends_at = now() + interval '1 minute'")
    await append(database, done, FINISHED, "done")
    await change(borrowed, "lease_ends_at = now() + interval '1 minute'")
    await change(asleep, "wake_at = now() + interval '1 minute'")
    await change(left_behind, "lease_ends_at = now() - interval '1 second'")
    # Postgres may return rows in any order. This makes the oldest event the last one.
    await database.execute("UPDATE events SET at = at WHERE run_id = %s", [done])

    assert await overview(database) == [
        (done, "support", 2, "done"),
        (borrowed, "support", 1, "borrowed"),
        (asleep, "support", 1, "asleep"),
        (left_behind, "support", 1, "ready"),
        (ready, "support", 1, "ready"),
        (refund, "refunds", 1, "ready"),
    ]
