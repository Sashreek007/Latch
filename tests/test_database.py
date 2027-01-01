from datetime import timedelta

import pytest
from psycopg import AsyncConnection, OperationalError

from latch.store.database import connect_again


async def test_saves_a_row_and_reads_it_back(connection: AsyncConnection) -> None:
    await connection.execute("CREATE TABLE items (name text)")
    await connection.execute("INSERT INTO items (name) VALUES (%s)", ["mug"])

    cursor = await connection.execute("SELECT name FROM items")

    assert await cursor.fetchone() == ("mug",)


async def test_tries_every_second_until_postgres_is_back(
    connection: AsyncConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    happened: list[object] = []

    async def sleep(seconds: float) -> None:
        happened.append(seconds)

    async def fails_twice(lease: timedelta) -> AsyncConnection:
        happened.append(lease)
        if len(happened) < 6:
            raise OperationalError("It's still starting")
        return connection

    monkeypatch.setattr("latch.store.database.asyncio.sleep", sleep)
    monkeypatch.setattr("latch.store.database.connect", fails_twice)
    lease = timedelta(seconds=7)

    assert await connect_again(lease) is connection
    assert happened == [1, lease, 1, lease, 1, lease]
