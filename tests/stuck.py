"""The mug shop's agent, but its model never answers. So a worker stays in the middle of a step."""

from examples.support import agent
from tests.helpers import with_wait

support = with_wait(agent.support, 3600)
