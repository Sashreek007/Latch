"""The `@tool` decorator. It labels a function that an agent can use."""

import inspect
import json
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import timedelta
from typing import Annotated, Any, get_args

from psycopg import AsyncConnection
from pydantic import AfterValidator, BaseModel, Field, ValidationError, create_model

from latch.core.actions import Found, NotFound
from latch.core.events import MODEL, Arguments, Hold, ToolDescription
from latch.core.money import Money, in_dollars, usd
from latch.core.settle import Kind

# These kinds get their first argument from Latch. The model never hears about it.
FIRST: dict[Kind, tuple[str, type]] = {
    "local": ("connection", AsyncConnection),
    "keyed": ("key", str),
    "lookup": ("key", str),
}

TIME_LIMIT = timedelta(minutes=10)  # if a tool doesn't say anything else

# The model writes an amount as text, like "8.50". The function gets it as Money.
DOLLARS = Annotated[str, AfterValidator(usd), Field(description='US dollars, like "8.50"')]

type Lookup = Callable[..., Awaitable[Found | NotFound]]


class WrongRequest(Exception):
    """The model asked for something that doesn't work. The message is for the model."""


@dataclass(frozen=True)
class Tool:
    name: str
    kind: Kind
    description: str  # the model reads this to choose a tool
    arguments: type[BaseModel]  # one field for each argument that the model chooses
    function: Callable[..., Awaitable[str]]
    key_lifetime: timedelta | None = None
    lookup: Lookup | None = None
    late_window: timedelta | None = None
    spends: str | None = None  # the name of a budget
    amount: str | None = None  # the argument that says how much
    time_limit: timedelta = TIME_LIMIT
    ask_above: Money | None = None  # a person has to approve everything above this

    def __call__(self, *args: Any, **kwargs: Any) -> Awaitable[str]:
        """Makes `refund(1042)` work, as if it was still a function."""
        return self.function(*args, **kwargs)

    def describe(self) -> ToolDescription:
        schema = self.arguments.model_json_schema()
        return ToolDescription(name=self.name, description=self.description, arguments=schema)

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

    def cost(self, arguments: Mapping[str, Any]) -> Hold | None:
        """The money that the tool gives away if it's used with these arguments."""
        if self.spends is None or self.amount is None:
            return None
        return Hold(budget=self.spends, amount=arguments[self.amount])

    def needs_yes(self, arguments: Mapping[str, Any]) -> str | None:
        """Why a person has to approve this first, or None if nobody has to."""
        if self.ask_above is None or self.amount is None:
            return None
        amount = arguments[self.amount]
        if amount <= self.ask_above:
            return None
        limit = in_dollars(self.ask_above)
        return (
            f"{self.name} is about ${in_dollars(amount)}. Above ${limit}, a person has to say yes"
        )


def find(tools: Sequence[Tool], name: str) -> Tool:
    for tool in tools:
        if tool.name == name:
            return tool
    names = ", ".join(tool.name for tool in tools)
    raise WrongRequest(f"There is no tool {name!r}, only: {names}")


def tool(
    *,
    kind: Kind,
    key_lifetime: timedelta | None = None,
    lookup: Lookup | None = None,
    late_window: timedelta | None = None,
    spends: str | None = None,
    time_limit: timedelta = TIME_LIMIT,
    ask_above: Money | None = None,
) -> Callable[[Callable[..., Awaitable[str]]], Tool]:
    """Write `@tool(kind="read")` above a function to turn it into a tool.

    The first argument of a "local" tool is the connection to the database. Latch has already
    started a transaction on it, and ends it. If the tool raises an error, everything is undone.

    The first argument of a "keyed" tool is the key. Every try of the same action gets the same
    one, so the service can tell that it's a repeat. It also needs the key's lifetime: for how long
    does the service surely remember a key, and what it answered? That's also important if it said
    no, see Refused.

    A "lookup" tool gets a key too. Its service doesn't recognize a repeat, but it can be asked for
    the key. That's what the lookup function does. It gets the same arguments as the tool. And the
    late window says how long a request can be on its way, before "not found" can be believed.

    A tool that gives money away says which budget it spends. One of its arguments is the Money.

    With `ask_above=usd("50")`, a person has to approve each use for more than $50. The model isn't
    told about the limit. Otherwise it could turn one big refund into five small ones.

    After the time limit, Latch stops waiting for the tool. It may still have happened.
    """

    def label(function: Callable[..., Awaitable[str]]) -> Tool:
        name = function.__name__
        if kind not in get_args(Kind):
            raise ValueError(f"{name} can't be {kind!r}, only: {', '.join(get_args(Kind))}")
        if name == MODEL:
            raise ValueError(f"A tool can't be called {MODEL!r}, that means asking the model")
        for setting, value, belongs_to in (
            ("key_lifetime", key_lifetime, "keyed"),
            ("lookup", lookup, "lookup"),
            ("late_window", late_window, "lookup"),
        ):
            if kind == belongs_to and value is None:
                raise ValueError(f"{name} is {kind!r}, so it needs a {setting}=...")
            if kind != belongs_to and value is not None:
                raise ValueError(f"{name} is {kind!r}, so it can't have a {setting}")
        description = inspect.getdoc(function) or ""
        arguments = read_arguments(function, kind)
        if lookup is not None and types(lookup) != types(function):
            raise ValueError(f"{lookup.__name__} needs the same arguments as {name}")
        amount = None
        if spends is not None and kind == "local":
            raise ValueError(f"{name} is 'local', so it can't spend a budget")
        if spends is not None or ask_above is not None:
            amounts = [each for each, annotation in types(function).items() if annotation is Money]
            if len(amounts) != 1:
                setting = "spends" if spends is not None else "ask_above"
                raise ValueError(f"{name} has {setting}=..., so it needs one argument with Money")
            amount = amounts[0]
        return Tool(
            name,
            kind,
            description,
            arguments,
            function,
            key_lifetime,
            lookup,
            late_window,
            spends,
            amount,
            time_limit,
            ask_above,
        )

    return label


def mentions_money(annotation: object) -> bool:
    """Finds it in `Money | None` too. There, a model that writes 220 would mean 0.00022 dollars."""
    return annotation is Money or any(mentions_money(part) for part in get_args(annotation))


def types(function: Callable[..., object]) -> dict[str, object]:
    """The name and the type of each argument."""
    arguments = inspect.signature(function, eval_str=True).parameters.values()
    return {argument.name: argument.annotation for argument in arguments}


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
        annotation = argument.annotation
        if annotation is Money:
            annotation = DOLLARS
        elif mentions_money(annotation):
            raise ValueError(f"{function.__name__} can only use Money alone, for {argument.name}")
        default = ... if argument.default is argument.empty else argument.default
        fields[argument.name] = (annotation, default)
    return create_model(function.__name__, __config__={"extra": "forbid"}, **fields)
