"""What to do if nobody knows whether an action happened. Each kind of tool has its own rule."""

from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from latch.core.state import RunState

# If Latch sent something and got no reply, how can it find out what happened?
Kind = Literal[
    "read",  # it only looks, so Latch can simply do it again
    "local",  # it writes to the database that Latch uses too, so both are saved together
    "keyed",  # the service recognizes a repeat by its key
    "lookup",  # the service can be asked, with the lookup function
    "blind",  # only a person can find out
]


@dataclass(frozen=True)
class SendAgain:
    """It can't do any harm."""


@dataclass(frozen=True)
class WaitUntil:
    """The request could still arrive before this, so "not found" might only mean "not yet"."""

    time: datetime


@dataclass(frozen=True)
class LookUp:
    """Ask the service. If it doesn't know about the action, it's safe to send it again."""


@dataclass(frozen=True)
class AskPerson:
    reason: str


def settle(
    tool: str, kind: Kind, state: RunState, now: datetime
) -> SendAgain | WaitUntil | LookUp | AskPerson:
    """The state says what the last try has promised, in `key_until` or `certain_at`.

    They are None if the tool had another kind then. So the service has never seen a key.
    """
    match kind:
        case "read":
            return SendAgain()
        case "keyed":
            if state.key_until is not None and now < state.key_until:
                return SendAgain()
            return AskPerson(f"Nobody knows if {tool} happened, and its key is too old by now")
        case "lookup" if state.certain_at is not None:
            return LookUp() if now >= state.certain_at else WaitUntil(state.certain_at)
        case "local" | "lookup" | "blind":
            return AskPerson(f"Nobody knows if {tool} happened")
