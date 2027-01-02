"""The mug shop's agent that writes a note, but the worker dies before it can save the event."""

import os
import signal
from dataclasses import replace

from psycopg import AsyncConnection

from examples.support import agent
from examples.support.tools import add_note


async def dies(connection: AsyncConnection, order: int, text: str) -> str:
    await add_note(connection, order, text)
    os.kill(os.getpid(), signal.SIGKILL)
    return "Nobody gets to read this"


quick = replace(agent.notes, model=replace(agent.notes.model, wait=0))
notes = replace(quick, tools=[replace(add_note, function=dies)])
