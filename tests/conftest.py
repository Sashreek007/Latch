"""What a test can ask for. pytest finds this file by its name."""

from collections.abc import AsyncIterator
from uuid import uuid4

import pytest
from psycopg import AsyncConnection
from psycopg.rows import TupleRow
from psycopg.sql import SQL, Identifier

from latch.store.check import check
from latch.store.database import LOCAL
from latch.store.migrate import migrate


@pytest.fixture
async def connection() -> AsyncIterator[AsyncConnection]:
    """A connection to a new, empty database, which is deleted after the test."""
    name = f"test_{uuid4().hex}"
    async with await AsyncConnection.connect(LOCAL, autocommit=True) as server:
        await server.execute(SQL("CREATE DATABASE {}").format(Identifier(name)))
        async with await AsyncConnection.connect(LOCAL, dbname=name, autocommit=True) as connection:
            yield connection
        await server.execute(SQL("DROP DATABASE {} WITH (FORCE)").format(Identifier(name)))


@pytest.fixture
async def database(
    connection: AsyncConnection, request: pytest.FixtureRequest
) -> AsyncIterator[AsyncConnection]:
    """The same connection, but the database has Latch's tables.

    After the test, each run's tables have to fit its events, unless the test is marked with
    `tables_by_hand`.
    """
    await migrate(connection)
    yield connection
    if request.node.get_closest_marker("tables_by_hand"):  # pyright: ignore[reportUnknownMemberType]
        return
    cursor = await connection.execute("SELECT id FROM runs")
    for (run_id,) in await cursor.fetchall():
        assert await check(connection, run_id) == []
    assert await spending_differs(connection) == []


async def spending_differs(connection: AsyncConnection) -> list[TupleRow]:
    """The view counts the money from the events, and the table step by step. Both have to agree."""
    cursor = await connection.execute(
        "SELECT run_id, name, spent, held, counted, still_held FROM budgets"
        " CROSS JOIN LATERAL ("
        "  SELECT coalesce(sum(cost), 0) AS counted,"
        "  coalesce(sum(amount) FILTER (WHERE cost IS NULL), 0) AS still_held"
        "  FROM spending WHERE spending.run_id = budgets.run_id AND budget = name"
        " ) AS view"
        " WHERE run_id IS NOT NULL AND (spent <> counted OR held <> still_held)"
    )
    return await cursor.fetchall()
