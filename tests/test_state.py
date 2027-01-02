from dataclasses import FrozenInstanceError, replace

import pytest

from latch.core.actions import ActionStatus
from latch.core.events import (
    MODEL,
    ActionPlanned,
    ActionSent,
    ActionSettled,
    ActionUnsure,
    Hold,
    Outcome,
    PersonDecided,
    RunFinished,
    RunStarted,
    RunStopped,
    RunWaiting,
    TryFailed,
)
from latch.core.money import Money
from latch.core.state import RunState, apply, fold
from tests.helpers import NOON

STARTED = RunStarted(agent="support", task="My mug arrived broken")
PLANNED = ActionPlanned(action_id="a2", tool="refund", arguments={"order": 1042})
SENT = ActionSent(action_id="a2")
SETTLED = ActionSettled(action_id="a2", outcome="happened", result="Refunded")
FINISHED = RunFinished(answer="You got your money back.")


def test_nobody_can_change_a_state() -> None:
    state = RunState()

    with pytest.raises(FrozenInstanceError):
        state.steps = 1  # pyright: ignore[reportAttributeAccessIssue]


def test_a_started_run_is_ready() -> None:
    assert apply(RunState(), STARTED) == RunState(status="ready")


def test_a_planned_action_is_in_progress() -> None:
    before = RunState(steps=1, last_tool="look_up_order", last_result="A blue mug")

    assert apply(before, PLANNED) == replace(before, open_action=PLANNED, action_status="planned")


def test_a_sent_action_may_have_happened() -> None:
    planned = RunState(open_action=PLANNED, action_status="planned", steps=1)
    unsure = replace(planned, action_status="unsure")

    for before in (unsure, planned):
        assert apply(before, SENT) == replace(planned, action_status="sent")


def test_an_unsure_action_is_not_a_finished_step() -> None:
    sent = RunState(open_action=PLANNED, action_status="sent", steps=1, last_tool="look_up_order")
    unsure = ActionUnsure(action_id="a2", reason="TimeoutError()")

    assert apply(sent, unsure) == replace(
        sent, action_status="unsure", failed_tries=1, last_problem=unsure.reason
    )


@pytest.mark.parametrize("status", ["sent", "unsure", "planned"])
@pytest.mark.parametrize("outcome", ["refused", "did_not_happen", "happened"])
def test_a_settled_action_is_a_finished_step(outcome: Outcome, status: ActionStatus) -> None:
    before = RunState(
        open_action=PLANNED,
        action_status=status,
        steps=1,
        last_tool="look_up_order",
        last_outcome="happened" if outcome == "refused" else "refused",
        last_result="A mug",
    )
    settled = ActionSettled(action_id="a2", outcome=outcome, result="What came back")

    assert apply(before, settled) == RunState(
        steps=2, last_tool="refund", last_outcome=outcome, last_result="What came back"
    )


def test_a_finished_run_is_done() -> None:
    before = RunState(steps=2, last_tool="refund", last_result="Refunded")

    assert apply(before, FINISHED) == RunState(
        status="done", steps=2, last_tool="refund", last_result="Refunded"
    )


def test_a_stopped_run_is_not_done() -> None:
    before = RunState(steps=50, last_tool="look_up_order", last_result="A blue mug")

    assert apply(before, RunStopped(reason="It wasn't finished")) == RunState(
        status="stopped", steps=50, last_tool="look_up_order", last_result="A blue mug"
    )


def test_a_failed_try_leaves_the_action_where_it_was() -> None:
    planned = RunState(open_action=PLANNED, action_status="planned", failed_tries=2)

    assert apply(planned, TryFailed(reason="No table")) == replace(
        planned, failed_tries=3, last_problem="No table"
    )


def test_a_waiting_run_is_not_ready() -> None:
    planned = RunState(open_action=PLANNED, action_status="unsure", failed_tries=5)

    assert apply(planned, RunWaiting(reason="It failed")) == replace(planned, status="waiting")


def test_the_last_try_says_how_long_the_key_works() -> None:
    planned = RunState(open_action=PLANNED, action_status="planned")
    with_key = ActionSent(action_id="a2", key_until=NOON)

    assert apply(planned, with_key) == replace(planned, action_status="sent", key_until=NOON)
    assert apply(replace(planned, key_until=NOON), SENT).key_until is None


def test_the_last_try_says_when_it_cant_arrive_any_more() -> None:
    planned = RunState(open_action=PLANNED, action_status="planned")
    with_window = ActionSent(action_id="a2", certain_at=NOON)

    assert apply(planned, with_window) == replace(planned, action_status="sent", certain_at=NOON)
    assert apply(replace(planned, certain_at=NOON), SENT).certain_at is None


TEN = Hold(budget="model", amount=Money(10))


@pytest.mark.parametrize(("cost", "too_much"), [(None, False), (10, False), (11, True)])
def test_remembers_if_it_was_more_than_what_was_held(cost: Money | None, too_much: bool) -> None:
    sent = [ActionSent(action_id="a2", hold=TEN), ActionUnsure(action_id="a2", reason="?"), SENT]
    settled = SETTLED.model_copy(update={"cost": cost})
    state = fold([STARTED, PLANNED, *sent, settled])  # the second try uses the same money
    reason = "refund cost $0.000011, and only $0.00001 was held"
    assert state.trouble == (reason if too_much else None)

    assert apply(state, PersonDecided(decision="go_on")).trouble is None


@pytest.mark.parametrize(("tool", "outcome"), [(MODEL, "happened"), ("refund", "refused")])
def test_only_a_no_from_the_model_is_trouble(tool: str, outcome: Outcome) -> None:
    def after(tool: str, outcome: Outcome) -> RunState:
        planned = ActionPlanned(action_id="a2", tool=tool, arguments={})
        settled = ActionSettled(action_id="a2", outcome=outcome, result="I can't help with that")
        return fold([STARTED, planned, SENT, settled])

    assert after(MODEL, "refused").trouble == "The model gave no answer. I can't help with that"
    assert after(tool, outcome).trouble is None


def test_fold_goes_through_all_the_events() -> None:
    events = [STARTED, PLANNED, SENT, SETTLED, FINISHED]

    assert fold(events) == RunState(
        status="done",
        steps=1,
        last_tool="refund",
        last_outcome="happened",
        last_result="Refunded",
    )


def test_fold_shows_what_was_in_progress() -> None:
    planned = RunState(open_action=PLANNED, action_status="planned")

    assert fold([STARTED, PLANNED]) == planned
    assert fold([STARTED, PLANNED, SENT]) == replace(planned, action_status="sent")
