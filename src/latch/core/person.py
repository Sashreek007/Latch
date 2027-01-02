"""How a person can help a run that Latch can't go on with by itself."""

from latch.core.events import ActionSettled, Event, PersonDecided
from latch.core.retry import MAX_TRIES
from latch.core.state import RunState
from latch.core.steps import MODEL


class NoQuestion(Exception):
    """The run doesn't need this kind of help, or somebody else was faster."""


def can_answer(state: RunState) -> bool:
    """Nobody knows if the last action happened, so a person has to find out.

    Not if it was a question to the model. Then a yes wouldn't help, because the reply is lost.
    """
    if state.open_action is None or state.open_action.tool == MODEL:
        return False
    return state.status == "waiting" and state.action_status == "unsure"


def answer(state: RunState, happened: bool) -> list[Event]:
    """Settles the last action. The model is told, and decides what to do next."""
    if state.open_action is None or not can_answer(state):
        raise NoQuestion(f"Nobody has to find out anything for this run. It's {state.status}.")
    decision = "happened" if happened else "did_not_happen"
    result = "A person looked, and it " + ("happened" if happened else "didn't happen")
    action_id = state.open_action.action_id
    return [
        PersonDecided(decision=decision),
        ActionSettled(action_id=action_id, outcome=decision, result=result),
    ]


def can_go_on(state: RunState) -> bool:
    """Latch gave up, but it does no harm to let it try again."""
    gave_up = state.status == "waiting" and state.failed_tries >= MAX_TRIES
    return gave_up or state.status == "stopped"


def go_on(state: RunState) -> list[Event]:
    """Gives the run five more tries, and 50 more steps."""
    if can_answer(state) and state.open_action is not None and not can_go_on(state):
        raise NoQuestion(f"First, somebody has to find out if {state.open_action.tool} happened.")
    if not can_go_on(state):
        raise NoQuestion(f"This run doesn't have to be continued. It's {state.status}.")
    return [PersonDecided(decision="go_on")]
