from dataclasses import replace

import pytest

from latch.core.events import (
    MODEL,
    ActionPlanned,
    ActionSent,
    ActionSettled,
    ActionUnsure,
    EmptyBudget,
    PersonDecided,
    RunFinished,
    RunStarted,
    RunStopped,
    RunWaiting,
    TryFailed,
)
from latch.core.money import usd
from latch.core.person import (
    NoQuestion,
    answer,
    approve,
    can_answer,
    can_go_on,
    go_on,
    refuse,
)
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
    assert answer(WAITING, "a1", happened=True) == [
        PersonDecided(decision="happened", action_id="a1"),
        ActionSettled(
            action_id="a1", outcome="happened", result="A person looked, and it happened"
        ),
    ]
    assert answer(WAITING, "a1", happened=False) == [
        PersonDecided(decision="did_not_happen", action_id="a1"),
        ActionSettled(
            action_id="a1", outcome="did_not_happen", result="A person looked, and it didn't happen"
        ),
    ]


def test_after_a_decision_the_run_has_new_tries_and_new_steps() -> None:
    tired = replace(WAITING, failed_tries=8, steps=7, steps_before=3)
    ready = replace(tired, status="ready", failed_tries=0, steps_before=7)
    assert apply(tired, PersonDecided(decision="happened")) == ready
    assert apply(tired, PersonDecided(decision="go_on")) == ready


@pytest.mark.parametrize(
    ("state", "where"),
    [
        (fold(UNSURE), "ready"),  # Latch hasn't even tried to find out by itself
        (fold([*UNSURE[:2], RunWaiting(reason="It failed 8 times")]), "waiting"),  # never sent
        (fold([UNSURE[0], RunWaiting(reason="It failed 8 times")]), "waiting"),
        (fold([UNSURE[0], RunStopped(reason="It wasn't finished after 50 steps")]), "stopped"),
        (fold([UNSURE[0], RunFinished(answer="Done")]), "done"),
    ],
)
def test_without_a_question_there_is_no_answer(state: RunState, where: str) -> None:
    assert not can_answer(state)
    with pytest.raises(NoQuestion, match=f"It's {where}"):
        answer(state, "a1", happened=True)


def test_nobody_can_answer_for_the_model() -> None:
    """The run needs what the model said, and not only that it said something."""
    ask = ActionPlanned(action_id="a1", tool=MODEL, arguments={})
    lost = [ActionSent(action_id="a1"), ActionUnsure(action_id="a1", reason="TimeoutError()")]
    state = fold([STARTED, ask, *lost * 8, RunWaiting(reason="It failed 8 times")])

    assert not can_answer(state)
    with pytest.raises(NoQuestion):
        answer(state, "a1", happened=True)
    assert go_on(state) == GO_ON


SHORT = RunWaiting(reason="No money", empty=EmptyBudget(name="model", shared=False))
ALL_SHORT = RunWaiting(reason="No money", empty=EmptyBudget(name="model", shared=True))


def test_a_person_can_give_a_run_more_money() -> None:
    state = fold([UNSURE[0], SHORT])
    assert can_go_on(state)
    more = PersonDecided(decision="go_on", budget="model", added=usd("0.50"))
    assert go_on(state, usd("0.50")) == [more]
    assert go_on(state) == GO_ON  # maybe the model is cheaper by now
    assert apply(state, more) == fold([UNSURE[0]])  # the money is in a table, not in the state


def test_shared_money_isnt_for_one_run() -> None:
    state = fold([UNSURE[0], ALL_SHORT])
    with pytest.raises(NoQuestion, match="Use: latch budget model DOLLARS"):
        go_on(state, usd("0.50"))
    assert go_on(state) == GO_ON


def test_a_run_that_doesnt_wait_for_money_cant_get_more() -> None:
    for waits in (RunWaiting(reason="It failed 8 times"), RunStopped(reason="50 steps")):
        with pytest.raises(NoQuestion, match="doesn't wait for money"):
            go_on(replace(fold([UNSURE[0], waits]), failed_tries=8), usd("0.50"))


STARTED = UNSURE[0]
GO_ON = [PersonDecided(decision="go_on")]


@pytest.mark.parametrize(
    "state",
    [
        fold([STARTED, RunStopped(reason="It wasn't finished after 50 steps")]),
        fold([STARTED, *[TryFailed(reason="ValueError()")] * 8, RunWaiting(reason="8 times")]),
        replace(WAITING, failed_tries=8),  # a person may also find out if it happened
    ],
)
def test_latch_can_try_again_after_it_gave_up(state: RunState) -> None:
    assert can_go_on(state)
    assert go_on(state) == GO_ON


def test_an_unsure_action_needs_an_answer_first() -> None:
    """Latch would only ask the same question again."""
    for tries in (1, 7):
        state = replace(WAITING, failed_tries=tries)
        assert not can_go_on(state)
        with pytest.raises(NoQuestion, match="First, .* find out if send_email happened"):
            go_on(state)


@pytest.mark.parametrize(
    ("state", "where"),
    [
        (fold([STARTED]), "ready"),
        (fold([STARTED, *[TryFailed(reason="ValueError()")] * 8]), "ready"),
        (fold([STARTED, RunFinished(answer="Done")]), "done"),
    ],
)
def test_other_runs_cant_be_continued(state: RunState, where: str) -> None:
    assert not can_go_on(state)
    with pytest.raises(NoQuestion, match=f"doesn't have to be continued. It's {where}"):
        go_on(state)


REFUND = ActionPlanned(action_id="a1", tool="refund", arguments={"amount": "220.00"})
NEEDS_YES = [STARTED, REFUND, RunWaiting(reason="Above $50.00", approve="9f3a")]


def test_a_yes_is_for_one_exact_action() -> None:
    state = fold(NEEDS_YES)
    [yes] = approve(state, "a1")
    assert yes == PersonDecided(decision="approved", action_id="a1", fingerprint="9f3a")
    after = apply(state, yes)
    assert (after.status, after.approve, after.approved) == ("ready", None, "9f3a")
    assert after.open_action == REFUND  # it still has to be done

    done = ActionSettled(action_id="a1", outcome="happened", result="Refunded")
    again = ActionPlanned(action_id="a2", tool="refund", arguments={"amount": "220.00"})
    assert apply(apply(after, done), again).approved is None  # the same once more needs a new yes


def test_a_yes_still_counts_after_another_decision() -> None:
    [yes] = approve(fold(NEEDS_YES), "a1")
    lost = [ActionSent(action_id="a1"), ActionUnsure(action_id="a1", reason="TimeoutError()")]
    state = fold([*NEEDS_YES, yes, *lost * 8, RunWaiting(reason="It failed 8 times")])
    assert fold([*go_on(state)]).approved is None
    assert apply(state, go_on(state)[0]).approved == "9f3a"


def test_a_no_settles_the_action() -> None:
    result = "A person looked at it and said no. Nothing was sent."
    assert refuse(fold(NEEDS_YES), "a1") == [
        PersonDecided(decision="refused", action_id="a1"),
        ActionSettled(action_id="a1", outcome="refused", result=result),
    ]
    after = fold([*NEEDS_YES, *refuse(fold(NEEDS_YES), "a1")])
    assert (after.status, after.approve, after.approved) == ("ready", None, None)


def test_a_decision_about_an_older_action_doesnt_count() -> None:
    """Somebody saw a1. In the meantime, others have decided it, and now the run waits with a2."""
    for decide in (approve, refuse):
        with pytest.raises(NoQuestion, match="doesn't wait with a0. Look again"):
            decide(fold(NEEDS_YES), "a0")
    with pytest.raises(NoQuestion, match="doesn't wait with a0. Look again"):
        answer(WAITING, "a0", happened=True)


def test_without_a_risky_action_there_is_nothing_to_approve() -> None:
    [yes] = approve(fold(NEEDS_YES), "a1")
    for state in (WAITING, fold([STARTED]), fold([*NEEDS_YES, yes])):
        for decide in (approve, refuse):
            with pytest.raises(NoQuestion, match=f"doesn't wait for a yes. It's {state.status}"):
                decide(state, "a1")


def test_a_risky_action_cant_simply_go_on() -> None:
    assert not can_go_on(fold(NEEDS_YES))
    with pytest.raises(NoQuestion, match="First, somebody has to approve or refuse refund"):
        go_on(fold(NEEDS_YES))
