"""How fast Latch is, with real workers. Each one is a program of its own, like in real life.

All times come from Postgres, which writes down when each event was saved.
"""

import asyncio
import os
import random
import subprocess
import sys
from collections.abc import Awaitable, Callable, Generator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import partial
from pathlib import Path
from statistics import median, quantiles
from uuid import UUID

from psycopg import AsyncConnection

from crashlab.database import own_database
from crashlab.instant import busy, thoughtful
from latch.store.clock import PostgresClock
from latch.store.migrate import migrate
from latch.store.runs import start

AT_ONCE = 10  # kills in one round. Each round takes a bit longer than a lease.


@contextmanager
def workers(address: str, how_many: int, **more: str) -> Generator[list[subprocess.Popen[bytes]]]:
    """Starts the normal `latch work`, and kills what's still there at the end."""
    command = [Path(sys.executable).parent / "latch", "work"]
    settings = {"LATCH_DATABASE_URL": address, "LATCH_AGENTS": "crashlab.instant", **more}
    started = [
        subprocess.Popen(command, env={**os.environ, **settings}, stdout=subprocess.DEVNULL)
        for _ in range(how_many)
    ]
    try:
        yield started
    finally:
        for worker in started:
            worker.kill()
            worker.wait()


async def until(look: Callable[[], Awaitable[bool]]) -> None:
    async with asyncio.timeout(300):
        while not await look():
            await asyncio.sleep(0.1)


async def all_done(connection: AsyncConnection) -> bool:
    cursor = await connection.execute("SELECT count(*) FROM runs WHERE status <> 'done'")
    [(number,)] = await cursor.fetchall()
    return number == 0


async def one_step(connection: AsyncConnection, address: str, runs: int) -> list[float]:
    """How many milliseconds each step takes, if one worker has one run and nothing else to do."""
    with workers(address, 1):
        for _ in range(runs):
            await start(connection, busy.new_run("Go"), await PostgresClock(connection).now())
            await until(lambda: all_done(connection))
    # A step begins when the one before has ended.
    cursor = await connection.execute(
        "SELECT extract(epoch FROM at - lag(at) OVER (PARTITION BY run_id ORDER BY seq)) * 1000"
        " FROM events WHERE type = 'action_settled'"
    )
    return [float(took) for (took,) in await cursor.fetchall() if took is not None]


async def together(connection: AsyncConnection, address: str, how_many: int, runs: int) -> float:
    """How many steps a second these workers do, if there's always something to do."""
    begin = await PostgresClock(connection).now() + timedelta(seconds=5)  # all at the same moment
    for _ in range(runs):
        await start(connection, busy.new_run("Go"), begin)
    with workers(address, how_many):
        await until(lambda: all_done(connection))
    cursor = await connection.execute(
        "SELECT count(*) / extract(epoch FROM max(at) - %(begin)s) FROM events"
        " WHERE type = 'action_settled' AND at > %(begin)s",
        {"begin": begin},
    )
    [(speed,)] = await cursor.fetchall()
    return float(speed)


async def recovery(
    connection: AsyncConnection, address: str, kills: int, lease: float
) -> list[float]:
    """How many seconds a run stands still if its worker is killed."""
    took: list[float] = []
    while len(took) < kills:
        took += await one_round(connection, address, min(AT_ONCE, kills - len(took)), lease)
    return took


async def one_round(
    connection: AsyncConnection, address: str, kills: int, lease: float
) -> list[float]:
    """Some workers that are killed, and two others that take over their runs."""
    clock = PostgresClock(connection)
    victims: list[tuple[UUID, subprocess.Popen[bytes]]] = []
    killed: dict[UUID, datetime] = {}
    with ExitStack() as cleanup:
        for _ in range(kills):  # one after the other, so we know who has which run
            run_id = await start(connection, thoughtful.new_run("Go"), await clock.now())
            slow = workers(address, 1, LATCH_LEASE=str(lease), THINKS="600")
            [victim] = cleanup.enter_context(slow)
            await until(partial(is_thinking, connection, run_id))
            victims.append((run_id, victim))
        cleanup.enter_context(workers(address, 2, LATCH_LEASE=str(lease)))

        # A worker renews its lease three times in each. So any moment in between can be the last.
        moments = sorted(random.uniform(0, lease / 3) for _ in victims)
        for (run_id, victim), before, moment in zip(victims, [0, *moments], moments, strict=False):
            await asyncio.sleep(moment - before)
            victim.kill()
            victim.wait()
            killed[run_id] = await clock.now()
        await until(lambda: all_done(connection))

    took: list[float] = []
    for run_id, moment in killed.items():
        cursor = await connection.execute(
            "SELECT extract(epoch FROM min(at) - %(moment)s) FROM events"
            " WHERE run_id = %(run_id)s AND at > %(moment)s",
            {"run_id": run_id, "moment": moment},
        )
        [(seconds,)] = await cursor.fetchall()
        took.append(float(seconds))
    return took


async def is_thinking(connection: AsyncConnection, run_id: UUID) -> bool:
    cursor = await connection.execute(
        "SELECT count(*) FROM events WHERE run_id = %s AND type = 'action_sent'", [run_id]
    )
    [(number,)] = await cursor.fetchall()
    return number == 1


@dataclass(frozen=True)
class Speed:
    steps: list[float]  # milliseconds
    together: float  # steps a second
    workers: int
    lease: float
    recovery: list[float]  # seconds


async def measure(kills: int, lease: float, how_many: int, runs: int) -> Speed:
    """Each measurement has a database of its own, so that nothing is left from the one before."""

    async def alone[T](work: Callable[[AsyncConnection, str], Awaitable[T]]) -> T:
        with own_database("speed") as address:
            async with await AsyncConnection.connect(address, autocommit=True) as connection:
                await migrate(connection)
                return await work(connection, address)

    return Speed(
        steps=await alone(partial(one_step, runs=max(runs // 8, 1))),
        together=await alone(partial(together, how_many=how_many, runs=runs)),
        workers=how_many,
        lease=lease,
        recovery=await alone(partial(recovery, kills=kills, lease=lease)),
    )


def in_words(speed: Speed) -> str:
    most = quantiles(speed.steps, n=20)[-1]
    middle, slowest = median(speed.recovery), max(speed.recovery)
    return (
        f"One step:     {median(speed.steps):.1f} ms in the middle, 95 of 100 below {most:.1f} ms"
        f" ({len(speed.steps):,} steps)\n"
        f"Together:     {speed.together:.0f} steps a second with {speed.workers} workers\n"
        f"After a kill: {middle:.1f} s in the middle, {slowest:.1f} s at most"
        f" ({len(speed.recovery)} kills, with a lease of {speed.lease:g} s)"
    )
