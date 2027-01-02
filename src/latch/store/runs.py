"""Saves runs and what happened in them."""

from collections.abc import Callable, Collection, Sequence
from datetime import datetime, timedelta
from typing import Literal, LiteralString
from uuid import UUID, uuid4, uuid5

from psycopg import AsyncConnection
from psycopg.errors import LockNotAvailable, UniqueViolation

from latch.core.events import Event, PersonDecided, RunStarted, from_json, to_json
from latch.core.state import RunState, Status, apply, fold
from latch.store import actions, budgets

LEASE = timedelta(seconds=30)  # how long a worker borrows a run, if nobody says otherwise
# A key and this number together make a run's id. Never change it, or old keys make new runs.
KEYS = UUID("5f0c5be1-6a0e-4c62-9a1d-2f6a3b1c7d84")
PATIENCE = timedelta(seconds=5)  # how long a person waits for a worker that's just saving something


# Where a run is, in the words of `latch runs`.
Place = Literal["ready", "borrowed", "asleep", "waiting", "stopped", "done", "cancelled"]
PLACE: LiteralString = """
    CASE
        WHEN status <> 'ready' THEN status
        WHEN lease_ends_at > %(now)s THEN 'borrowed'
        WHEN wake_at > %(now)s THEN 'asleep'
        ELSE 'ready'
    END
"""


class NoRun(LookupError):
    """There is no run with this id."""


class KeyUsed(Exception):
    """This key belongs to another run already."""


class LostLease(Exception):
    """Another worker has taken the run."""


class Busy(Exception):
    """A worker is writing something in this run, and it takes longer than a person should wait."""


async def start(
    connection: AsyncConnection, started: RunStarted, now: datetime, run_id: UUID | None = None
) -> UUID:
    """Saves a new run with its first event and its budgets, and returns the run's id."""
    run_id = run_id or uuid4()
    async with connection.transaction():
        await connection.execute(
            "INSERT INTO runs (id, agent, status, wake_at) VALUES (%s, %s, 'ready', %s)",
            [run_id, started.agent, now],
        )
        await budgets.create(connection, run_id, started.budgets)
        await append(connection, run_id, 0, started, "ready")  # nobody has claimed it yet
    return run_id


async def start_once(
    connection: AsyncConnection, started: RunStarted, now: datetime, key: str
) -> UUID:
    """The same key always means the same run, so nobody gets two if they have to ask again.

    Raises KeyUsed if the run with this key has another agent or another task.
    """
    run_id = uuid5(KEYS, key)
    try:
        return await start(connection, started, now, run_id)
    except UniqueViolation:  # Postgres has waited until the other one was saved
        first = (await history(connection, run_id))[0]
        assert isinstance(first, RunStarted)
        if (first.agent, first.task) != (started.agent, started.task):
            raise KeyUsed(f"The key {key!r} belongs to another run already: {run_id}") from None
        return run_id


async def append(
    connection: AsyncConnection, run_id: UUID, ticket: int, event: Event, status: Status
) -> int:
    """Saves the event, its action, its money and the run's new status, all or nothing.

    Returns the event's number. Raises LostLease if another worker has the run, WrongMove if the
    action can't go there from where it is, and NotEnough if there's no money left for it.
    """
    async with connection.transaction():
        # Anyone else who wants a number for this run waits here until we're done.
        cursor = await connection.execute(
            "UPDATE runs SET next_seq = next_seq + 1, status = %s WHERE id = %s AND ticket = %s"
            " RETURNING next_seq - 1, worker",
            [status, run_id, ticket],
        )
        row = await cursor.fetchone()
        if row is None:
            raise LostLease(f"Ticket {ticket} for run {run_id} is too old")
        seq, worker = row
        if isinstance(event, PersonDecided):  # a cancel can come while a worker has the run
            worker = None
        await actions.update(connection, run_id, event)
        await connection.execute(
            "INSERT INTO events (run_id, seq, data, ticket, worker) VALUES (%s, %s, %s, %s, %s)",
            [run_id, seq, to_json(event), ticket, worker],
        )
    return seq


async def history(connection: AsyncConnection, run_id: UUID) -> list[Event]:
    """Everything that happened in the run, in order."""
    cursor = await connection.execute(
        "SELECT data::text FROM events WHERE run_id = %s ORDER BY seq", [run_id]
    )
    rows = await cursor.fetchall()
    if not rows:
        raise NoRun(f"There is no run {run_id}")
    return [from_json(text) for (text,) in rows]


async def claim(
    connection: AsyncConnection,
    now: datetime,
    lease: timedelta = LEASE,
    agents: Collection[str] | None = None,
    worker: str | None = None,
) -> tuple[UUID, str, int] | None:
    """Borrows the run that has waited longest. Returns its id, its agent and a ticket.

    With a list of agents, it only takes a run of one of them. The worker's name is saved with
    everything that happens in the run until somebody else has it.

    Two workers that ask at the same moment never get the same run. None means no run is ready.
    """
    cursor = await connection.execute(
        "UPDATE runs SET lease_ends_at = %(now)s + %(lease)s, ticket = ticket + 1,"
        " worker = %(worker)s, heard_at = %(now)s"
        " WHERE id = ("
        "  SELECT id FROM runs"
        "  WHERE status = 'ready'"  # there's something to do
        "  AND wake_at <= %(now)s"  # it isn't asleep
        "  AND (lease_ends_at IS NULL OR lease_ends_at <= %(now)s)"  # nobody has it
        "  AND (%(agents)s::text[] IS NULL OR agent = ANY(%(agents)s))"
        "  ORDER BY wake_at LIMIT 1"
        "  FOR UPDATE SKIP LOCKED"  # don't wait for a run that someone is taking right now
        " )"
        " RETURNING id, agent, ticket",
        {
            "now": now,
            "lease": lease,
            "agents": None if agents is None else list(agents),
            "worker": worker,
        },
    )
    return await cursor.fetchone()


async def renew(
    connection: AsyncConnection, run_id: UUID, ticket: int, now: datetime, lease: timedelta = LEASE
) -> None:
    """Borrows the run for longer, because its worker is still busy."""
    cursor = await connection.execute(
        "UPDATE runs SET lease_ends_at = %s + %s, heard_at = %s WHERE id = %s AND ticket = %s",
        [now, lease, now, run_id, ticket],
    )
    if cursor.rowcount == 0:
        raise LostLease(f"Ticket {ticket} for run {run_id} is too old")


async def lock(connection: AsyncConnection, run_id: UUID, ticket: int) -> None:
    """Until the transaction ends, nobody can claim the run, even if the lease ends before that."""
    cursor = await connection.execute(
        "SELECT FROM runs WHERE id = %s AND ticket = %s FOR UPDATE", [run_id, ticket]
    )
    if cursor.rowcount == 0:
        raise LostLease(f"Ticket {ticket} for run {run_id} is too old")


async def put_back(
    connection: AsyncConnection, run_id: UUID, ticket: int, wake_at: datetime
) -> None:
    """Gives the run back. Nobody can claim it before `wake_at`.

    With the time it is now, the run goes to the end of the line, so the others get their turn
    first. Does nothing if another worker has the run.
    """
    await connection.execute(
        "UPDATE runs SET lease_ends_at = NULL, worker = NULL, heard_at = NULL, wake_at = %s"
        " WHERE id = %s AND ticket = %s",
        [wake_at, run_id, ticket],
    )


async def decide(
    connection: AsyncConnection,
    run_id: UUID,
    now: datetime,
    choose: Callable[[RunState], Sequence[Event]],
    by: str | None = None,
) -> list[tuple[int, Event]]:
    """Saves what a person has decided, and hands the run on. Returns the events' numbers too.

    `choose` gets the run's state and returns the events. If it raises an error, nothing changes.
    `by` is the person's name. It's saved with the decision. Raises Busy if it takes too long.
    """
    saved: list[tuple[int, Event]] = []
    async with connection.transaction():
        await connection.execute(
            "SELECT set_config('lock_timeout', %s, true)", [f"{PATIENCE.total_seconds()}s"]
        )
        try:
            # Everyone else waits here until we're done, and then sees what we've saved.
            cursor = await connection.execute(
                "SELECT ticket FROM runs WHERE id = %s FOR UPDATE", [run_id]
            )
        except LockNotAvailable:
            raise Busy("A worker is writing something in this run right now. Try again.") from None
        row = await cursor.fetchone()
        if row is None:
            raise NoRun(f"There is no run {run_id}")
        [ticket] = row
        state = fold(await history(connection, run_id))
        events = choose(state)
        # Like a claim, so that no worker can save or send anything that doesn't know about this.
        # But if one is sending something right now, it has to be able to save how that ended.
        sending = state.action_status == "sent"
        if not sending:
            ticket += 1
            await connection.execute(
                "UPDATE runs SET ticket = %s, worker = NULL WHERE id = %s", [ticket, run_id]
            )
        for event in events:
            if isinstance(event, PersonDecided):
                event = event.model_copy(update={"by": by})
            state = apply(state, event)
            number = await append(connection, run_id, ticket, event, state.status)
            saved.append((number, event))
        if not sending:
            await put_back(connection, run_id, ticket, now)
    return saved


async def overview(
    connection: AsyncConnection, now: datetime
) -> list[tuple[UUID, str, int, Place]]:
    """Each run's id, its agent, how many events it has and where it is. The oldest comes first."""
    cursor = await connection.execute(
        f"SELECT id, agent, next_seq - 1, {PLACE}"
        " FROM runs JOIN events ON run_id = id AND seq = 1"
        " ORDER BY at",
        {"now": now},
    )
    return await cursor.fetchall()
