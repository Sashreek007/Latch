"""What a list says about a run, worked out from nothing but its events."""

from collections.abc import Sequence
from dataclasses import dataclass
from itertools import pairwise
from typing import Literal

from latch.core.events import (
    MODEL,
    ActionPlanned,
    ActionSent,
    ActionSettled,
    ActionUnsure,
    PersonDecided,
    RunFinished,
    SavedEvent,
)


@dataclass(frozen=True)
class Summary:
    answer: str | None  # None as long as there isn't one
    helped: bool  # a person had to decide something before it could go on
    taken_over: int  # so many times, a worker didn't come back, and another one went on
    said_no: Literal["person", "service"] | None  # to the last action that somebody refused


def summarize(events: Sequence[SavedEvent]) -> Summary:
    answer: str | None = None
    helped, taken_over = False, 0
    said_no: Literal["person", "service"] | None = None
    tool, sent = MODEL, False  # the last action
    for before, this in pairwise(events):
        match this.event:
            case ActionPlanned():
                tool, sent = this.event.tool, False
            case ActionSent():
                sent = True
            case ActionUnsure() if this.worker != before.worker:
                taken_over += 1
            case ActionSettled(outcome="refused") if sent and tool != MODEL:
                said_no = "service"
            case PersonDecided(decision=decision):
                helped = helped or decision != "cancel"
                if decision == "refused":
                    said_no = "person"
            case RunFinished():
                answer = this.event.answer
            case _:
                pass
    return Summary(answer, helped, taken_over, said_no)
