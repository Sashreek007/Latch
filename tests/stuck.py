"""The mug shop's agent, but its model never answers. So a worker stays in the middle of a step."""

from dataclasses import replace

from examples.support import agent

support = replace(agent.support, model=replace(agent.support.model, wait=3600))
