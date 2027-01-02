"""The mug shop's agents, but their models only wait a moment. Long enough to stop a worker."""

from examples.support import agent
from tests.helpers import with_wait

support = with_wait(agent.support, 0.05)
notes = with_wait(agent.notes, 0.05)
