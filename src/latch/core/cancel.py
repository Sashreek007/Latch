"""How a run ends that nobody wants any more.

A person only asks it to stop (P28, cooperative cancellation). What was sent can't be taken back, so
it goes on until nobody has to wonder any more how that ended.
"""

from latch.core.events import MODEL, ActionSettled, Event, PersonDecided, RunCancelled
from latch.core.person import NoQuestion
from latch.core.state import RunState


def cancel(state: RunState) -> list[Event]:
    """Only the wish, if something was sent. Then a worker has to find out first how it ended."""
    if state.status in ("done", "cancelled"):
        raise NoQuestion(f"It's too late to cancel this run. It's {state.status}.")
    if state.cancel_asked and state.status == "ready":
        raise NoQuestion("Somebody has cancelled this run already. It ends as soon as it can.")
    return [PersonDecided(decision="cancel"), *ending(state)]


def ending(state: RunState) -> list[Event]:
    """The last events of a cancelled run. There are none yet if something may have happened."""
    action = state.open_action
    if action is None:
        return [RunCancelled()]
    if state.action_status == "planned":
        result, cost = "The run was cancelled. Nothing was sent.", None
    elif action.tool == MODEL and state.action_status == "unsure":
        # Asking again would only cost more. What was held for it may be gone, so it counts.
        result, cost = "The run was cancelled, so nobody needs the answer.", state.held
    else:
        return []
    settled = ActionSettled(action_id=action.action_id, outcome="refused", result=result, cost=cost)
    return [settled, RunCancelled()]
