from datetime import timedelta

import pytest

from latch.core.settle import AskPerson, Kind, LookUp, SendAgain, WaitUntil, settle
from latch.core.state import RunState
from tests.helpers import NOON

SOON = NOON + timedelta(microseconds=1)
NEVER = RunState()  # the tool had no key when it was sent


def test_looking_twice_does_no_harm() -> None:
    assert settle("look_up", "read", NEVER, now=NOON) == SendAgain()


def test_a_key_works_until_the_service_forgets_it() -> None:
    assert settle("refund", "keyed", RunState(key_until=SOON), now=NOON) == SendAgain()
    too_old = AskPerson("Nobody knows if refund happened, and its key is too old by now")
    assert settle("refund", "keyed", RunState(key_until=NOON), now=NOON) == too_old
    assert settle("refund", "keyed", RunState(key_until=NOON), now=SOON) == too_old


def test_the_service_is_asked_when_nothing_can_arrive_any_more() -> None:
    assert settle("ship", "lookup", RunState(certain_at=SOON), now=NOON) == WaitUntil(SOON)
    assert settle("ship", "lookup", RunState(certain_at=NOON), now=NOON) == LookUp()
    assert settle("ship", "lookup", RunState(certain_at=NOON), now=SOON) == LookUp()


def test_a_service_that_never_got_a_key_cant_be_asked_for_it() -> None:
    """Somebody has changed the tool's kind since the last try."""
    had_certain_at, had_key_until = RunState(certain_at=NOON), RunState(key_until=SOON)
    for before in (NEVER, had_certain_at):
        assert isinstance(settle("refund", "keyed", before, now=NOON), AskPerson)
    for before in (NEVER, had_key_until):
        assert isinstance(settle("ship", "lookup", before, now=NOON), AskPerson)


@pytest.mark.parametrize("kind", ["local", "blind"])
def test_for_the_others_a_person_has_to_look(kind: Kind) -> None:
    ask = AskPerson("Nobody knows if send happened")
    for before in (NEVER, RunState(key_until=SOON), RunState(certain_at=NOON)):
        assert settle("send", kind, before, now=NOON) == ask
