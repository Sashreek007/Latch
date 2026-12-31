from dataclasses import FrozenInstanceError
from typing import Literal

import pytest

from latch.core.events import ActionPlanned, ActionSettled, RunFinished, RunStarted
from latch.core.state import RunState, apply

PLANNED = ActionPlanned(action_id="a2", tool="refund", arguments={"order": 1042})


def test_nobody_can_change_a_state() -> None:
    state = RunState()

    with pytest.raises(FrozenInstanceError):
        state.steps = 1  # pyright: ignore[reportAttributeAccessIssue]


def test_a_started_run_is_ready() -> None:
    started = RunStarted(agent="support", task="My mug arrived broken")

    assert apply(RunState(), started) == RunState(status="ready")


def test_a_planned_action_is_in_progress() -> None:
    before = RunState(steps=1, last_result="A blue mug")

    assert apply(before, PLANNED) == RunState(
        open_action=PLANNED, steps=1, last_result="A blue mug"
    )


@pytest.mark.parametrize("outcome", ["happened", "did_not_happen", "refused"])
def test_a_settled_action_is_a_finished_step(
    outcome: Literal["happened", "did_not_happen", "refused"],
) -> None:
    before = RunState(open_action=PLANNED, steps=1, last_result="A blue mug")
    settled = ActionSettled(action_id="a2", outcome=outcome, result="What came back")

    assert apply(before, settled) == RunState(steps=2, last_result="What came back")


def test_a_finished_run_is_done() -> None:
    before = RunState(steps=2, last_result="Refunded")

    assert apply(before, RunFinished(answer="You got your money back.")) == RunState(
        status="done", steps=2, last_result="Refunded"
    )
