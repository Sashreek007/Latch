"""Where Postgres is, and how to connect to it."""

import os

from psycopg import AsyncConnection

# The Postgres from compose.yaml.
LOCAL = "postgresql://latch:latch@127.0.0.1:5432/latch"


async def connect() -> AsyncConnection:
    return await AsyncConnection.connect(os.environ.get("LATCH_DATABASE_URL") or LOCAL)
