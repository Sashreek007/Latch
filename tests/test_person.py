from dataclasses import replace

import pytest

from latch.core.events import (
    ActionPlanned,
    ActionSent,
    ActionSettled,
    ActionUnsure,
    PersonDecided,
    RunFinished,
    RunStarted,
    RunStopped,
    RunWaiting,
)
from latch.core.person import NoQuestion, answer, can_answer
from latch.core.state import RunState, apply, fold

EMAIL = ActionPlanned(action_id="a1", tool="send_email", arguments={"order": 1042})
UNSURE = [
    RunStarted(agent="emails", task="My mug arrived broken"),
    EMAIL,
    ActionSent(action_id="a1"),
    ActionUnsure(action_id="a1", reason="TimeoutError()"),
]
WAITING = fold([*UNSURE, RunWaiting(reason="Nobody knows if send_email happened")])


def test_an_answer_settles_the_action() -> None:
    assert can_answer(WAITING)
    assert answer(WAITING, happened=True) == [
        PersonDecided(decision="happened"),
        ActionSettled(
            action_id="a1", outcome="happened", result="A person looked, and it happened"
        ),
    ]
    assert answer(WAITING, happened=False) == [
        PersonDecided(decision="did_not_happen"),
        ActionSettled(
            action_id="a1", outcome="did_not_happen", result="A person looked, and it didn't happen"
        ),
    ]


def test_after_a_decision_the_run_is_ready_and_has_five_new_tries() -> None:
    tired = replace(WAITING, failed_tries=5)
    ready = replace(tired, status="ready", failed_tries=0)
    assert apply(tired, PersonDecided(decision="happened")) == ready


@pytest.mark.parametrize(
    ("state", "where"),
    [
        (fold(UNSURE), "ready"),  # Latch hasn't even tried to find out by itself
        (fold([*UNSURE[:2], RunWaiting(reason="It failed 5 times")]), "waiting"),  # never sent
        (fold([UNSURE[0], RunWaiting(reason="It failed 5 times")]), "waiting"),
        (fold([UNSURE[0], RunStopped(reason="It wasn't finished after 50 steps")]), "stopped"),
        (fold([UNSURE[0], RunFinished(answer="Done")]), "done"),
    ],
)
def test_without_a_question_there_is_no_answer(state: RunState, where: str) -> None:
    assert not can_answer(state)
    with pytest.raises(NoQuestion, match=f"It's {where}"):
        answer(state, happened=True)
