"""What to do if nobody knows whether an action happened. Each kind of tool has its own rule."""

from dataclasses import dataclass
from datetime import datetime
from typing import Literal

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
class AskPerson:
    reason: str


def settle(
    tool: str, kind: Kind, key_until: datetime | None, now: datetime
) -> SendAgain | AskPerson:
    """`key_until` is how long the service remembers the key. It's None if nobody sent one."""
    match kind:
        case "read":
            return SendAgain()
        case "keyed":
            if key_until is not None and now < key_until:
                return SendAgain()
            return AskPerson(f"Nobody knows if {tool} happened, and its key is too old by now")
        case "local" | "lookup" | "blind":
            return AskPerson(f"Nobody knows if {tool} happened")
