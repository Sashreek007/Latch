"""How a person can help a run that Latch can't go on with by itself."""

from typing import Literal

from latch.core.events import MODEL, ActionSettled, Event, PersonDecided
from latch.core.money import Money
from latch.core.retry import MAX_TRIES
from latch.core.state import RunState


class NoQuestion(Exception):
    """The run doesn't need this kind of help, or somebody else was faster."""


# What a person can say to a run that waits. A cancel is possible too, but that isn't an answer.
Choice = Literal["approve", "refuse", "happened", "did_not_happen", "go_on", "add_money"]


def choices(state: RunState) -> list[Choice]:
    """What the run is waiting for. Nothing means that it doesn't need anybody."""
    if state.approve is not None:
        return ["approve", "refuse"]
    found: list[Choice] = []
    if can_answer(state):
        found.extend(("happened", "did_not_happen"))
    if can_go_on(state):
        found.append("go_on")
    if state.empty is not None and not state.empty.shared:
        found.append("add_money")
    return found


def can_answer(state: RunState) -> bool:
    """Nobody knows if the last action happened, so a person has to find out.

    Not if it was a question to the model. Then a yes wouldn't help, because the reply is lost.
    """
    if state.open_action is None or state.open_action.tool == MODEL:
        return False
    return state.status == "waiting" and state.action_status == "unsure"


def answer(state: RunState, action_id: str, happened: bool) -> list[Event]:
    """Settles the last action. The model is told, and decides what to do next."""
    if not can_answer(state):
        raise NoQuestion(f"Nobody has to find out anything for this run. It's {state.status}.")
    check_name(state, action_id)
    decision = "happened" if happened else "did_not_happen"
    result = "A person looked, and it " + ("happened" if happened else "didn't happen")
    return [
        PersonDecided(decision=decision, action_id=action_id),
        ActionSettled(action_id=action_id, outcome=decision, result=result),
    ]


def approve(state: RunState, action_id: str, seen: str | None = None) -> list[Event]:
    """Says yes to exactly the action that the run waits with.

    `seen` is the fingerprint of what the person has looked at, if that's known.
    """
    if state.approve is None:
        raise NoQuestion(f"This run doesn't wait for a yes. It's {state.status}.")
    check_name(state, action_id)
    if seen not in (None, state.approve):
        raise NoQuestion("This isn't what you've seen any more. Look at it again.")
    return [PersonDecided(decision="approved", action_id=action_id, fingerprint=state.approve)]


def refuse(state: RunState, action_id: str) -> list[Event]:
    """Says no. The model is told, and decides what to do next."""
    if state.approve is None:
        raise NoQuestion(f"This run doesn't wait for a yes. It's {state.status}.")
    check_name(state, action_id)
    result = "A person looked at it and said no. Nothing was sent."
    return [
        PersonDecided(decision="refused", action_id=action_id),
        ActionSettled(action_id=action_id, outcome="refused", result=result),
    ]


def check_name(state: RunState, action_id: str) -> None:
    """Somebody else may have been faster, and now the run waits with an action they didn't see."""
    if state.open_action is None or state.open_action.action_id != action_id:
        raise NoQuestion(f"This run doesn't wait with {action_id} any more. Look at it again.")


def can_go_on(state: RunState) -> bool:
    """Nothing is unsure, or Latch gave up. So it does no harm to let it try again."""
    gave_up = state.failed_tries >= MAX_TRIES
    seen = state.empty is not None or state.trouble is not None  # by now, somebody knows about it
    return state.status == "stopped" or (state.status == "waiting" and (gave_up or seen))


def go_on(state: RunState, add: Money | None = None) -> list[Event]:
    """Gives the run eight more tries, 50 more steps, and maybe more money."""
    if can_answer(state) and state.open_action is not None and not can_go_on(state):
        raise NoQuestion(f"First, somebody has to find out if {state.open_action.tool} happened.")
    if state.approve is not None and state.open_action is not None:
        raise NoQuestion(f"First, somebody has to approve or refuse {state.open_action.tool}.")
    if not can_go_on(state):
        raise NoQuestion(f"This run doesn't have to be continued. It's {state.status}.")
    if add is None:
        return [PersonDecided(decision="go_on")]
    if state.empty is None:
        raise NoQuestion("This run doesn't wait for money, so it can't get more.")
    if state.empty.shared:
        raise NoQuestion(f"All runs share this money. Use: latch budget {state.empty.name} DOLLARS")
    return [PersonDecided(decision="go_on", budget=state.empty.name, added=add)]
