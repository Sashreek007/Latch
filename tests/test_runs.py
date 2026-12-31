import asyncio
from uuid import UUID, uuid4

import pytest
from psycopg import AsyncConnection
from psycopg.errors import UntranslatableCharacter

from latch.core.events import ActionPlanned, ActionSettled, RunFinished, RunStarted
from latch.store.database import LOCAL
from latch.store.runs import append

STARTED = RunStarted(agent="support", task="My mug arrived broken")


@pytest.fixture
async def run_id(database: AsyncConnection) -> UUID:
    """A run without any events."""
    run_id = uuid4()
    await database.execute(
        "INSERT INTO runs (id, agent, status) VALUES (%s, 'support', 'ready')", [run_id]
    )
    return run_id


async def test_numbers_the_events(database: AsyncConnection, run_id: UUID) -> None:
    assert await append(database, run_id, STARTED) == 1
    assert await append(database, run_id, RunFinished(answer="Done.")) == 2


async def test_many_writers_never_share_a_number(database: AsyncConnection, run_id: UUID) -> None:
    async def write(answer: str) -> int:
        name = database.info.dbname
        async with await AsyncConnection.connect(LOCAL, dbname=name, autocommit=True) as mine:
            return await append(mine, run_id, RunFinished(answer=answer))

    numbers = await asyncio.gather(*(write(f"Writer {n}") for n in range(10)))

    assert sorted(numbers) == list(range(1, 11))


async def test_needs_a_run(database: AsyncConnection) -> None:
    with pytest.raises(LookupError):
        await append(database, uuid4(), STARTED)


@pytest.mark.parametrize("odd", ["\x00", "\ud83d"], ids=["zero", "half an emoji"])
async def test_a_result_with_an_odd_character_can_be_saved(
    database: AsyncConnection, run_id: UUID, odd: str
) -> None:
    await append(
        database, run_id, ActionSettled(action_id="a1", outcome="happened", result=f"a{odd}b")
    )

    cursor = await database.execute("SELECT data ->> 'result' FROM events")
    assert await cursor.fetchone() == ("a�b",)


async def test_a_refused_event_does_not_use_up_a_number(
    database: AsyncConnection, run_id: UUID
) -> None:
    odd = ActionPlanned(action_id="a1", tool="write", arguments={"text": "\x00"})

    with pytest.raises(UntranslatableCharacter):
        await append(database, run_id, odd)

    assert await append(database, run_id, STARTED) == 1
