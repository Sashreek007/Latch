"""The mug shop's agent, but its model needs a second. Long enough to freeze a worker meanwhile."""

from dataclasses import replace

from examples.support import agent

support = replace(agent.support, model=replace(agent.support.model, wait=1))
