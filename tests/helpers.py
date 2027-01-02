"""Small things that more than one test file needs."""

import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from psycopg import AsyncConnection

from latch.store.database import LOCAL

NOON = datetime(2030, 1, 1, 12, tzinfo=UTC)

TASK = "Where is order 1042?"
# What `latch show` prints for a run of the mug shop's agent that is done.
LINES = """\
  1  run_started     'Where is order 1042?'
  2  action_planned  model {}
  3  action_sent
  4  action_settled  happened: '{"type":"use_tool","tool":"look_up_order","arguments":{"order":1042}}'
  5  action_planned  look_up_order {'order': 1042}
  6  action_sent
  7  action_settled  happened: 'One blue mug, delivered'
  8  action_planned  model {}
  9  action_sent
 10  action_settled  happened: '{"type":"answer","text":"Order 1042 is one blue mug, and it was delivered."}'
 11  run_finished    'Order 1042 is one blue mug, and it was delivered.'
""".splitlines()  # noqa: E501


def after(seconds: float) -> datetime:
    """This many seconds after noon."""
    return NOON + timedelta(seconds=seconds)


@dataclass
class PretendClock:
    """It stands still until a test moves it."""

    time: datetime = NOON
    sleeping: int = 0  # how many are waiting for a later time

    async def now(self) -> datetime:
        return self.time

    async def sleep(self, seconds: float) -> None:
        until = self.time + timedelta(seconds=seconds)
        self.sleeping += 1
        while self.time < until:
            await asyncio.sleep(0.001)
        self.sleeping -= 1

    def advance(self, seconds: float) -> None:
        self.time += timedelta(seconds=seconds)


async def another(database: AsyncConnection) -> AsyncConnection:
    """One more connection to the same database, like another worker has."""
    return await AsyncConnection.connect(LOCAL, dbname=database.info.dbname, autocommit=True)
