"""The mug shop's agent, but its model doesn't wait. For tests of the commands."""

from dataclasses import replace

from examples.support import agent

support = replace(agent.support, model=replace(agent.support.model, wait=0))
