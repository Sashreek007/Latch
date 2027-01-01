"""What a test can ask for. pytest finds this file by its name."""

from collections.abc import AsyncIterator
from uuid import uuid4

import pytest
from psycopg import AsyncConnection
from psycopg.sql import SQL, Identifier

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
async def database(connection: AsyncConnection) -> AsyncConnection:
    """The same connection, but the database has Latch's tables."""
    await migrate(connection)
    return connection
