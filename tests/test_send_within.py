"""A worker that stood still after it saved "sent" doesn't send any more.

Somebody else may already have asked the service by then, and have sent it again.
"""

from datetime import timedelta
from typing import Any
from uuid import UUID

import pytest
from psycopg import AsyncConnection

from latch.core.actions import Found, NotFound
from latch.core.events import (
    ActionPlanned,
    ActionSent,
    ActionSettled,
    ActionUnsure,
    Event,
    RunFinished,
    RunStarted,
)
from latch.core.settle import Kind
from latch.core.steps import Answer, UseTool
from latch.models.scripted import ScriptedModel
from latch.store.runs import append, history, start
from latch.tools.tool import tool
from latch.worker import loop
from latch.worker.loop import Agent
from tests.helpers import NOON, PretendClock, after, finish

SEND = UseTool(tool="send", arguments={})
TOO_LATE = "It wasn't sent, because the worker stood still for too long"


class Slow:
    """An agent whose worker stands still for this many seconds, each time it has saved "sent"."""

    def __init__(self, kind: Kind, *seconds: float) -> None:
        self.clock = PretendClock()
        self.seconds = list(seconds)
        self.used = 0

        async def find(key: str) -> Found | NotFound:
            self.clock.advance(20)  # this may take as long as it wants
            return NotFound()

        async def send() -> str:
            self.used += 1
            return "Sent"

        async def send_with_key(key: str) -> str:
            return await send()

        send_with_key.__name__ = "send"
        settings: dict[str, Any] = {
            "keyed": {"key_lifetime": timedelta(hours=23)},
            "lookup": {"lookup": find, "late_window": timedelta(minutes=1)},
        }.get(kind, {})
        label = tool(kind=kind, **settings)(send_with_key if settings else send)
        self.agent = Agent("slow", ScriptedModel([SEND, Answer(text="Done")]), [label])

    def saved(self, run_id: UUID, number: int, event: Event) -> None:
        if isinstance(event, ActionSent) and event.action_id == "a2" and self.seconds:
            self.clock.advance(self.seconds.pop(0))


async def start_run(database: AsyncConnection) -> UUID:
    return await start(database, RunStarted(agent="slow", task="Send it"), NOON)


@pytest.mark.parametrize("kind", ["read", "keyed", "lookup", "blind"])
@pytest.mark.parametrize("seconds", [5, 5.001, 3600])
async def test_sends_it_within_five_seconds_or_not_at_all(
    database: AsyncConnection, kind: Kind, seconds: float
) -> None:
    run_id = await start_run(database)
    slow = Slow(kind, seconds)
    await finish(database, slow.clock, slow.agent, saved=slow.saved)

    events = await history(database, run_id)
    if seconds == 5:
        assert slow.used == 1
        assert events[6] == ActionSettled(action_id="a2", outcome="happened", result="Sent")
    else:  # it's certain that nothing was sent, so nobody has to find out
        assert slow.used == 0
        no = ActionSettled(action_id="a2", outcome="did_not_happen", result=TOO_LATE)
        assert events[6] == no
    assert events[-1] == RunFinished(answer="Done")


async def test_the_time_of_saving_counts_too(
    database: AsyncConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Others can see "sent" before this worker knows that it was saved."""
    run_id = await start_run(database)
    slow = Slow("lookup")

    async def slow_append(*args: Any) -> int:
        if isinstance(args[3], ActionSent) and args[3].action_id == "a2":
            slow.clock.advance(6)
        return await append(*args)

    monkeypatch.setattr(loop, "append", slow_append)
    await finish(database, slow.clock, slow.agent)
    assert slow.used == 0
    assert (await history(database, run_id))[5] == ActionSent(action_id="a2", certain_at=after(65))


async def start_unsure(database: AsyncConnection, sent: ActionSent) -> UUID:
    """A run whose first try got no reply."""
    run_id = await start_run(database)
    for event in (
        ActionPlanned(action_id="a2", tool="send", arguments={}),
        sent,
        ActionUnsure(action_id="a2", reason="TimeoutError()"),
    ):
        await append(database, run_id, 0, event, "ready")
    return run_id


async def test_with_a_key_an_earlier_try_may_still_have_happened(
    database: AsyncConnection,
) -> None:
    sent = ActionSent(action_id="a2", key_until=after(23 * 3600))
    run_id = await start_unsure(database, sent)
    slow = Slow("keyed", 6)
    await finish(database, slow.clock, slow.agent, saved=slow.saved)

    [*_, again, unsure] = await history(database, run_id)
    assert again == sent
    assert isinstance(unsure, ActionUnsure)
    assert TOO_LATE in unsure.reason
    assert slow.used == 0


async def test_the_time_begins_after_the_question(database: AsyncConnection) -> None:
    """Asking took 20 seconds here. That isn't standing still."""
    run_id = await start_unsure(database, ActionSent(action_id="a2", certain_at=NOON))
    slow = Slow("lookup")
    await finish(database, slow.clock, slow.agent)

    assert slow.used == 1
    sent = ActionSent(action_id="a2", certain_at=after(20 + 65))
    assert (await history(database, run_id))[4] == sent
