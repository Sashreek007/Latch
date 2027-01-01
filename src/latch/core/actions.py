"""Where an action can be, and where it can go from there."""

from typing import Literal

ActionStatus = Literal["planned", "sent", "unsure", "settled"]

MOVES: dict[ActionStatus, list[ActionStatus]] = {
    "planned": ["sent", "settled"],  # settled at once, if nothing has to be sent
    "sent": ["settled", "unsure"],  # there was a clear answer, or there was none
    "unsure": ["settled", "sent"],  # somebody found out, or it's safe to send it again
    "settled": [],  # this is the end
}


class WrongMove(Exception):
    """The action isn't in a place from where it can go there."""


def before(status: ActionStatus) -> list[ActionStatus]:
    """All places from where an action can go to this one."""
    return [start for start, ends in MOVES.items() if status in ends]
