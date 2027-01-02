"""The `@tool` decorator. It labels a function that an agent can use."""

import inspect
import json
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import timedelta
from typing import Any, get_args

from psycopg import AsyncConnection
from pydantic import BaseModel, ValidationError, create_model

from latch.core.events import Arguments
from latch.core.settle import Kind
from latch.core.steps import MODEL

# These kinds get their first argument from Latch. The model never hears about it.
FIRST: dict[Kind, tuple[str, type]] = {
    "local": ("connection", AsyncConnection),
    "keyed": ("key", str),
}


class WrongRequest(Exception):
    """The model asked for something that doesn't work. The message is for the model."""


@dataclass(frozen=True)
class Tool:
    name: str
    kind: Kind
    description: str  # the model reads this to choose a tool
    arguments: type[BaseModel]  # one field for each argument that the model chooses
    function: Callable[..., Awaitable[str]]
    lookup: Callable[..., Awaitable[object]] | None
    key_lifetime: timedelta | None

    def __call__(self, *args: Any, **kwargs: Any) -> Awaitable[str]:
        """Makes `refund(1042)` work, as if it was still a function."""
        return self.function(*args, **kwargs)

    def check(self, arguments: Arguments) -> dict[str, Any]:
        """The arguments with the function's own types, or a WrongRequest if they don't fit."""
        text = json.dumps(arguments, ensure_ascii=False)
        if "�" in text:
            raise WrongRequest(f"{self.name} can't use a character that nobody can read: �")
        try:
            return dict(self.arguments.model_validate_json(text, strict=True))
        except ValidationError as error:
            problems = [
                f"{'.'.join(str(part) for part in problem['loc'])}: {problem['msg']}"
                for problem in error.errors()
            ]
            raise WrongRequest(f"Wrong arguments for {self.name}. {'; '.join(problems)}") from error


def find(tools: Sequence[Tool], name: str) -> Tool:
    for tool in tools:
        if tool.name == name:
            return tool
    names = ", ".join(tool.name for tool in tools)
    raise WrongRequest(f"There is no tool {name!r}, only: {names}")


def tool(
    *,
    kind: Kind,
    lookup: Callable[..., Awaitable[object]] | None = None,
    key_lifetime: timedelta | None = None,
) -> Callable[[Callable[..., Awaitable[str]]], Tool]:
    """Write `@tool(kind="read")` above a function to turn it into a tool.

    The kind "lookup" also needs a lookup function, which asks the service if it happened.

    The first argument of a "local" tool is the connection to the database. Latch has already
    started a transaction on it, and ends it. If the tool raises an error, everything is undone.

    The first argument of a "keyed" tool is the key. Every try of the same action gets the same
    one, so the service can tell that it's a repeat. It also needs the key's lifetime: for how long
    does the service surely remember a key?
    """

    def label(function: Callable[..., Awaitable[str]]) -> Tool:
        name = function.__name__
        if kind not in get_args(Kind):
            raise ValueError(f"{name} can't be {kind!r}, only: {', '.join(get_args(Kind))}")
        if name == MODEL:
            raise ValueError(f"A tool can't be called {MODEL!r}, that means asking the model")
        if kind == "lookup" and lookup is None:
            raise ValueError(f"{name} needs a function that asks if it happened: lookup=...")
        if kind != "lookup" and lookup is not None:
            raise ValueError(f"{name} has a lookup function, but its kind is {kind!r}")
        if kind == "keyed" and key_lifetime is None:
            raise ValueError(f"{name} has to say how long a key is remembered: key_lifetime=...")
        if kind != "keyed" and key_lifetime is not None:
            raise ValueError(f"{name} has a key lifetime, but its kind is {kind!r}")
        description = inspect.getdoc(function) or ""
        arguments = read_arguments(function, kind)
        return Tool(name, kind, description, arguments, function, lookup, key_lifetime)

    return label


def read_arguments(function: Callable[..., Awaitable[str]], kind: Kind) -> type[BaseModel]:
    """Makes a Pydantic model with one field for each argument that the model chooses."""
    arguments = list(inspect.signature(function, eval_str=True).parameters.values())
    if kind in FIRST:
        name, annotation = FIRST[kind]
        if [(each.name, each.annotation) for each in arguments[:1]] != [(name, annotation)]:
            first = f"{name}: {annotation.__name__}"
            raise ValueError(f"{function.__name__} is {kind!r}, so it has to begin with `{first}`")
        del arguments[0]

    fields: dict[str, Any] = {}
    for argument in arguments:
        by_name = argument.kind in (argument.POSITIONAL_OR_KEYWORD, argument.KEYWORD_ONLY)
        if not by_name or argument.annotation is argument.empty:
            raise ValueError(f"{function.__name__} needs a name and a type for {argument.name}")
        default = ... if argument.default is argument.empty else argument.default
        fields[argument.name] = (argument.annotation, default)
    return create_model(function.__name__, __config__={"extra": "forbid"}, **fields)
