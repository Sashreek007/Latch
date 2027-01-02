"""The mug shop's agent, but its model needs a second. Long enough to freeze a worker meanwhile."""

from examples.support import agent
from tests.helpers import with_wait

support = with_wait(agent.support, 1)
