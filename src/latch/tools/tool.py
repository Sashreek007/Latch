"""The `@tool` decorator. It labels a function that an agent can use."""

import inspect
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Literal, get_args

# If Latch sent something and got no reply, how can it find out what happened?
Kind = Literal[
    "read",  # it only looks, so Latch can simply do it again
    "local",  # it writes to your own database, in the same transaction as the event
    "keyed",  # the service recognizes a repeat by its key
    "lookup",  # the service can be asked
    "blind",  # only a person can find out
]


@dataclass(frozen=True)
class Tool:
    name: str
    kind: Kind
    description: str  # the model reads this to choose a tool
    function: Callable[..., Awaitable[str]]

    def __call__(self, *args: Any, **kwargs: Any) -> Awaitable[str]:
        """Makes `refund(1042)` work, as if it was still a function."""
        return self.function(*args, **kwargs)


def tool(*, kind: Kind) -> Callable[[Callable[..., Awaitable[str]]], Tool]:
    """Write `@tool(kind="read")` above a function to turn it into a tool."""

    def label(function: Callable[..., Awaitable[str]]) -> Tool:
        name = function.__name__
        if kind not in get_args(Kind):
            raise ValueError(f"{name} can't be {kind!r}, only: {', '.join(get_args(Kind))}")
        return Tool(name, kind, inspect.getdoc(function) or "", function)

    return label
