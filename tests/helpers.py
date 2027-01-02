"""Small things that more than one test file needs."""

import asyncio
from collections.abc import Callable, Generator, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from threading import Thread
from uuid import UUID

import httpx
from psycopg import AsyncConnection

from examples.services.server import Service
from latch.core.events import Event
from latch.models.scripted import ScriptedModel
from latch.store.database import LOCAL
from latch.store.runs import LEASE
from latch.worker.loop import Agent, take_a_turn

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
  7  action_settled  happened: 'One blue mug for $8.00, delivered'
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


def ignore(run_id: UUID, number: int, event: Event) -> None:
    pass


def stop(run_id: UUID, error: Exception) -> None:
    """Most tests don't expect an error, so they have to see it."""
    raise error


async def finish(
    database: AsyncConnection,
    clock: PretendClock,
    agent: Agent,
    lease: timedelta = LEASE,
    saved: Callable[[UUID, int, Event], None] = ignore,
) -> None:
    """Works until there's nothing left to claim."""
    while await take_a_turn(database, clock, lease, {agent.name: agent}, saved, stop):
        pass


async def work_for(
    seconds: int, database: AsyncConnection, clock: PretendClock, agent: Agent
) -> None:
    """After an error a run sleeps. So the clock moves on until nobody has anything to do."""
    for _ in range(seconds):
        await finish(database, clock, agent)
        clock.advance(1)


class Finds(Mapping[str, Agent]):
    """A table of agents that calls a function each time a worker looks one up."""

    def __init__(self, find: Callable[[str], Agent], *names: str) -> None:
        self.find, self.names = find, names

    def __getitem__(self, name: str) -> Agent:
        return self.find(name)

    def __iter__(self) -> Iterator[str]:
        return iter(self.names)

    def __len__(self) -> int:
        return len(self.names)


def broken(name: str) -> Agent:
    raise LookupError("Bad day")


def with_wait(agent: Agent, seconds: float) -> Agent:
    """The same agent, but its script waits this long before each answer."""
    assert isinstance(agent.model, ScriptedModel)
    return replace(agent, model=replace(agent.model, wait=seconds))


@contextmanager
def running(service: Service) -> Generator[httpx.Client]:
    """The service works in the background, and you get a client that knows its address."""
    thread = Thread(target=service.serve_forever, kwargs={"poll_interval": 0.01})
    thread.start()
    try:
        address = f"http://127.0.0.1:{service.server_port}"
        with httpx.Client(base_url=address, timeout=5, trust_env=False) as client:
            yield client
    finally:
        service.shutdown()
        thread.join()
        service.server_close()
