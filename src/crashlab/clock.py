"""A time that only moves when the lab moves it. So waiting for a minute takes no time."""

import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

NOON = datetime(2030, 1, 1, 12, tzinfo=UTC)


@dataclass
class Time:
    """What time it is, for everybody in one case."""

    now: datetime = NOON

    def pass_by(self, seconds: float) -> None:
        self.now += timedelta(seconds=seconds)


@dataclass
class PretendClock:
    """One worker's clock. If the worker is frozen, nothing that waits on it wakes up."""

    time: Time
    frozen: bool = False

    async def now(self) -> datetime:
        return self.time.now

    async def sleep(self, seconds: float) -> None:
        until = self.time.now + timedelta(seconds=seconds)
        while self.frozen or self.time.now < until:
            await asyncio.sleep(0.001)
