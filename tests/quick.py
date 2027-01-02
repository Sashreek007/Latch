"""Two of the mug shop's agents, but their models don't wait. For tests of the commands."""

from dataclasses import replace

from examples.support import agent

support = replace(agent.support, model=replace(agent.support.model, wait=0))
thrifty = replace(agent.thrifty, model=replace(agent.thrifty.model, wait=0))
