from datetime import timedelta

from psycopg import AsyncConnection

from latch.store.clock import PostgresClock


async def test_gives_the_time_of_postgres(connection: AsyncConnection) -> None:
    clock = PostgresClock(connection)

    first = await clock.now()
    cursor = await connection.execute("SELECT now(), pg_sleep(0.01)")
    row = await cursor.fetchone()
    last = await clock.now()

    assert row is not None
    assert first < row[0] < last < first + timedelta(seconds=5)
