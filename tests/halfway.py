"""The mug shop's agent, but the worker freezes itself in the middle of its first save."""

import os
import signal

from examples.support import agent
from latch.core.events import Event, to_json
from latch.store import runs

support = agent.support


def freeze(event: Event) -> str:
    runs.to_json = to_json  # only once
    os.kill(os.getpid(), signal.SIGSTOP)
    return to_json(event)


runs.to_json = freeze  # `append` calls it when the run's row is changed, but not its events
