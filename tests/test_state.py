from dataclasses import FrozenInstanceError
from typing import Literal

import pytest

from latch.core.events import (
    ActionPlanned,
    ActionSent,
    ActionSettled,
    RunFinished,
    RunStarted,
    RunStopped,
)
from latch.core.state import RunState, apply, fold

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

    assert apply(before, PLANNED) == RunState(
        open_action=PLANNED, steps=1, last_tool="look_up_order", last_result="A blue mug"
    )


def test_a_sent_action_may_have_happened() -> None:
    before = RunState(open_action=PLANNED, steps=1, last_tool="look_up_order", last_result="A mug")

    assert apply(before, SENT) == RunState(
        open_action=PLANNED, sent=True, steps=1, last_tool="look_up_order", last_result="A mug"
    )


@pytest.mark.parametrize("sent", [True, False])
@pytest.mark.parametrize("outcome", ["happened", "did_not_happen", "refused"])
def test_a_settled_action_is_a_finished_step(
    outcome: Literal["happened", "did_not_happen", "refused"], sent: bool
) -> None:
    before = RunState(
        open_action=PLANNED, sent=sent, steps=1, last_tool="look_up_order", last_result="A mug"
    )
    settled = ActionSettled(action_id="a2", outcome=outcome, result="What came back")

    assert apply(before, settled) == RunState(
        steps=2, last_tool="refund", last_result="What came back"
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


def test_fold_goes_through_all_the_events() -> None:
    events = [STARTED, PLANNED, SENT, SETTLED, FINISHED]

    assert fold(events) == RunState(
        status="done", steps=1, last_tool="refund", last_result="Refunded"
    )


def test_fold_shows_what_was_in_progress() -> None:
    assert fold([STARTED, PLANNED]) == RunState(open_action=PLANNED)
    assert fold([STARTED, PLANNED, SENT]) == RunState(open_action=PLANNED, sent=True)
