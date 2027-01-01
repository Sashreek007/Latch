"""Small things that more than one test file needs."""

from psycopg import AsyncConnection

from latch.store.database import LOCAL


async def another(database: AsyncConnection) -> AsyncConnection:
    """One more connection to the same database, like another worker has."""
    return await AsyncConnection.connect(LOCAL, dbname=database.info.dbname, autocommit=True)
