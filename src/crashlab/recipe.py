"""What a case is made of, and its name."""

import re
from dataclasses import dataclass
from typing import Literal, get_args

from pydantic import TypeAdapter

from latch.core.settle import Kind

# What happens to the first request. All later ones go through.
Fate = Literal[
    "ok",
    "request-lost",
    "reply-lost",
    "late",
    "refused",  # the service says no
    "not-sent",  # the tool knows for certain that nothing has left this computer
]

# What else is special.
Twist = Literal[
    "plain",  # nothing
    "asks",  # a person has to say yes to the payment
    "changed",  # and after the yes, somebody changes the amount
    "tight",  # there's only money for two questions to the model and for one payment
    "twice",  # the model wants to pay two times, the same amount
]

KINDS: tuple[Kind, ...] = get_args(Kind)
FATES: tuple[Fate, ...] = get_args(Fate)
TWISTS: tuple[Twist, ...] = get_args(Twist)


@dataclass(frozen=True)
class Case:
    """A recipe. The same one always gives the same story."""

    kind: Kind
    fate: Fate = "ok"
    twist: Twist = "plain"
    crashes: tuple[int, ...] = ()  # the places where the worker dies
    cancel: int | None = None  # the place where a person cancels the run
    freeze: int | None = None  # the place where it freezes, until another one has gone on

    def __str__(self) -> str:
        """Its name says everything about it, so it can be played again."""
        words = [self.kind, self.fate, self.twist, *(f"crash{place}" for place in self.crashes)]
        if self.cancel is not None:
            words.append(f"cancel{self.cancel}")
        if self.freeze is not None:
            words.append(f"freeze{self.freeze}")
        return "/".join(words)


PARTS = re.compile(r"([a-z]+)/([a-z-]+)/([a-z]+)((?:/crash\d+)*)(?:/cancel(\d+))?(?:/freeze(\d+))?")


def from_name(name: str) -> Case:
    """The case with this name. If there can't be one, it's a ValueError."""
    parts = PARTS.fullmatch(name)
    if parts is None:
        raise ValueError(f"{name!r} isn't a case. They look like {Case('keyed', crashes=(14,))}")
    kind, fate, twist, crashes, cancel, freeze = parts.groups()
    return TypeAdapter(Case).validate_python(
        {
            "kind": kind,
            "fate": fate,
            "twist": twist,
            "crashes": re.findall(r"\d+", crashes),
            "cancel": cancel,
            "freeze": freeze,
        }
    )
