"""Saves runs and what happened in them."""

from typing import Literal
from uuid import UUID, uuid4

from psycopg import AsyncConnection

from latch.core.events import Event, RunStarted, to_json

Status = Literal["ready", "done"]


async def start(connection: AsyncConnection, started: RunStarted) -> UUID:
    """Saves a new run with its first event, and returns the run's id."""
    run_id = uuid4()
    async with connection.transaction():
        await connection.execute(
            "INSERT INTO runs (id, agent, status) VALUES (%s, %s, 'ready')",
            [run_id, started.agent],
        )
        await append(connection, run_id, started, "ready")
    return run_id


async def append(connection: AsyncConnection, run_id: UUID, event: Event, status: Status) -> int:
    """Saves the event and the run's new status, both or neither. Returns the event's number."""
    async with connection.transaction():
        # Anyone else who wants a number for this run waits here until we're done.
        cursor = await connection.execute(
            "UPDATE runs SET next_seq = next_seq + 1, status = %s WHERE id = %s"
            " RETURNING next_seq - 1",
            [status, run_id],
        )
        row = await cursor.fetchone()
        if row is None:
            raise LookupError(f"There is no run {run_id}")
        seq: int = row[0]
        await connection.execute(
            "INSERT INTO events (run_id, seq, data) VALUES (%s, %s, %s)",
            [run_id, seq, to_json(event)],
        )
    return seq
