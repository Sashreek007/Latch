"""Where Postgres is, and how to connect to it."""

import asyncio
import os
from datetime import timedelta

from psycopg import AsyncConnection, OperationalError

from latch.store.runs import LEASE

# The Postgres from compose.yaml.
LOCAL = "postgresql://latch:latch@127.0.0.1:5432/latch"


async def connect(lease: timedelta = LEASE) -> AsyncConnection:
    """Each command is saved right away, unless it's inside a `connection.transaction()`.

    A transaction locks the run. If we freeze in the middle of one, Postgres undoes it after the
    length of a lease and hangs up, so that another worker can have the run.
    """
    address = os.environ.get("LATCH_DATABASE_URL") or LOCAL
    silence = f"{lease.total_seconds() * 1000:.0f}"  # milliseconds
    options = f"-c idle_in_transaction_session_timeout={silence}"
    return await AsyncConnection.connect(address, autocommit=True, options=options)


async def connect_again(lease: timedelta) -> AsyncConnection:
    """Tries once a second, until Postgres is back."""
    while True:
        await asyncio.sleep(1)
        try:
            return await connect(lease)
        except OperationalError:
            pass
