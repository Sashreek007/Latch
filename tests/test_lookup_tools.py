"""Tools whose service can be asked. Latch only believes "not found" when nothing can arrive."""

from collections.abc import Iterator
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from uuid import UUID

import httpx
import pytest
from psycopg import AsyncConnection

from examples.services.warehouse import Warehouse
from examples.support import tools
from examples.support.agent import replacements
from latch.core.actions import DidNotHappen, Found, NotFound, Refused
from latch.core.events import (
    ActionPlanned,
    ActionSent,
    ActionSettled,
    ActionUnsure,
    Event,
    RunFinished,
    RunStarted,
    RunWaiting,
    TryFailed,
)
from latch.core.steps import MODEL, Answer, UseTool
from latch.models.scripted import ScriptedModel
from latch.store.runs import LEASE, append, history, overview, start
from latch.tools.tool import tool
from latch.worker.loop import Agent, take_a_turn
from tests.helpers import NOON, PretendClock, after, ignore, running, stop, work_for

WINDOW = 60  # seconds
WAIT = 5 + WINDOW  # it's sent at most 5 seconds after it was saved as sent
STARTED = RunStarted(agent="replacements", task="My mug arrived broken")
SHIP = UseTool(tool="ship", arguments={"order": 1042})
ANSWER = Answer(text="A new mug is on its way.")


def sent(seconds: float = 0, action_id: str = "a2") -> ActionSent:
    """What is saved before a try that begins this many seconds after noon."""
    return ActionSent(action_id=action_id, certain_at=after(seconds + WAIT))


def unsure(reason: str = "TimeoutError()") -> ActionUnsure:
    return ActionUnsure(action_id="a2", reason=reason)


def settled(result: str = "Shipped") -> ActionSettled:
    return ActionSettled(action_id="a2", outcome="happened", result=result)


BEFORE: list[Event] = [
    STARTED,
    ActionPlanned(action_id="a1", tool=MODEL, arguments={}),
    ActionSent(action_id="a1"),
    ActionSettled(action_id="a1", outcome="happened", result=SHIP.model_dump_json()),
    ActionPlanned(action_id="a2", tool="ship", arguments=SHIP.arguments),
]
AFTER: list[Event] = [
    ActionPlanned(action_id="a3", tool=MODEL, arguments={}),
    ActionSent(action_id="a3"),
    ActionSettled(action_id="a3", outcome="happened", result=ANSWER.model_dump_json()),
    RunFinished(answer="A new mug is on its way."),
]


@dataclass
class SlowWarehouse:
    """Each request takes as long as the test says. After 5 seconds, nobody waits any more."""

    clock: PretendClock
    takes: list[float | Exception | None]  # None means that it gets lost
    arrives: list[tuple[str, datetime]] = field(default_factory=list[tuple[str, datetime]])
    tries: list[datetime] = field(default_factory=list[datetime])
    asked: list[tuple[str, int, datetime]] = field(default_factory=list[tuple[str, int, datetime]])

    def agent(self, *more: UseTool) -> Agent:
        async def find(key: str, order: int) -> Found | NotFound:
            self.asked.append((key, order, self.clock.time))
            return Found("Shipped") if key in self.shipped() else NotFound()

        @tool(kind="lookup", lookup=find, late_window=timedelta(seconds=WINDOW))
        async def ship(key: str, order: int) -> str:
            self.tries.append(self.clock.time)
            seconds = self.takes.pop(0)
            if isinstance(seconds, Exception):
                raise seconds
            if seconds is not None:
                self.arrives.append((key, self.clock.time + timedelta(seconds=seconds)))
            if seconds != 0:
                raise TimeoutError
            return "Shipped"

        return Agent("replacements", ScriptedModel([SHIP, *more, ANSWER]), [ship])

    def shipped(self) -> list[str]:
        """What has arrived by now. Two requests with the same key are two mugs."""
        return [key for key, time in self.arrives if time <= self.clock.time]


@pytest.mark.parametrize("seconds", [0.5, 30, WINDOW, WAIT])
async def test_a_slow_request_is_only_one_mug(database: AsyncConnection, seconds: float) -> None:
    run_id = await start(database, STARTED, NOON)
    clock = PretendClock()
    warehouse = SlowWarehouse(clock, [seconds])
    await work_for(300, database, clock, warehouse.agent())

    assert await history(database, run_id) == [*BEFORE, sent(), unsure(), settled(), *AFTER]
    assert warehouse.shipped() == [f"{run_id}-a2"]
    assert warehouse.asked == [(f"{run_id}-a2", 1042, after(WAIT))]  # once, and not too early


async def test_a_lost_request_is_sent_again(database: AsyncConnection) -> None:
    run_id = await start(database, STARTED, NOON)
    clock = PretendClock()
    warehouse = SlowWarehouse(clock, [None, 30])
    await work_for(300, database, clock, warehouse.agent())

    second = sent(WAIT)  # its own time begins when it's sent
    events = [*BEFORE, sent(), unsure(), second, unsure(), settled(), *AFTER]
    assert await history(database, run_id) == events
    assert warehouse.shipped() == [f"{run_id}-a2"]
    assert [time for _, _, time in warehouse.asked] == [after(WAIT), after(2 * WAIT)]


async def test_nobody_is_held_while_a_run_waits(database: AsyncConnection) -> None:
    slow, other = [await start(database, STARTED, NOON) for _ in range(2)]
    clock = PretendClock()
    warehouse = SlowWarehouse(clock, [30, 0])
    agent = warehouse.agent()
    await work_for(3, database, clock, agent)
    if warehouse.shipped() == [f"{slow}-a2"]:
        slow, other = other, slow

    assert (await history(database, other)) == [*BEFORE, sent(), settled(), *AFTER]
    statuses = {run_id: status for run_id, _, _, status in await overview(database, clock.time)}
    assert statuses == {slow: "asleep", other: "done"}
    clock.time = after(WAIT - 0.001)
    assert not await take_a_turn(database, clock, LEASE, lambda name: agent, ignore, stop)
    clock.time = after(WAIT)
    assert await take_a_turn(database, clock, LEASE, lambda name: agent, ignore, stop)
    assert (await history(database, slow))[-1] == settled()


async def test_a_crash_is_the_same_as_silence(database: AsyncConnection) -> None:
    arrived, lost = [await start(database, STARTED, NOON) for _ in range(2)]
    for event in [*BEFORE[1:], sent()]:
        for run_id in (arrived, lost):
            await append(database, run_id, 0, event, "ready")
    clock = PretendClock(after(10))
    warehouse = SlowWarehouse(clock, [0], [(f"{arrived}-a2", after(40))])
    await work_for(200, database, clock, warehouse.agent())

    crashed = [*BEFORE, sent(), unsure("It was sent, but no result was saved")]
    assert await history(database, arrived) == [*crashed, settled(), *AFTER]
    assert await history(database, lost) == [*crashed, sent(WAIT), settled(), *AFTER]
    assert sorted(warehouse.shipped()) == sorted([f"{arrived}-a2", f"{lost}-a2"])


async def test_if_nobody_can_be_asked_a_person_has_to_look(database: AsyncConnection) -> None:
    run_id = await start(database, STARTED, NOON)
    clock = PretendClock()
    warehouse = SlowWarehouse(clock, [None])
    agent = warehouse.agent()

    async def is_down(key: str, order: int) -> Found | NotFound:
        raise ConnectionError("No line")

    down = replace(agent, tools=[replace(agent.tools[0], lookup=is_down)])
    await work_for(300, database, clock, down)

    failed = TryFailed(reason="ConnectionError('No line')")
    reason = f"It failed 5 times. The last time: {failed.reason}"
    assert await history(database, run_id) == [
        *BEFORE, sent(), unsure(), failed, failed, failed, failed, RunWaiting(reason=reason)
    ]  # fmt: skip
    assert warehouse.tries == [NOON]  # never again, because nobody said "not found"


@pytest.mark.parametrize(
    ("error", "outcome"),
    [(DidNotHappen("No line"), "did_not_happen"), (Refused("Sold out"), "refused")],
)
async def test_after_not_found_a_clear_answer_counts(
    database: AsyncConnection, error: Exception, outcome: str
) -> None:
    """The first try is known to have done nothing, so the second can speak for both."""
    run_id = await start(database, STARTED, NOON)
    clock = PretendClock()
    warehouse = SlowWarehouse(clock, [None, error])
    await work_for(200, database, clock, warehouse.agent())

    no = ActionSettled.model_validate({"action_id": "a2", "outcome": outcome, "result": str(error)})
    events = [*BEFORE, sent(), unsure(), sent(WAIT), no, *AFTER]
    assert await history(database, run_id) == events


async def test_each_action_is_looked_up_by_itself(database: AsyncConnection) -> None:
    """The first mug was shipped, but that says nothing about the second."""
    run_id = await start(database, STARTED, NOON)
    clock = PretendClock()
    warehouse = SlowWarehouse(clock, [0, None, 0])
    await work_for(200, database, clock, warehouse.agent(SHIP))

    assert warehouse.shipped() == [f"{run_id}-a2", f"{run_id}-a4"]
    assert [key for key, _, _ in warehouse.asked] == [f"{run_id}-a4"]
    assert (await history(database, run_id))[-1] == AFTER[-1]


@pytest.fixture
def warehouse(monkeypatch: pytest.MonkeyPatch) -> Iterator[httpx.Client]:
    """A real warehouse for the real tool, but it isn't patient."""
    with running(Warehouse(port=0)) as client:
        monkeypatch.setattr(tools, "WAREHOUSE", str(client.base_url).rstrip("/"))
        monkeypatch.setattr(tools, "TIMEOUT", 0.3)
        yield client


async def test_the_mug_shop_ships_one_mug_after_a_lost_reply(
    database: AsyncConnection, warehouse: httpx.Client
) -> None:
    warehouse.post("/lose-next-reply")
    runs: list[UUID] = [await start(database, STARTED, NOON) for _ in range(2)]
    agent = replace(replacements, model=replace(replacements.model, wait=0))
    await work_for(120, database, PretendClock(), agent)

    parcels = warehouse.get("/").json()
    assert sorted(parcel["reference"] for parcel in parcels) == sorted(f"{run}-a2" for run in runs)
    events = [event for run in runs for event in await history(database, run)]
    assert events.count(unsure("ReadTimeout('')")) == 1
    assert events.count(AFTER[-1]) == 2
    for parcel in parcels:
        assert events.count(settled(f"Parcel {parcel['id']}: a new mug for order 1042")) == 1
