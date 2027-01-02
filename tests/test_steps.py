from dataclasses import replace

import pytest

from latch.core.events import (
    MODEL,
    ActionPlanned,
    ActionSent,
    ActionSettled,
    ActionUnsure,
    Event,
    Outcome,
    PersonDecided,
    RunFinished,
    RunStarted,
    RunStopped,
    RunWaiting,
    TryFailed,
)
from latch.core.state import RunState, fold
from latch.core.steps import (
    Answer,
    Do,
    Doubt,
    Finish,
    Plan,
    Stop,
    UseTool,
    Wait,
    next_step,
)

STARTED = RunStarted(agent="support", task="My mug arrived broken")
ASK = ActionPlanned(action_id="a1", tool=MODEL, arguments={})
WANTS_LOOK_UP = UseTool(tool="look_up_order", arguments={"order": 1042}).model_dump_json()
LOOK_UP = ActionPlanned(action_id="a2", tool="look_up_order", arguments={"order": 1042})
ANSWER = Answer(text="A new mug is on its way.").model_dump_json()


def ended(action: ActionPlanned, result: str, outcome: Outcome = "happened") -> list[Event]:
    """The action was planned, and this came back."""
    return [action, ActionSettled(action_id=action.action_id, outcome=outcome, result=result)]


def test_a_new_run_asks_the_model() -> None:
    assert next_step(fold([STARTED])) == Plan(MODEL, {})


def test_a_planned_action_gets_done() -> None:
    assert next_step(fold([STARTED, ASK])) == Do(ASK, unsure=False)
    asked = [STARTED, ASK, ActionSent(action_id="a1"), *ended(ASK, WANTS_LOOK_UP)[1:]]
    assert next_step(fold([*asked, LOOK_UP])) == Do(LOOK_UP, unsure=False)


def test_a_sent_action_without_a_result_is_unsure() -> None:
    sent = [STARTED, ASK, ActionSent(action_id="a1")]
    assert next_step(fold(sent)) == Doubt("a1")
    assert next_step(replace(fold(sent), steps=50)) == Doubt("a1")

    unsure = [*sent, ActionUnsure(action_id="a1", reason="TimeoutError()")]
    assert next_step(fold(unsure)) == Do(ASK, unsure=True)


def test_the_tool_the_model_wants_gets_planned() -> None:
    state = fold([STARTED, *ended(ASK, WANTS_LOOK_UP)])

    assert next_step(state) == Plan("look_up_order", {"order": 1042})


# The second text looks like an answer from the model, but it came from the tool.
@pytest.mark.parametrize("result", ["A blue mug", ANSWER])
def test_a_result_goes_back_to_the_model(result: str) -> None:
    state = fold([STARTED, *ended(ASK, WANTS_LOOK_UP), *ended(LOOK_UP, result)])

    assert next_step(state) == Plan(MODEL, {})


@pytest.mark.parametrize("outcome", ["refused", "did_not_happen"])
def test_the_model_decides_what_to_do_after_a_no(outcome: Outcome) -> None:
    no = ActionSettled(action_id="a2", outcome=outcome, result="No such order")
    wanted = [STARTED, *ended(ASK, WANTS_LOOK_UP), LOOK_UP, ActionSent(action_id="a2")]
    assert next_step(fold([*wanted, no])) == Plan(MODEL, {})


def test_if_the_model_says_no_a_person_decides() -> None:
    no = ActionSettled(action_id="a1", outcome="refused", result="I can't help with that")
    asked = [STARTED, ASK, ActionSent(action_id="a1"), no]
    wait = Wait("The model gave no answer. I can't help with that")
    assert next_step(fold(asked)) == wait

    waits = [RunWaiting(reason=wait.reason), PersonDecided(decision="go_on")]
    assert next_step(fold([*asked, *waits])) == Plan(MODEL, {})


def test_an_answer_finishes_the_run() -> None:
    state = fold([STARTED, *ended(ASK, ANSWER)])

    assert next_step(state) == Finish("A new mug is on its way.")


def test_a_finished_run_has_nothing_left_to_do() -> None:
    state = fold([STARTED, *ended(ASK, ANSWER), RunFinished(answer="A new mug is on its way.")])

    assert next_step(state) is None


AFTER_THE_MODEL = RunState(last_tool=MODEL, last_outcome="happened", last_result=WANTS_LOOK_UP)
AFTER_THE_TOOL = RunState(
    last_tool="look_up_order", last_outcome="happened", last_result="A blue mug"
)
AFTER_A_NO = replace(AFTER_THE_MODEL, last_outcome="refused")


@pytest.mark.parametrize(
    "before", [AFTER_THE_MODEL, AFTER_THE_TOOL, AFTER_A_NO], ids=["model", "tool", "no"]
)
def test_a_run_is_stopped_after_50_steps(before: RunState) -> None:
    assert isinstance(next_step(replace(before, steps=49)), Plan)
    assert next_step(replace(before, steps=50)) == Stop("It wasn't finished after 50 steps")
    assert next_step(replace(before, steps=51)) == Stop("It wasn't finished after 51 steps")

    helped = replace(before, steps_before=51)  # a person lets it go on
    assert isinstance(next_step(replace(helped, steps=100)), Plan)
    assert next_step(replace(helped, steps=101)) == Stop("It wasn't finished after 101 steps")


def test_the_last_step_still_counts() -> None:
    answered = replace(AFTER_THE_MODEL, steps=50, last_result=ANSWER)
    assert next_step(answered) == Finish("A new mug is on its way.")

    # It's already planned, so we first have to know how it ends.
    planned = replace(AFTER_THE_MODEL, steps=50, open_action=LOOK_UP, action_status="planned")
    assert next_step(planned) == Do(LOOK_UP, unsure=False)


def test_a_person_has_to_help_after_eight_tries() -> None:
    failed = TryFailed(reason="No table")
    lost = ActionUnsure(action_id="a1", reason="TimeoutError()")
    sent = ActionSent(action_id="a1")

    assert next_step(fold([STARTED, ASK, *[failed] * 7])) == Do(ASK, unsure=False)
    wait = Wait("It failed 8 times. The last time: No table")
    assert next_step(fold([STARTED, ASK, *[failed] * 8])) == wait
    assert next_step(fold([STARTED, ASK, *[failed] * 9])) == wait
    both = [STARTED, ASK, *[sent, lost] * 6, failed]
    assert next_step(fold(both)) == Do(ASK, unsure=True)
    assert next_step(fold([*both, failed])) == wait
    assert next_step(fold([STARTED, ASK, *[sent, lost] * 8])) == Wait(
        "It failed 8 times. The last time: TimeoutError()"
    )


def test_every_success_gives_eight_new_tries() -> None:
    seven = [TryFailed(reason="No table")] * 7
    planned: list[Event] = [STARTED, *seven, ASK, *seven]
    assert next_step(fold(planned)) == Do(ASK, unsure=False)

    answered = [*planned, *ended(ASK, WANTS_LOOK_UP)[1:], *seven]
    assert next_step(fold(answered)) == Plan("look_up_order", {"order": 1042})


def test_waits_if_a_person_has_to_see_something() -> None:
    dear = "model cost $0.25, and only $0.10 was held"
    for before in (AFTER_THE_MODEL, AFTER_THE_TOOL):
        assert next_step(replace(before, trouble=dear)) == Wait(dear)
    finished = replace(AFTER_THE_MODEL, last_result=ANSWER, trouble=dear)
    assert isinstance(next_step(finished), Finish)  # there's nothing left to pay for


def test_a_waiting_run_has_nothing_left_to_do() -> None:
    assert next_step(fold([STARTED, ASK, RunWaiting(reason="Nobody knows")])) is None


def test_a_stopped_run_has_nothing_left_to_do() -> None:
    state = fold([STARTED, *ended(ASK, ANSWER), RunStopped(reason="It wasn't finished")])

    assert next_step(state) is None
