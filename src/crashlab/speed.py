"""How fast Latch is, with real workers. Each one is a program of its own, like in real life.

All times come from Postgres, which writes down when each event was saved.
"""

import asyncio
import json
import os
import random
import socket
import subprocess
import sys
from collections.abc import Awaitable, Callable, Generator
from contextlib import ExitStack, contextmanager, nullcontext
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import partial
from pathlib import Path
from statistics import median, quantiles
from uuid import UUID

import httpx2
from psycopg import AsyncConnection

from crashlab.database import own_database
from crashlab.instant import busy, thoughtful
from latch.store.clock import PostgresClock
from latch.store.migrate import migrate
from latch.store.runs import start

AT_ONCE = 10  # kills in one round. Each round takes a bit longer than a lease.
PAGES = 10  # browsers that follow a run
ROUNDS = 5  # with and without pages in turns, because a computer isn't always equally fast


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


async def together(
    connection: AsyncConnection, address: str, how_many: int, runs: int, pages: int = 0
) -> tuple[float, list[float]]:
    """How many steps a second these workers do, if there's always something to do.

    And how late each event was in the browser, in seconds, if somebody has pages open.
    """
    begin = await PostgresClock(connection).now() + timedelta(seconds=5)  # all at the same moment
    ids = [await start(connection, busy.new_run("Go"), begin) for _ in range(runs)]
    with the_page(address) if pages else nullcontext("") as link:
        async with asyncio.TaskGroup() as tasks:
            followed = [
                tasks.create_task(follow(connection, link, run_id)) for run_id in ids[:pages]
            ]
            with workers(address, how_many):
                await until(lambda: all_done(connection))
    cursor = await connection.execute(
        "SELECT count(*) / extract(epoch FROM max(at) - %(begin)s) FROM events"
        " WHERE type = 'action_settled' AND at > %(begin)s",
        {"begin": begin},
    )
    [(speed,)] = await cursor.fetchall()
    return float(speed), [late for page in followed for late in page.result()]


@contextmanager
def the_page(address: str) -> Generator[str]:
    """Starts the normal `latch web`, and gives you the link that signs you in."""
    with socket.create_server(("127.0.0.1", 0)) as free:
        port = free.getsockname()[1]
    command = [Path(sys.executable).parent / "latch", "web", "--port", str(port)]
    settings = {**os.environ, "LATCH_DATABASE_URL": address}
    with subprocess.Popen(command, env=settings, stdout=subprocess.PIPE, text=True) as server:
        assert server.stdout is not None
        try:
            yield server.stdout.readline().split()[-1]
        finally:
            server.kill()


async def follow(connection: AsyncConnection, link: str, run_id: UUID) -> list[float]:
    """Does what a browser does, until the run is over. How late was each event, in seconds?"""
    late: list[float] = []
    async with httpx2.AsyncClient(timeout=60, trust_env=False) as browser:
        await browser.get(link)
        address = httpx2.URL(link).join(f"/api/runs/{run_id}/events")
        async with browser.stream("GET", address) as answer:
            async for line in answer.aiter_lines():
                if line.startswith("data: "):
                    now = await PostgresClock(connection).now()
                    for event in json.loads(line.removeprefix("data: "))["events"]:
                        late.append((now - datetime.fromisoformat(event["at"])).total_seconds())
    return late[1:]  # the first event was there before the page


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
    watched: float  # steps a second, while pages are open
    late: list[float]  # seconds, until an event is in the browser


async def measure(
    kills: int, lease: float, how_many: int, runs: int, rounds: int = ROUNDS
) -> Speed:
    """Each measurement has a database of its own, so that nothing is left from the one before."""

    async def alone[T](work: Callable[[AsyncConnection, str], Awaitable[T]]) -> T:
        with own_database("speed") as address:
            async with await AsyncConnection.connect(address, autocommit=True) as connection:
                await migrate(connection)
                return await work(connection, address)

    unwatched: list[float] = []
    watched: list[float] = []
    late: list[float] = []
    for _ in range(rounds):
        speed, _ = await alone(partial(together, how_many=how_many, runs=runs))
        unwatched.append(speed)
        speed, seen = await alone(partial(together, how_many=how_many, runs=runs, pages=PAGES))
        watched.append(speed)
        late += seen
    return Speed(
        steps=await alone(partial(one_step, runs=max(runs // 8, 1))),
        together=median(unwatched),
        workers=how_many,
        lease=lease,
        recovery=await alone(partial(recovery, kills=kills, lease=lease)),
        watched=median(watched),
        late=late,
    )


def in_words(speed: Speed) -> str:
    most = quantiles(speed.steps, n=20)[-1]
    middle, slowest = median(speed.recovery), max(speed.recovery)
    return (
        f"One step:     {median(speed.steps):.1f} ms in the middle, 95 of 100 below {most:.1f} ms"
        f" ({len(speed.steps):,} steps)\n"
        f"Together:     {speed.together:.0f} steps a second with {speed.workers} workers\n"
        f"With pages:   {speed.watched:.0f} steps a second while {PAGES} browsers follow a run\n"
        f"In a browser: {median(speed.late):.1f} s after it's saved in the middle,"
        f" {max(speed.late):.1f} s at most ({len(speed.late):,} events)\n"
        f"After a kill: {middle:.1f} s in the middle, {slowest:.1f} s at most"
        f" ({len(speed.recovery)} kills, with a lease of {speed.lease:g} s)"
    )
