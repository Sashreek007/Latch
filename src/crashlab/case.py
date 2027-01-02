"""One case: an agent with one tool, and something that goes wrong at an exact place."""

import random
from collections.abc import Sequence
from dataclasses import dataclass
from uuid import UUID

from psycopg import AsyncConnection

from crashlab.bugs import plant
from crashlab.clock import PretendClock, Time
from crashlab.diary import Diary
from crashlab.recipe import Case
from crashlab.services import BilledModel, Payment, Service, tool_of_kind
from crashlab.trouble import Trouble, WorkerDied, around_the_worker
from latch.cli.app import describe
from latch.core.cancel import cancel
from latch.core.events import MODEL, ActionPlanned, ActionSettled, Event
from latch.core.money import NOTHING, Money, usd
from latch.core.person import NoQuestion, answer, approve, can_answer, go_on, refuse
from latch.core.state import RunState
from latch.core.steps import Answer, UseTool
from latch.models.scripted import ScriptedModel
from latch.store.check import check
from latch.store.runs import LEASE, Busy, decide, history, start
from latch.tools.tool import Tool
from latch.worker.loop import Agent, take_a_turn

AMOUNT, CHANGED = "8.00", "9.00"
QUESTION = usd("0.10")  # what one question to the model costs
PLENTY = {"model": usd("2"), "payments": usd("20")}
TIGHT = {"model": usd("0.20"), "payments": usd(AMOUNT)}
PATIENCE = 600  # pretend seconds without anything to do. Every pause is shorter.
TURNS = 200  # far more than any case needs. With a bug, a run could go on forever.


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
    diary: Sequence[str]


async def prepare(connection: AsyncConnection) -> None:
    """Creates the lab's own table, next to those of Latch."""
    await connection.execute("CREATE TABLE lab_payments (amount bigint NOT NULL)")


class Play:
    """Plays one case. Two workers can take part, and each has its own connection."""

    def __init__(
        self,
        case: Case,
        first: AsyncConnection,
        second: AsyncConnection,
        *,
        bug: str | None = None,
    ) -> None:
        self.case, self.bug = case, bug
        self.first, self.second = first, second
        self.time = Time()
        self.diary = Diary(self.time)
        self.trouble = Trouble(
            case.crashes,
            case.freeze,
            self.others_go_on,
            cancel=case.cancel,
            try_to_cancel=self.try_to_cancel,
            diary=self.diary,
        )
        self.service = Service(self.time, self.trouble, case.fate, knows_keys=case.kind == "keyed")
        pay = UseTool(tool="pay", arguments={"amount": AMOUNT})
        script = [pay, pay] if case.twist == "twice" else [pay]
        script = [*script, Answer(text="Done")]
        self.model = BilledModel(ScriptedModel(script, most=QUESTION))
        asks = case.twist in ("asks", "changed")
        self.tool = tool_of_kind(case.kind, self.service, ask_above=NOTHING if asks else None)
        budgets = TIGHT if case.twist == "tight" else PLENTY
        self.agent = Agent("lab", self.model, [self.tool], budgets)
        self.errors: list[Exception] = []
        self.changed = False

    async def play(self) -> Story:
        random.seed(str(self.case))  # so that the pauses are the same each time
        await self.first.execute("DELETE FROM lab_payments")
        self.run_id = await start(self.first, self.agent.new_run("Pay"), self.time.now)
        with plant(self.bug, self.trouble), around_the_worker(self.trouble):
            await self.work(self.first)
        self.time.pass_by(PATIENCE)  # everything that was late has arrived by now
        return Story(
            case=self.case,
            tool=self.tool,
            places=self.trouble.places,
            events=await history(self.first, self.run_id),
            tickets=await self.tickets(),
            differences=await check(self.first, self.run_id),
            record=await self.record(self.first),
            bill=self.model.bill,
            errors=self.errors,
            diary=self.diary.lines,
        )

    async def tickets(self) -> list[int | None]:
        cursor = await self.first.execute(
            "SELECT ticket FROM events WHERE run_id = %s ORDER BY seq", [self.run_id]
        )
        return [ticket for (ticket,) in await cursor.fetchall()]

    async def record(self, connection: AsyncConnection) -> list[Payment]:
        """A local tool has no service. What it did is in the lab's own table."""
        if self.case.kind != "local":
            return self.service.record()
        cursor = await connection.execute("SELECT amount FROM lab_payments")
        return [Payment(None, amount, self.time.now) for (amount,) in await cursor.fetchall()]

    async def others_go_on(self) -> None:
        """The first worker is frozen. So its lease ends, and another one takes over."""
        self.clock.frozen = True
        await self.work(self.second)
        self.clock.frozen = False

    async def try_to_cancel(self) -> bool:
        """It's somebody else, so they don't use the first worker's connection."""
        try:
            saved = await decide(self.second, self.run_id, self.time.now, cancel)
        except Busy:
            self.diary.write("but the run is busy")
            return False
        except NoQuestion:
            self.diary.write("but it's too late")
            return True
        self.write_down(saved)
        return True

    async def work(self, connection: AsyncConnection) -> None:
        """Works until there's nothing left to do. If the worker dies, a new one starts.

        And if the run waits for a person, somebody helps.
        """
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
            status = await self.status(connection)
            if busy or (status == "waiting" and await self.ask_a_person(connection)):
                idle = 0
            elif status == "ready" and idle < PATIENCE:
                idle += 5
                self.time.pass_by(5)
            else:
                return

    async def status(self, connection: AsyncConnection) -> str:
        cursor = await connection.execute("SELECT status FROM runs WHERE id = %s", [self.run_id])
        [[status]] = await cursor.fetchall()
        return status

    async def ask_a_person(self, connection: AsyncConnection) -> bool:
        """Somebody helps the run, if they can."""
        self.time.pass_by(60)  # nobody answers at once. So a late request has arrived by now.
        # Is there a payment that Latch's log doesn't know yet?
        known = payments_in_the_log(await history(connection, self.run_id)).count("happened")
        paid = len(await self.record(connection)) > known
        try:
            saved = await decide(
                connection, self.run_id, self.time.now, lambda state: help_out(state, paid)
            )
        except NoQuestion:
            return False
        self.write_down(saved)
        if self.case.twist == "changed" and not self.changed:
            self.changed = True
            await connection.execute(
                "UPDATE events SET data = jsonb_set(data, '{arguments,amount}', to_jsonb(%s::text))"
                " WHERE run_id = %s AND type = 'action_planned' AND data ->> 'tool' = 'pay'",
                [CHANGED, self.run_id],
            )
            self.diary.write(f"SOMEBODY CHANGES THE AMOUNT TO ${CHANGED}")
        return True

    def write_down(self, decided: Sequence[tuple[int, Event]]) -> None:
        for number, event in decided:
            self.diary.write(f"a person: {describe(number, event).strip()}")

    def saved(self, run_id: UUID, number: int, event: Event) -> None:
        pass

    def failed(self, run_id: UUID, error: Exception) -> None:
        self.errors.append(error)


def payments_in_the_log(events: Sequence[Event]) -> list[str]:
    """How each payment ended that the model asked for: "happened", or "open" if it hasn't ended."""
    ends = {event.action_id: event.outcome for event in events if isinstance(event, ActionSettled)}
    return [
        ends.get(event.action_id, "open")
        for event in events
        if isinstance(event, ActionPlanned) and event.tool == "pay"
    ]


def help_out(state: RunState, paid: bool) -> list[Event]:
    """What a careful person decides. They've looked into the service's record before."""
    action = state.open_action
    if action is not None and state.approve is not None:
        wanted = action.arguments == {"amount": AMOUNT}
        return (approve if wanted else refuse)(state, action.action_id)
    if action is not None and can_answer(state):
        return answer(state, action.action_id, happened=paid)
    if state.empty is not None and state.empty.name == MODEL:
        return go_on(state, QUESTION)
    raise NoQuestion("This shouldn't happen in the lab. So nobody helps, and the run stays there.")
