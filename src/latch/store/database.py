"""Where Postgres is, and how to connect to it."""

import os

from psycopg import AsyncConnection

# The Postgres from compose.yaml.
LOCAL = "postgresql://latch:latch@127.0.0.1:5432/latch"


async def connect() -> AsyncConnection:
    """Each command is saved right away, unless it's inside a `connection.transaction()`."""
    address = os.environ.get("LATCH_DATABASE_URL") or LOCAL
    return await AsyncConnection.connect(address, autocommit=True)
