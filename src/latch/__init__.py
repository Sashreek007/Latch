"""Latch runs AI agents that survive crashes without doing the same thing twice.

Each folder does one kind of work, and may only use the folders below it
(P1, layered modules):

    cli
    worker
    store, tools, models
    core
"""
