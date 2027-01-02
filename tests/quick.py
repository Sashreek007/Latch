"""Two of the mug shop's agents, but their models don't wait. For tests of the commands."""

from examples.support import agent
from tests.helpers import with_wait

support = with_wait(agent.support, 0)
thrifty = with_wait(agent.thrifty, 0)
