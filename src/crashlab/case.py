"""One case: an agent with one tool, and something that goes wrong at an exact place."""

import random
from collections.abc import Sequence
from dataclasses import dataclass
from uuid import UUID

from psycopg import AsyncConnection

from crashlab.clock import PretendClock, Time
from crashlab.services import BilledModel, Fate, Payment, Service, tool_of_kind
from crashlab.trouble import Trouble, WorkerDied, around_the_worker
from latch.core.events import Event
from latch.core.money import Money, usd
from latch.core.settle import Kind
from latch.core.steps import Answer, UseTool
from latch.models.scripted import ScriptedModel
from latch.store.check import check
from latch.store.runs import LEASE, history, start
from latch.tools.tool import Tool
from latch.worker.loop import Agent, take_a_turn

AMOUNT = "8.00"
QUESTION = usd("0.10")  # what one question to the model costs
BUDGETS = {"model": usd("2"), "payments": usd(AMOUNT)}  # enough to pay once
PATIENCE = 600  # pretend seconds without anything to do. Every pause is shorter.
TURNS = 200  # far more than any case needs. With a bug, a run could go on forever.


@dataclass(frozen=True)
class Case:
    """A recipe. The same one always gives the same story."""

    kind: Kind
    fate: Fate = "ok"
    crashes: tuple[int, ...] = ()
    freeze: int | None = None


@dataclass(frozen=True)
class Story:
    """What happened, told by everybody who was there."""

    case: Case
    tool: Tool
    places: Sequence[str]  # that the worker with the trouble has passed
    events: Sequence[Event]  # Latch's own log
    tickets: Sequence[int | None]  # with which each of them was saved
    differences: Sequence[str]  # between the events and the other tables
    record: Sequence[Payment]  # what the service really did
    bill: Sequence[Money]  # what the model really costs
    errors: Sequence[Exception]  # that Latch couldn't save


async def prepare(connection: AsyncConnection) -> None:
    """Creates the lab's own table, next to those of Latch."""
    await connection.execute("CREATE TABLE lab_payments (amount bigint NOT NULL)")


class Play:
    """Plays one case. Two workers can take part, and each has its own connection."""

    def __init__(self, case: Case, first: AsyncConnection, second: AsyncConnection) -> None:
        self.case = case
        self.first, self.second = first, second
        self.time = Time()
        self.trouble = Trouble(case.crashes, case.freeze, self.others_go_on)
        self.service = Service(self.time, self.trouble, case.fate, knows_keys=case.kind == "keyed")
        script = [UseTool(tool="pay", arguments={"amount": AMOUNT}), Answer(text="Done")]
        self.model = BilledModel(ScriptedModel(script, most=QUESTION))
        self.tool = tool_of_kind(case.kind, self.service)
        self.agent = Agent("lab", self.model, [self.tool], BUDGETS)
        self.errors: list[Exception] = []

    async def play(self) -> Story:
        random.seed(repr(self.case))  # so that the pauses are the same each time
        await self.first.execute("DELETE FROM lab_payments")
        self.run_id = await start(self.first, self.agent.new_run("Pay"), self.time.now)
        with around_the_worker(self.trouble):
            await self.work(self.first)
        self.time.pass_by(PATIENCE)  # everything that was late has arrived by now
        return Story(
            case=self.case,
            tool=self.tool,
            places=self.trouble.places,
            events=await history(self.first, self.run_id),
            tickets=await self.tickets(),
            differences=await check(self.first, self.run_id),
            record=await self.record(),
            bill=self.model.bill,
            errors=self.errors,
        )

    async def tickets(self) -> list[int | None]:
        cursor = await self.first.execute(
            "SELECT ticket FROM events WHERE run_id = %s ORDER BY seq", [self.run_id]
        )
        return [ticket for (ticket,) in await cursor.fetchall()]

    async def record(self) -> list[Payment]:
        """A local tool has no service. What it did is in the lab's own table."""
        if self.case.kind != "local":
            return self.service.record()
        cursor = await self.first.execute("SELECT amount FROM lab_payments")
        return [Payment(None, amount, self.time.now) for (amount,) in await cursor.fetchall()]

    async def others_go_on(self) -> None:
        """The first worker is frozen. So its lease ends, and another one takes over."""
        self.clock.frozen = True
        await self.work(self.second)
        self.clock.frozen = False

    async def work(self, connection: AsyncConnection) -> None:
        """Works until there's nothing left to do. If the worker dies, a new one starts."""
        idle = 0
        for _ in range(TURNS):
            clock = PretendClock(self.time)
            if connection is self.first:
                self.clock = clock
            busy = False
            try:
                busy = await take_a_turn(
                    connection, clock, LEASE, {"lab": self.agent}, self.saved, self.failed
                )
            except* WorkerDied:
                pass
            if busy:
                idle = 0
            elif await self.is_ready(connection) and idle < PATIENCE:
                idle += 5
                self.time.pass_by(5)
            else:
                return

    async def is_ready(self, connection: AsyncConnection) -> bool:
        """False if the run is over, or waits for a person."""
        cursor = await connection.execute("SELECT status FROM runs WHERE id = %s", [self.run_id])
        return await cursor.fetchone() == ("ready",)

    def saved(self, run_id: UUID, number: int, event: Event) -> None:
        pass

    def failed(self, run_id: UUID, error: Exception) -> None:
        self.errors.append(error)
