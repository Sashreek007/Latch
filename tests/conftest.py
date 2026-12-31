"""What a test can ask for. pytest finds this file by its name."""

from collections.abc import AsyncIterator
from pathlib import Path
from uuid import uuid4

import pytest
from psycopg import AsyncConnection
from psycopg.sql import SQL, Identifier

# The database from compose.yaml.
SERVER = "postgresql://latch:latch@127.0.0.1:5432/latch"
TABLES = Path(__file__).parents[1] / "src/latch/store/migrations/001_runs_and_events.sql"


@pytest.fixture
async def connection() -> AsyncIterator[AsyncConnection]:
    """A connection to a new, empty database, which is deleted after the test."""
    name = f"test_{uuid4().hex}"
    async with await AsyncConnection.connect(SERVER, autocommit=True) as server:
        await server.execute(SQL("CREATE DATABASE {}").format(Identifier(name)))
        async with await AsyncConnection.connect(SERVER, dbname=name) as connection:
            yield connection
        await server.execute(SQL("DROP DATABASE {} WITH (FORCE)").format(Identifier(name)))


@pytest.fixture
async def database(connection: AsyncConnection) -> AsyncConnection:
    """The same connection, but the database has Latch's tables."""
    await connection.execute(TABLES.read_bytes())
    return connection
