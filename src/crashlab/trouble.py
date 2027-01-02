"""Stands around every place where a worker saves or sends something, and causes trouble there."""

from collections.abc import Awaitable, Callable, Collection, Generator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from unittest.mock import patch
from uuid import UUID

from psycopg import AsyncConnection

from crashlab.diary import Diary
from latch.cli.app import describe
from latch.core.events import Event
from latch.core.state import Status
from latch.worker import loop


class WorkerDied(BaseException):
    """A crash. It's not an Exception, so no `except Exception` can catch it and carry on."""


async def nobody() -> None:
    """There's no other worker."""


@dataclass
class Trouble:
    """Where a worker dies or freezes. The places have numbers, in the order it passes them."""

    crashes: Collection[int] = ()
    freeze: int | None = None
    others_go_on: Callable[[], Awaitable[None]] = nobody  # what happens while it's frozen
    frozen: bool = False
    places: list[str] = field(default_factory=list[str])  # the ones it has passed
    diary: Diary = field(default_factory=Diary)

    async def place(self, name: str) -> None:
        if self.frozen:  # so this is another worker, and nothing bad happens to that one
            return
        self.places.append(name)
        number = len(self.places)
        self.diary.place(number, name)
        if number in self.crashes:
            self.diary.write("THE WORKER DIES")
            raise WorkerDied(f"at place {number}, {name}")
        if number == self.freeze:
            self.diary.write("THE WORKER FREEZES, and another one goes on")
            self.frozen = True
            await self.others_go_on()
            self.frozen = False  # it wakes up, and doesn't know that time has passed
            self.diary.write("THE FROZEN WORKER WAKES UP")


@contextmanager
def around_the_worker(trouble: Trouble) -> Generator[None]:
    """Until this ends, a worker passes a place before and after each save, without knowing it."""
    real_append, real_put_back = loop.append, loop.put_back

    async def append(
        connection: AsyncConnection, run_id: UUID, ticket: int, event: Event, status: Status
    ) -> int:
        await trouble.place(f"before saving {event.type}")
        number = await real_append(connection, run_id, ticket, event, status)
        trouble.diary.write(f"saved {describe(number, event).strip()}")
        await trouble.place(f"after saving {event.type}")
        return number

    async def put_back(
        connection: AsyncConnection, run_id: UUID, ticket: int, wake_at: datetime
    ) -> None:
        await trouble.place("before giving the run back")
        await real_put_back(connection, run_id, ticket, wake_at)

    with patch.object(loop, "append", append), patch.object(loop, "put_back", put_back):
        yield
