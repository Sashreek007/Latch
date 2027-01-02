"""Two agents that write a note, but the tool needs longer than a worker's lease."""

import asyncio
from dataclasses import replace

from psycopg import AsyncConnection

from examples.support import agent
from examples.support.tools import add_note


async def sleeps(connection: AsyncConnection, order: int, text: str) -> str:
    result = await add_note(connection, order, text)
    await asyncio.sleep(2.5)
    return result


async def keeps_postgres_busy(connection: AsyncConnection, order: int, text: str) -> str:
    result = await add_note(connection, order, text)
    await connection.execute("SELECT pg_sleep(2.5)")  # so the heartbeat can't use the connection
    return result


quick = replace(agent.notes, model=replace(agent.notes.model, wait=0))
notes = replace(quick, tools=[replace(add_note, function=sleeps)])
busy = replace(quick, name="busy", tools=[replace(add_note, function=keeps_postgres_busy)])
