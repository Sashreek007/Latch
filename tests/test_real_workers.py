"""Real workers, each one a program of its own. Only those can really be killed or frozen."""

import asyncio
import os
import signal
import subprocess
import sys
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID

import pytest
from psycopg import AsyncConnection
from psycopg.conninfo import make_conninfo
from psycopg.sql import SQL, Identifier

from examples.support import tools
from latch.cli.app import describe
from latch.core.events import ActionSent, ActionUnsure, Event, RunStarted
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


type StartWorker = Callable[[str], Awaitable[Worker]]


@pytest.fixture
async def start_worker(database: AsyncConnection, tmp_path: Path) -> AsyncIterator[StartWorker]:
    """Starts a worker and waits until it's ready. In the end all of them are stopped again."""
    workers: list[Worker] = []

    async def start_one(agents: str) -> Worker:
        command = [Path(sys.executable).parent / "latch", "work"]
        settings = {
            "LATCH_DATABASE_URL": make_conninfo(LOCAL, dbname=database.info.dbname),
            "LATCH_AGENTS": agents,
            "LATCH_LEASE": "1",  # it can't use the pretend clock, so nobody has to wait long
        }
        output = tmp_path / f"worker {len(workers) + 1}"
        with output.open("w") as file:
            process = subprocess.Popen(
                command, env=os.environ | settings, stdout=file, stderr=subprocess.STDOUT
            )
        worker = Worker(process, output)
        workers.append(worker)
        async with asyncio.timeout(20):
            while not output.read_text().startswith("Worker"):
                assert process.poll() is None, "It stopped before it was ready"
                await asyncio.sleep(0.01)
        return worker

    yield start_one

    for worker in workers:
        worker.process.kill()
        worker.process.wait()
        print(worker.output.read_text())  # pytest shows this only if the test fails


@pytest.fixture
async def shop(database: AsyncConnection) -> AsyncConnection:
    """Latch's tables, and the one that belongs to the mug shop."""
    await database.execute((Path(tools.__file__).parent / "tables.sql").read_bytes())
    return database


async def start_runs(
    database: AsyncConnection, how_many: int, agent: str = "support"
) -> list[UUID]:
    now = await PostgresClock(database).now()
    started = RunStarted(agent=agent, task=TASK)
    return [await start(database, started, now) for _ in range(how_many)]


async def not_done(database: AsyncConnection) -> list[tuple[UUID, str, int, str]]:
    runs = await overview(database, await PostgresClock(database).now())
    return [run for run in runs if run[3] != "done"]


async def wait_until_left(database: AsyncConnection, how_many: int) -> None:
    async with asyncio.timeout(20):
        while len(await not_done(database)) > how_many:
            await asyncio.sleep(0.05)


async def let_workers_in(database: AsyncConnection, allowed: bool) -> None:
    """False cuts off everyone but this test, and nobody can connect again. For them it's gone."""
    name = database.info.dbname
    change = SQL("ALTER DATABASE {} ALLOW_CONNECTIONS {}").format(Identifier(name), allowed)
    # Nobody can lock the database that they're in, so this comes from outside.
    async with await AsyncConnection.connect(LOCAL, autocommit=True) as server:
        await server.execute(change)
        if not allowed:
            await server.execute(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity"
                " WHERE datname = %s AND pid <> %s",
                [name, database.info.backend_pid],
            )


async def check(database: AsyncConnection, run_ids: list[UUID]) -> int:
    """Every run is done, and nothing in it is missing or there twice.

    Only a lost action was sent twice, with "unsure" in between. Returns how many that were.
    """
    assert await not_done(database) == []
    lost = 0
    for run_id in run_ids:
        events: list[Event] = []
        for event in await history(database, run_id):
            if isinstance(event, ActionUnsure):
                assert events.pop() == ActionSent(action_id=event.action_id)
                lost += 1
            else:
                events.append(event)
        assert [describe(number, event) for number, event in enumerate(events, 1)] == LINES
    return lost


async def test_three_workers_finish_fifty_runs(
    database: AsyncConnection, start_worker: StartWorker
) -> None:
    workers = await asyncio.gather(*[start_worker("tests.slow") for _ in range(3)])
    run_ids = await start_runs(database, 50)

    await wait_until_left(database, 0)

    assert await check(database, run_ids) == 0
    for worker in workers:
        assert len(worker.lines()) > 1  # all of them helped
        assert worker.process.poll() is None  # and they're still running


async def test_the_others_finish_the_run_of_a_killed_worker(
    database: AsyncConnection, start_worker: StartWorker
) -> None:
    run_ids = await start_runs(database, 10)
    victim = await start_worker("tests.stuck")
    helpers = await asyncio.gather(start_worker("tests.slow"), start_worker("tests.slow"))

    # As long as it's alive, nobody else gets its run. That's its heartbeat.
    await wait_until_left(database, 1)
    await asyncio.sleep(1.5)  # longer than its lease
    [(run_id, _, events, place)] = await not_done(database)
    assert place == "borrowed"

    victim.process.kill()
    assert victim.process.wait() == -signal.SIGKILL
    assert await not_done(database) == [(run_id, "support", events, "borrowed")]

    await wait_until_left(database, 0)
    assert await check(database, run_ids) == 1  # the question that the killed worker had asked

    # The log says who did what, by the number of each worker's process.
    cursor = await database.execute(
        "SELECT seq, worker FROM events WHERE run_id = %s ORDER BY seq", [run_id]
    )
    [begin, *first, (_, next_one), _] = (await cursor.fetchall())[: events + 2]
    assert begin == (1, None)
    assert {worker for _, worker in first} == {str(victim.process.pid)}
    assert next_one in {str(helper.process.pid) for helper in helpers}


async def test_a_frozen_worker_wakes_up_too_late(
    database: AsyncConnection, start_worker: StartWorker
) -> None:
    run_ids = await start_runs(database, 2)
    sleeper = await start_worker("tests.late")
    await asyncio.sleep(0.5)  # now it's in the middle of a step, waiting for its model

    sleeper.process.send_signal(signal.SIGSTOP)
    printed = sleeper.lines()
    places = [place for *_, place in await not_done(database)]
    assert sorted(places) == ["borrowed", "ready"]

    helper = await start_worker("tests.slow")
    await wait_until_left(database, 0)
    assert sleeper.lines() == printed  # it really was frozen, so the helper did all of this
    helper.process.kill()

    # It wakes up with an answer for a run that is done. And now it's the only worker.
    sleeper.process.send_signal(signal.SIGCONT)
    run_ids += await start_runs(database, 1)
    await wait_until_left(database, 0)
    assert await check(database, run_ids) == 1


async def test_a_worker_frozen_in_the_middle_of_a_save_blocks_nobody(
    database: AsyncConnection, start_worker: StartWorker
) -> None:
    run_ids = await start_runs(database, 2)
    sleeper = await start_worker("tests.halfway")
    helper = await start_worker("tests.slow")

    await wait_until_left(database, 0)
    assert len(sleeper.lines()) == 1  # it never finished that save
    helper.process.kill()

    # Postgres has hung up on it. So it connects again, and now it's the only worker.
    sleeper.process.send_signal(signal.SIGCONT)
    run_ids += await start_runs(database, 1)
    await wait_until_left(database, 0)
    assert await check(database, run_ids) == 0  # it was only saving a plan


async def check_notes(shop: AsyncConnection, run_ids: list[UUID]) -> None:
    """Each run wrote one note and saved one event about it, and nothing was ever unsure."""
    assert await not_done(shop) == []
    cursor = await shop.execute("SELECT count(*) FROM notes")
    assert await cursor.fetchone() == (len(run_ids),)
    for run_id in run_ids:
        events = await history(shop, run_id)
        assert [event.type for event in events].count("action_settled") == 3
        assert not any(isinstance(event, ActionUnsure) for event in events)


async def test_a_worker_that_dies_after_writing_a_note_leaves_none(
    shop: AsyncConnection, start_worker: StartWorker
) -> None:
    run_ids = await start_runs(shop, 3, "notes")
    victim = await start_worker("tests.dying_notes")
    assert await asyncio.to_thread(victim.process.wait, 20) == -signal.SIGKILL
    cursor = await shop.execute("SELECT count(*) FROM notes")
    assert await cursor.fetchone() == (0,)

    await start_worker("tests.slow")
    await wait_until_left(shop, 0)
    await check_notes(shop, run_ids)


async def test_a_note_that_takes_longer_than_the_lease_is_written_once(
    shop: AsyncConnection, start_worker: StartWorker
) -> None:
    run_ids = [*await start_runs(shop, 1, "busy"), *await start_runs(shop, 1, "notes")]
    await asyncio.gather(*[start_worker("tests.slow_notes") for _ in range(3)])

    await wait_until_left(shop, 0)
    await check_notes(shop, run_ids)


async def test_workers_carry_on_when_postgres_is_back(
    database: AsyncConnection, start_worker: StartWorker
) -> None:
    workers = await asyncio.gather(start_worker("tests.slow"), start_worker("tests.slow"))
    run_ids = await start_runs(database, 20)
    async with asyncio.timeout(20):
        while sum(events for _, _, events, _ in await not_done(database)) < 110:  # half of them
            await asyncio.sleep(0.01)

    await let_workers_in(database, False)
    await asyncio.sleep(2.5)  # long enough to try again twice
    assert len(await not_done(database)) == 20
    await let_workers_in(database, True)

    await wait_until_left(database, 0)
    assert await check(database, run_ids) <= 2  # each worker had at most one action
    for worker in workers:
        lines = worker.lines()
        assert sum(line.startswith("Lost Postgres") for line in lines) == 1
        assert lines.count("Connected again.") == 1
        assert lines[-1] != "Connected again."  # it helped after that


async def test_ctrl_c_works_while_postgres_is_gone(
    database: AsyncConnection, start_worker: StartWorker
) -> None:
    worker = await start_worker("tests.slow")
    await let_workers_in(database, False)
    async with asyncio.timeout(10):
        while len(worker.lines()) == 1:
            await asyncio.sleep(0.01)
    assert worker.lines()[1].startswith("Lost Postgres")

    worker.process.send_signal(signal.SIGINT)
    assert worker.process.wait(10) == 130
    assert worker.lines()[-1] == "Stopped. Type `latch work` to carry on."
