"""Three customers of the mug shop, from their message to what the services really did.

Normally the model follows a script. With `ASK_CLAUDE=yes uv run pytest tests/test_stories.py`, the
same stories are told again with the real one. That needs a sign-in, and costs about 5 cents.
"""

import os
from collections.abc import Iterator, Sequence
from contextlib import ExitStack
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any
from uuid import UUID

import httpx
import pytest
from psycopg import AsyncConnection

from examples.services.emails import Emails
from examples.services.payments import Payments
from examples.services.warehouse import Warehouse
from examples.support import tools
from examples.support.claude import helper
from latch.core.events import ActionPlanned, ActionSettled, RunFinished, RunWaiting
from latch.core.person import approve
from latch.core.state import fold
from latch.core.steps import Answer, UseTool
from latch.models.scripted import ScriptedModel
from latch.store.runs import decide, history, start
from tests.helpers import NOON, PretendClock, running, work_for


@pytest.fixture
def services(monkeypatch: pytest.MonkeyPatch) -> Iterator[dict[str, httpx.Client]]:
    with ExitStack[bool | None]() as stack:
        clients: dict[str, httpx.Client] = {}
        for service in (Payments(port=0), Warehouse(port=0), Emails(port=0)):
            name = type(service).__name__.upper()
            clients[name] = client = stack.enter_context(running(service))
            monkeypatch.setattr(tools, name, str(client.base_url).rstrip("/"))
        yield clients


@dataclass(frozen=True)
class Story:
    message: str
    script: Sequence[UseTool | Answer]
    order: int
    approved: list[str] = field(default_factory=list[str])  # the amounts a person has to approve
    refunds: list[str] = field(default_factory=list[str])
    parcels: int = 0
    emails: int = 0


def use(tool: str, **arguments: Any) -> UseTool:
    return UseTool(tool=tool, arguments=arguments)


SMALL_REFUND = Story(
    message="My mug from order 1042 arrived broken. I'd like my money back.",
    script=[
        use("look_up_order", order=1042),
        use("refund", order=1042, amount="8.00"),
        use("add_note", order=1042, text="Arrived broken, refunded $8.00"),
        Answer(text="You get your $8.00 back."),
    ],
    order=1042,
    refunds=["8.00"],
)
BIG_REFUND = Story(
    message="All 20 mugs of order 1045 arrived broken. I'd like all my money back.",
    script=[
        use("look_up_order", order=1045),
        use("refund", order=1045, amount="220.00"),
        use("add_note", order=1045, text="All arrived broken, refunded $220.00"),
        Answer(text="You get your $220.00 back."),
    ],
    order=1045,
    approved=["220.00"],
    refunds=["220.00"],
)
REPLACEMENT = Story(
    message="My mug from order 1042 arrived broken. Please send me a new one, "
    "and write me an email when it's on its way.",
    script=[
        use("look_up_order", order=1042),
        use("ship_replacement", order=1042),
        use("send_email", order=1042, text="Your new mug is on its way."),
        use("add_note", order=1042, text="Arrived broken, sent a new one"),
        Answer(text="A new mug is on its way, and I wrote you an email."),
    ],
    order=1042,
    parcels=1,
    emails=1,
)


async def say_yes(database: AsyncConnection, run_id: UUID, action_id: str) -> None:
    await decide(database, run_id, NOON, lambda state: approve(state, action_id))


costs_money = pytest.mark.skipif(os.environ.get("ASK_CLAUDE") != "yes", reason="It costs money")


@pytest.mark.parametrize("model", ["script", pytest.param("claude", marks=costs_money)])
@pytest.mark.parametrize("story", [SMALL_REFUND, BIG_REFUND, REPLACEMENT])
async def test_ends_the_right_way(
    database: AsyncConnection, services: dict[str, httpx.Client], story: Story, model: str
) -> None:
    await database.execute((Path(tools.__file__).parent / "tables.sql").read_bytes())
    agent = helper if model == "claude" else replace(helper, model=ScriptedModel(story.script))
    clock = PretendClock()
    run_id = await start(database, agent.new_run(story.message), NOON)

    approved: list[str] = []
    await work_for(5, database, clock, agent)
    while isinstance((await history(database, run_id))[-1], RunWaiting):
        state = fold(await history(database, run_id))
        action = state.open_action
        assert state.approve is not None and action is not None
        assert services["PAYMENTS"].get("/").json() == []  # nothing is sent before the yes
        approved.append(str(action.arguments["amount"]))
        await say_yes(database, run_id, action.action_id)
        await work_for(5, database, clock, agent)

    events = await history(database, run_id)
    assert isinstance(events[-1], RunFinished), events[-1]
    assert events[-1].answer
    assert approved == story.approved
    refunds = services["PAYMENTS"].get("/").json()
    assert [(each["order"], each["amount"]) for each in refunds] == [
        (story.order, amount) for amount in story.refunds
    ]
    for service, count in (("WAREHOUSE", story.parcels), ("EMAILS", story.emails)):
        assert [each["order"] for each in services[service].get("/").json()] == [
            story.order
        ] * count
    notes = await database.execute("SELECT order_number FROM notes")
    assert await notes.fetchall() == [(story.order,)]

    used = [event for event in events if isinstance(event, ActionPlanned)]
    assert used[1].tool == "look_up_order"  # before anything else
    assert all(e.outcome == "happened" for e in events if isinstance(e, ActionSettled))
