"""Real workers, each one a program of its own. Only those can really be killed or frozen."""

import asyncio
import os
import subprocess
import sys
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID

import pytest
from psycopg import AsyncConnection
from psycopg.conninfo import make_conninfo

from latch.cli.app import describe
from latch.core.events import RunStarted
from latch.store.clock import PostgresClock
from latch.store.database import LOCAL
from latch.store.runs import history, overview, start
from tests.helpers import LINES, TASK


@dataclass(frozen=True)
class Worker:
    process: subprocess.Popen[bytes]
    output: Path

    def lines(self) -> list[str]:
        """What it has printed until now. First its number, then a line for each event."""
        return self.output.read_text().splitlines()


@pytest.fixture
async def workers(database: AsyncConnection, tmp_path: Path) -> AsyncIterator[list[Worker]]:
    """Three workers that are ready. They're always stopped again, even if the test fails."""
    command = [Path(sys.executable).parent / "latch", "work"]
    settings = {
        "LATCH_DATABASE_URL": make_conninfo(LOCAL, dbname=database.info.dbname),
        "LATCH_AGENTS": "tests.slow",
        "LATCH_LEASE": "1",  # they can't use the pretend clock, so nobody has to wait long
    }
    workers: list[Worker] = []
    try:
        for number in (1, 2, 3):
            output = tmp_path / f"worker {number}"
            with output.open("w") as file:
                process = subprocess.Popen(
                    command, env=os.environ | settings, stdout=file, stderr=subprocess.STDOUT
                )
            workers.append(Worker(process, output))
        async with asyncio.timeout(20):
            for worker in workers:
                while not worker.output.read_text().startswith("Worker"):
                    assert worker.process.poll() is None, "It stopped before it was ready"
                    await asyncio.sleep(0.01)
        yield workers
    finally:
        for worker in workers:
            worker.process.kill()
            worker.process.wait()
            print(worker.output.read_text())  # pytest shows this only if the test fails


async def start_runs(database: AsyncConnection, how_many: int) -> list[UUID]:
    now = await PostgresClock(database).now()
    started = RunStarted(agent="support", task=TASK)
    return [await start(database, started, now) for _ in range(how_many)]


async def wait_until_done(database: AsyncConnection, run_ids: list[UUID]) -> None:
    """Waits for all runs, and checks that nothing in them is missing or there twice."""
    clock = PostgresClock(database)
    async with asyncio.timeout(30):
        while any(place != "done" for *_, place in await overview(database, await clock.now())):
            await asyncio.sleep(0.05)

    for run_id in run_ids:
        events = await history(database, run_id)
        assert [describe(number, event) for number, event in enumerate(events, 1)] == LINES


async def test_three_workers_finish_fifty_runs(
    database: AsyncConnection, workers: list[Worker]
) -> None:
    run_ids = await start_runs(database, 50)

    await wait_until_done(database, run_ids)

    for worker in workers:
        assert len(worker.lines()) > 1  # all of them helped
        assert worker.process.poll() is None  # and they're still running
