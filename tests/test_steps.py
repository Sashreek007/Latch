from dataclasses import replace

import pytest

from latch.core.events import (
    ActionPlanned,
    ActionSent,
    ActionSettled,
    Event,
    RunFinished,
    RunStarted,
    RunStopped,
)
from latch.core.state import RunState, fold
from latch.core.steps import MODEL, Answer, Do, Finish, Plan, Stop, UseTool, next_step

STARTED = RunStarted(agent="support", task="My mug arrived broken")
ASK = ActionPlanned(action_id="a1", tool=MODEL, arguments={})
WANTS_LOOK_UP = UseTool(tool="look_up_order", arguments={"order": 1042}).model_dump_json()
LOOK_UP = ActionPlanned(action_id="a2", tool="look_up_order", arguments={"order": 1042})
ANSWER = Answer(text="A new mug is on its way.").model_dump_json()


def ended(action: ActionPlanned, result: str) -> list[Event]:
    """The action was planned, and this came back."""
    return [action, ActionSettled(action_id=action.action_id, outcome="happened", result=result)]


def test_a_new_run_asks_the_model() -> None:
    assert next_step(fold([STARTED])) == Plan(MODEL, {})


def test_a_planned_action_gets_done() -> None:
    assert next_step(fold([STARTED, ASK])) == Do(ASK, sent=False)
    asked = [STARTED, ASK, ActionSent(action_id="a1"), *ended(ASK, WANTS_LOOK_UP)[1:]]
    assert next_step(fold([*asked, LOOK_UP])) == Do(LOOK_UP, sent=False)


def test_the_next_worker_knows_that_an_action_was_sent() -> None:
    assert next_step(fold([STARTED, ASK, ActionSent(action_id="a1")])) == Do(ASK, sent=True)


def test_the_tool_the_model_wants_gets_planned() -> None:
    state = fold([STARTED, *ended(ASK, WANTS_LOOK_UP)])

    assert next_step(state) == Plan("look_up_order", {"order": 1042})


# The second text looks like an answer from the model, but it came from the tool.
@pytest.mark.parametrize("result", ["A blue mug", ANSWER])
def test_a_result_goes_back_to_the_model(result: str) -> None:
    state = fold([STARTED, *ended(ASK, WANTS_LOOK_UP), *ended(LOOK_UP, result)])

    assert next_step(state) == Plan(MODEL, {})


def test_an_answer_finishes_the_run() -> None:
    state = fold([STARTED, *ended(ASK, ANSWER)])

    assert next_step(state) == Finish("A new mug is on its way.")


def test_a_finished_run_has_nothing_left_to_do() -> None:
    state = fold([STARTED, *ended(ASK, ANSWER), RunFinished(answer="A new mug is on its way.")])

    assert next_step(state) is None


AFTER_THE_MODEL = RunState(last_tool=MODEL, last_result=WANTS_LOOK_UP)
AFTER_THE_TOOL = RunState(last_tool="look_up_order", last_result="A blue mug")


@pytest.mark.parametrize("before", [AFTER_THE_MODEL, AFTER_THE_TOOL], ids=["model", "tool"])
def test_a_run_is_stopped_after_50_steps(before: RunState) -> None:
    assert isinstance(next_step(replace(before, steps=49)), Plan)
    assert next_step(replace(before, steps=50)) == Stop("It wasn't finished after 50 steps")
    assert next_step(replace(before, steps=51)) == Stop("It wasn't finished after 50 steps")


def test_the_last_step_still_counts() -> None:
    answered = RunState(steps=50, last_tool=MODEL, last_result=ANSWER)
    assert next_step(answered) == Finish("A new mug is on its way.")

    # It's already planned, so we first have to know how it ends.
    planned = replace(AFTER_THE_MODEL, steps=50, open_action=LOOK_UP)
    assert next_step(planned) == Do(LOOK_UP, sent=False)


def test_a_stopped_run_has_nothing_left_to_do() -> None:
    state = fold([STARTED, *ended(ASK, ANSWER), RunStopped(reason="It wasn't finished")])

    assert next_step(state) is None
