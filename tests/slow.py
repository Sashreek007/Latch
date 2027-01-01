"""The mug shop's agent, but its model only waits a moment. Long enough to stop a worker."""

from dataclasses import replace

from examples.support import agent

support = replace(agent.support, model=replace(agent.support.model, wait=0.05))
