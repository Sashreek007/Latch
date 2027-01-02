import json
from datetime import UTC, datetime

import pytest
from pydantic import ValidationError

from latch.core.events import (
    ActionPlanned,
    ActionSent,
    ActionSettled,
    ActionUnsure,
    EmptyBudget,
    Event,
    PersonDecided,
    RunFinished,
    RunStarted,
    RunStopped,
    RunWaiting,
    ToolDescription,
    TryFailed,
    from_json,
    to_json,
)
from latch.core.money import Money

STARTED = RunStarted(agent="support", task="My mug arrived broken")
EVENTS = [
    STARTED,
    STARTED.model_copy(
        update={
            "instructions": "Be kind",
            "tools": [
                ToolDescription(
                    name="look", description="", arguments={"properties": {"order": {"min": 1}}}
                )
            ],
        }
    ),
    ActionPlanned(action_id="a1", tool="look_up_order", arguments={"order": 1042}),
    ActionPlanned(action_id="a2", tool="odd", arguments={"a": [1.5, None, {"b": True}]}),
    ActionSent(action_id="a1"),
    ActionSent(action_id="a1", key_until=datetime(2030, 1, 1, 12, 30, 0, 5, tzinfo=UTC)),
    ActionSent(action_id="a1", certain_at=datetime(2030, 1, 1, 12, 30, 0, 5, tzinfo=UTC)),
    ActionSettled(action_id="a1", outcome="happened", result='He said "thanks" 💙\n'),
    ActionUnsure(action_id="a1", reason="TimeoutError()"),
    TryFailed(reason="ValueError()"),
    RunWaiting(reason="It failed 8 times"),
    RunWaiting(reason="No money", empty=EmptyBudget(name="model", shared=True)),
    PersonDecided(decision="did_not_happen"),
    PersonDecided(decision="go_on"),
    PersonDecided(decision="go_on", budget="model", added=Money(1), by="Ann"),
    RunFinished(answer=""),
    RunStopped(reason="It wasn't finished"),
]


@pytest.mark.parametrize("event", EVENTS)
def test_comes_back_from_json_the_same(event: Event) -> None:
    assert from_json(to_json(event)) == event


@pytest.mark.parametrize("event", EVENTS)
def test_refuses_an_extra_field(event: Event) -> None:
    text = json.dumps({**json.loads(to_json(event)), "mood": "good"})

    with pytest.raises(ValidationError):
        from_json(text)


@pytest.mark.parametrize(
    "text",
    [
        pytest.param('{"type": "run_paused"}', id="unknown event"),
        pytest.param('{"agent": "support", "task": "Help"}', id="no type"),
        pytest.param('{"type": "run_started", "agent": "support"}', id="missing field"),
        pytest.param('{"type": "run_finished", "answer": 7}', id="wrong type"),
        pytest.param('{"type": "run_fini', id="cut off"),
    ],
)
def test_refuses_bad_json(text: str) -> None:
    with pytest.raises(ValidationError):
        from_json(text)


def test_refuses_a_number_that_json_cannot_hold() -> None:
    with pytest.raises(ValidationError):
        ActionPlanned(action_id="a1", tool="refund", arguments={"amount": float("nan")})


@pytest.mark.parametrize("odd", ["\x00", "\ud83d"], ids=["zero", "half an emoji"])
def test_odd_characters_are_replaced_in_arguments_too(odd: str) -> None:
    bad, good = f"a{odd}b", "a�b"
    planned = ActionPlanned(action_id="a1", tool=bad, arguments={bad: [1, bad, {bad: [bad]}]})

    assert planned.tool == good
    assert planned.arguments == {good: [1, good, {good: [good]}]}
    assert from_json(to_json(planned)) == planned
    assert ActionUnsure(action_id="a1", reason=bad).reason == good


def test_an_old_event_still_works() -> None:
    old = '{"type": "run_started", "agent": "support", "task": "My mug arrived broken"}'
    assert from_json(old) == STARTED  # without instructions, tools and budgets
    old = '{"type": "action_settled", "action_id": "a1", "outcome": "happened", "result": "Hi"}'
    assert from_json(old) == ActionSettled(action_id="a1", outcome="happened", result="Hi")
    old = '{"type": "run_waiting", "reason": "It failed 8 times"}'
    assert from_json(old) == RunWaiting(reason="It failed 8 times")
    old = '{"type": "person_decided", "decision": "go_on"}'
    assert from_json(old) == PersonDecided(decision="go_on")
    assert from_json('{"type": "action_sent", "action_id": "a1"}') == ActionSent(action_id="a1")


def test_cannot_be_changed() -> None:
    with pytest.raises(ValidationError):
        STARTED.task = "Something else"  # pyright: ignore[reportAttributeAccessIssue]
