"""The mug shop's agent that writes a note, but the worker dies before it can save the event."""

import os
import signal
from dataclasses import replace

from psycopg import AsyncConnection

from examples.support import agent
from examples.support.tools import add_note
from tests.helpers import with_wait


async def dies(connection: AsyncConnection, order: int, text: str) -> str:
    await add_note(connection, order, text)
    os.kill(os.getpid(), signal.SIGKILL)
    return "Nobody gets to read this"


quick = with_wait(agent.notes, 0)
notes = replace(quick, tools=[replace(add_note, function=dies)])
