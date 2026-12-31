"""Saves runs and what happened in them."""

from uuid import UUID

from psycopg import AsyncConnection

from latch.core.events import Event, to_json


async def append(connection: AsyncConnection, run_id: UUID, event: Event) -> int:
    """Saves the event with the run's next number, and returns that number."""
    async with connection.transaction():
        # Anyone else who wants a number for this run waits here until we're done.
        cursor = await connection.execute(
            "UPDATE runs SET next_seq = next_seq + 1 WHERE id = %s RETURNING next_seq - 1",
            [run_id],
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
