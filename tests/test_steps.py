import pytest

from latch.core.events import ActionPlanned, ActionSettled, Event, RunFinished, RunStarted
from latch.core.state import fold
from latch.core.steps import MODEL, Answer, Do, Finish, Plan, UseTool, next_step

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
    assert next_step(fold([STARTED, ASK])) == Do(ASK)
    assert next_step(fold([STARTED, *ended(ASK, WANTS_LOOK_UP), LOOK_UP])) == Do(LOOK_UP)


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
