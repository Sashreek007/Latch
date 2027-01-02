from datetime import timedelta

import pytest

from latch.core.settle import AskPerson, Kind, SendAgain, settle
from tests.helpers import NOON

SOON = NOON + timedelta(microseconds=1)


def test_looking_twice_does_no_harm() -> None:
    assert settle("look_up", "read", key_until=None, now=NOON) == SendAgain()


def test_a_key_works_until_the_service_forgets_it() -> None:
    assert settle("refund", "keyed", key_until=SOON, now=NOON) == SendAgain()
    too_old = AskPerson("Nobody knows if refund happened, and its key is too old by now")
    assert settle("refund", "keyed", key_until=NOON, now=NOON) == too_old
    assert settle("refund", "keyed", key_until=NOON, now=SOON) == too_old


def test_a_tool_that_became_keyed_later_never_sent_a_key() -> None:
    assert isinstance(settle("refund", "keyed", key_until=None, now=NOON), AskPerson)


@pytest.mark.parametrize("kind", ["local", "lookup", "blind"])
def test_for_the_others_a_person_has_to_look(kind: Kind) -> None:
    ask = AskPerson("Nobody knows if send happened")
    assert settle("send", kind, key_until=None, now=NOON) == ask
    assert settle("send", kind, key_until=SOON, now=NOON) == ask  # it had a key before
