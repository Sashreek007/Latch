"""The time is handed in from outside, so that a test can move it forward."""

import asyncio
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

from psycopg import AsyncConnection


class Clock(Protocol):
    """Anything that can say what time it is, and wait."""

    async def now(self) -> datetime: ...

    async def sleep(self, seconds: float) -> None: ...


@dataclass(frozen=True)
class PostgresClock:
    """Asks Postgres, so that workers on different computers agree on the time."""

    connection: AsyncConnection

    async def now(self) -> datetime:
        cursor = await self.connection.execute("SELECT now()")
        [(now,)] = await cursor.fetchall()
        return now

    async def sleep(self, seconds: float) -> None:
        await asyncio.sleep(seconds)
