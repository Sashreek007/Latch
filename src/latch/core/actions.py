"""Where an action can be, where it can go from there, and how a tool says no."""

from typing import Literal

ActionStatus = Literal["planned", "sent", "unsure", "settled"]

MOVES: dict[ActionStatus, list[ActionStatus]] = {
    "planned": ["sent", "settled"],  # settled at once, if nothing has to be sent
    "sent": ["settled", "unsure"],  # there was a clear answer, or there was none
    "unsure": ["settled", "sent"],  # somebody found out, or it's safe to send it again
    "settled": [],  # this is the end
}


class DidNotHappen(Exception):
    """A tool raises this if it's certain that nothing was done. The model reads the message."""


class Refused(Exception):
    """A tool raises this if the service clearly said no. The model reads the message."""


class StillUnsure(Exception):
    """The action may have happened, and doing it a second time could do harm."""


class WrongMove(Exception):
    """The action isn't in a place from where it can go there."""


def before(status: ActionStatus) -> list[ActionStatus]:
    """All places from where an action can go to this one."""
    return [start for start, ends in MOVES.items() if status in ends]
