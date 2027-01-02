"""Small pretend services. Each one writes down what it really did, and what it was asked."""

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from psycopg import AsyncConnection

from crashlab.clock import Time
from crashlab.recipe import Fate
from crashlab.trouble import Trouble
from latch.core.actions import DidNotHappen, Found, NotFound, Refused
from latch.core.events import Event
from latch.core.money import Money, in_dollars
from latch.core.settle import Kind
from latch.models.model import Reply
from latch.models.scripted import ScriptedModel
from latch.tools.tool import Tool, tool

LATE = timedelta(seconds=30)  # how long a late request is on its way
LATE_WINDOW = timedelta(minutes=1)  # what the tool says about that, to be on the safe side


class Silence(Exception):
    """No reply came. Nobody can tell why."""


@dataclass(frozen=True)
class Payment:
    key: str | None
    amount: Money
    at: datetime


@dataclass
class Service:
    """Pays money out."""

    time: Time
    trouble: Trouble
    fate: Fate = "ok"
    knows_keys: bool = False  # then it pays only once for each key
    keeps_a_no: bool = True  # and if it has said no to a key, it says it again
    requests: int = 0
    refused: set[str | None] = field(default_factory=set[str | None])  # the keys
    arrived: list[Payment] = field(default_factory=list[Payment])  # or will arrive, if it's late

    async def pay(self, key: str | None, amount: Money) -> str:
        fate = await self.receive()
        diary = self.trouble.diary
        if fate == "refused" or (self.knows_keys and key in self.refused):
            if self.keeps_a_no:
                self.refused.add(key)
            return await self.reply("refused")
        if fate == "request-lost":
            diary.write("the request gets lost")
        else:
            late = fate == "late"
            again = self.knows_keys and key in [payment.key for payment in self.arrived]
            at = self.time.now + (LATE if late else timedelta(0))
            self.arrived.append(Payment(key, amount, at))
            what = "knows this key already" if again else f"pays ${in_dollars(amount)}"
            diary.write(f"the service {what}{', but only in 30 seconds' if late else ''}")
        return await self.reply(fate)

    async def look(self) -> str:
        """A request that changes nothing."""
        return await self.reply(await self.receive())

    async def receive(self) -> Fate:
        await self.trouble.place("before sending")
        self.requests += 1
        fate = self.fate if self.requests == 1 else "ok"
        if fate == "not-sent":
            self.trouble.diary.write("there's no connection, so nothing is sent")
            raise DidNotHappen("No connection")
        return fate

    async def reply(self, fate: Fate) -> str:
        if fate == "refused":
            self.trouble.diary.write("the service says no")
        await self.trouble.place("after sending")
        if fate == "refused":
            raise Refused("No")
        if fate != "ok":
            self.trouble.diary.write("no reply comes")
            raise Silence("No reply")
        return "Done"

    def record(self) -> list[Payment]:
        """Everything it has paid until now."""
        paid: list[Payment] = []
        for payment in sorted(self.arrived, key=lambda payment: payment.at):
            again = self.knows_keys and payment.key in [earlier.key for earlier in paid]
            if payment.at <= self.time.now and not again:
                paid.append(payment)
        return paid


@dataclass(frozen=True)
class BilledModel:
    """Follows a script, and writes a bill. It's for every question, also if nobody hears it."""

    script: ScriptedModel
    bill: list[Money] = field(default_factory=list[Money])

    async def most_it_can_cost(self, events: Sequence[Event]) -> Money:
        return await self.script.most_it_can_cost(events)

    async def ask(self, events: Sequence[Event]) -> Reply:
        self.bill.append(self.script.most)
        return await self.script.ask(events)


def tool_of_kind(kind: Kind, service: Service, ask_above: Money | None = None) -> Tool:
    """A tool that's called `pay`. With the kind "read" nothing is paid, it only looks."""
    match kind:
        case "read":

            @tool(kind="read")
            async def pay(amount: Money) -> str:
                """Look if this amount could be paid."""
                return await service.look()

        case "local":

            @tool(kind="local", ask_above=ask_above)
            async def pay(connection: AsyncConnection, amount: Money) -> str:
                """Write down a payment in our own table."""
                await connection.execute("INSERT INTO lab_payments (amount) VALUES (%s)", [amount])
                await service.trouble.place("in the transaction, after writing")
                return "Done"

        case "keyed":

            @tool(
                kind="keyed",
                key_lifetime=timedelta(hours=23),
                spends="payments",
                ask_above=ask_above,
            )
            async def pay(key: str, amount: Money) -> str:
                """Pay this amount."""
                return await service.pay(key, amount)

        case "lookup":

            async def find(key: str, amount: Money) -> Found | NotFound:
                paid = [payment for payment in service.record() if payment.key == key]
                return Found("Done") if paid else NotFound()

            @tool(
                kind="lookup",
                lookup=find,
                late_window=LATE_WINDOW,
                spends="payments",
                ask_above=ask_above,
            )
            async def pay(key: str, amount: Money) -> str:
                """Pay this amount."""
                return await service.pay(key, amount)

        case "blind":

            @tool(kind="blind", spends="payments", ask_above=ask_above)
            async def pay(amount: Money) -> str:
                """Pay this amount."""
                return await service.pay(None, amount)

    return pay
