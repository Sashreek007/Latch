"""What a list says about a run."""

from datetime import timedelta
from typing import Literal

import pytest

from latch.core.events import (
    MODEL,
    ActionPlanned,
    ActionSent,
    ActionSettled,
    ActionUnsure,
    Event,
    PersonDecided,
    RunFinished,
    RunStarted,
    SavedEvent,
)
from latch.core.summary import Summary, summarize
from tests.helpers import NOON


def saved(*events: Event | tuple[str, Event]) -> list[SavedEvent]:
    """Ann has saved them, if nothing else is said."""
    pairs = [each if isinstance(each, tuple) else ("Ann", each) for each in events]
    return [
        SavedEvent(number, NOON + timedelta(seconds=number), worker, 1, event)
        for number, (worker, event) in enumerate(pairs, 1)
    ]


STARTED = RunStarted(agent="support", task="Where is it?")
PLANNED = ActionPlanned(action_id="a1", tool="refund", arguments={})
SENT = ActionSent(action_id="a1")
LOST = ActionUnsure(action_id="a1", reason="No reply")
REFUSED = ActionSettled(action_id="a1", outcome="refused", result="No")


def test_says_the_answer() -> None:
    assert summarize(saved(STARTED)) == Summary(None, False, 0, None)
    assert summarize(saved(STARTED, RunFinished(answer="Here"))).answer == "Here"


def test_says_if_a_person_has_helped() -> None:
    assert summarize(saved(STARTED, PersonDecided(decision="go_on"))).helped
    assert not summarize(saved(STARTED, PersonDecided(decision="cancel"))).helped
    both = [PersonDecided(decision="approved"), PersonDecided(decision="cancel")]
    assert summarize(saved(STARTED, *both)).helped


def test_counts_how_often_somebody_took_over() -> None:
    assert summarize(saved(STARTED, PLANNED, SENT, LOST)).taken_over == 0  # Ann is still there
    twice = [("Bob", LOST), ("Bob", SENT), ("Ann", LOST)]
    assert summarize(saved(STARTED, PLANNED, SENT, *twice)).taken_over == 2
    other = [("Bob", PLANNED), SENT]  # that's only the next step, and nobody was lost
    assert summarize(saved(STARTED, *other)).taken_over == 0


@pytest.mark.parametrize(
    ("events", "who"),
    [
        ([PLANNED, SENT, REFUSED], "service"),
        ([PLANNED, REFUSED], None),  # Latch itself, for example because there's no money left
        ([PLANNED, PersonDecided(decision="refused"), REFUSED], "person"),
        ([PLANNED.model_copy(update={"tool": MODEL}), SENT, REFUSED], None),
        ([PLANNED, SENT, REFUSED, PLANNED, REFUSED], "service"),
    ],
)
def test_says_who_said_no(events: list[Event], who: Literal["person", "service"] | None) -> None:
    assert summarize(saved(STARTED, *events)).said_no == who
