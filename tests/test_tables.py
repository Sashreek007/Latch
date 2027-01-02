from uuid import UUID, uuid4

import pytest
from psycopg import AsyncConnection
from psycopg.errors import ForeignKeyViolation, NotNullViolation, UniqueViolation

from latch.core.events import Event, RunFinished, RunStarted, from_json, to_json

pytestmark = pytest.mark.tables_by_hand

STARTED = RunStarted(agent="support", task="My mug arrived broken")
FINISHED = RunFinished(answer="A new mug is on its way.")


async def add_run(database: AsyncConnection) -> UUID:
    run_id = uuid4()
    await database.execute(
        "INSERT INTO runs (id, agent, status) VALUES (%s, 'support', 'ready')", [run_id]
    )
    return run_id


async def add_event(database: AsyncConnection, run_id: UUID, seq: int, event: Event) -> None:
    await database.execute(
        "INSERT INTO events (run_id, seq, data) VALUES (%s, %s, %s)", [run_id, seq, to_json(event)]
    )


async def test_events_come_back_the_same(database: AsyncConnection) -> None:
    run_id = await add_run(database)
    await add_event(database, run_id, 1, STARTED)
    await add_event(database, run_id, 2, FINISHED)

    cursor = await database.execute("SELECT type, data::text FROM events ORDER BY seq")
    rows = await cursor.fetchall()

    assert [kind for kind, _ in rows] == ["run_started", "run_finished"]
    assert [from_json(text) for _, text in rows] == [STARTED, FINISHED]


async def test_two_runs_can_both_have_an_event_1(database: AsyncConnection) -> None:
    await add_event(database, await add_run(database), 1, STARTED)
    await add_event(database, await add_run(database), 1, STARTED)


async def test_one_run_cannot_have_two_events_with_the_same_number(
    database: AsyncConnection,
) -> None:
    run_id = await add_run(database)
    await add_event(database, run_id, 1, STARTED)

    with pytest.raises(UniqueViolation):
        await add_event(database, run_id, 1, FINISHED)


async def test_an_event_needs_a_run(database: AsyncConnection) -> None:
    with pytest.raises(ForeignKeyViolation):
        await add_event(database, uuid4(), 1, STARTED)


async def test_an_event_needs_a_type(database: AsyncConnection) -> None:
    run_id = await add_run(database)

    with pytest.raises(NotNullViolation):
        await database.execute(
            "INSERT INTO events (run_id, seq, data) VALUES (%s, 1, '{}')", [run_id]
        )
