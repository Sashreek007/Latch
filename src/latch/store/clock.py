"""The time is handed in from outside, so that a test can move it forward."""

from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

from psycopg import AsyncConnection


class Clock(Protocol):
    """Anything that can say what time it is."""

    async def now(self) -> datetime: ...


@dataclass(frozen=True)
class PostgresClock:
    """Asks Postgres, so that workers on different computers agree on the time."""

    connection: AsyncConnection

    async def now(self) -> datetime:
        cursor = await self.connection.execute("SELECT now()")
        [(now,)] = await cursor.fetchall()
        return now
