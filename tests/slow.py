"""The mug shop's agents, but their models only wait a moment. Long enough to stop a worker."""

from dataclasses import replace

from examples.support import agent

support = replace(agent.support, model=replace(agent.support.model, wait=0.05))
notes = replace(agent.notes, model=replace(agent.notes.model, wait=0.05))
