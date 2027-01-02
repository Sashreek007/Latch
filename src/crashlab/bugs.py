"""Ten bugs that somebody could really write. Each one breaks Latch until its `with` is over.

They test the lab. If it doesn't notice a bug that we know about, it wouldn't notice others either.
"""

from collections.abc import Callable, Generator, Mapping
from contextlib import AbstractContextManager, contextmanager, nullcontext
from dataclasses import dataclass
from datetime import datetime
from functools import partial
from itertools import count
from typing import Any, cast
from unittest.mock import patch
from uuid import UUID

from psycopg import AsyncConnection

from crashlab.trouble import Trouble
from latch.core import cancel, steps
from latch.core.events import (
    ActionSent,
    ActionSettled,
    ActionUnsure,
    Event,
    Hold,
    RunCancelled,
)
from latch.core.fingerprint import fingerprint
from latch.core.money import NOTHING, Money
from latch.core.settle import (
    AskPerson,
    Kind,
    LookUp,
    SendAgain,
    WaitUntil,
    settle,
)
from latch.core.state import RunState, Status, apply
from latch.store import budgets, runs
from latch.tools.tool import Tool
from latch.worker import loop

type Decision = SendAgain | WaitUntil | LookUp | AskPerson
type Call = Callable[..., Any]


@contextmanager
def no_ticket_check(trouble: Trouble) -> Generator[None]:
    """Every worker gets in, no matter how old its ticket is."""

    async def newest(connection: AsyncConnection, run_id: UUID) -> int:
        cursor = await connection.execute("SELECT ticket FROM runs WHERE id = %s", [run_id])
        [[ticket]] = await cursor.fetchall()
        return ticket

    async def append(
        connection: AsyncConnection, run_id: UUID, ticket: int, event: Event, status: Status
    ) -> int:
        async with connection.transaction():
            valid = await newest(connection, run_id)
            number = await runs.append(connection, run_id, valid, event, status)
            await connection.execute(
                "UPDATE events SET ticket = %s WHERE run_id = %s AND seq = %s",
                [ticket, run_id, number],
            )
        return number

    def unchecked(function: Call) -> Call:
        async def with_any_ticket(
            connection: AsyncConnection, run_id: UUID, ticket: int, *rest: object
        ) -> None:
            await function(connection, run_id, await newest(connection, run_id), *rest)

        return with_any_ticket

    with (
        patch.object(loop, "append", append),
        patch.object(loop, "put_back", unchecked(runs.put_back)),
        patch.object(loop, "renew", unchecked(runs.renew)),
        patch.object(loop, "lock", unchecked(runs.lock)),
    ):
        yield


def changed_keys(change: Callable[[str], str]) -> AbstractContextManager[object]:
    """The service gets another key than it should."""
    do_outside = loop.do_outside

    async def with_another_key(
        turn: loop.Turn, state: RunState, action_id: str, tool: Tool, hold: Hold | None, call: Call
    ) -> None:
        if isinstance(call, partial):  # so this tool gets a key
            [key] = cast("partial[Any]", call).args
            call = partial(cast("partial[Any]", call).func, change(key))
        await do_outside(turn, state, action_id, tool, hold, call)

    return patch.object(loop, "do_outside", with_another_key)


@contextmanager
def new_key_for_each_try(trouble: Trouble) -> Generator[None]:
    """So the service can't know that it's the same payment again."""
    tries = count(1)
    with changed_keys(lambda key: f"{key}-{next(tries)}"):
        yield


@contextmanager
def one_key_for_the_run(trouble: Trouble) -> Generator[None]:
    """So the service believes that the second payment is the first one again."""
    with changed_keys(lambda key: key.rpartition("-")[0]):
        yield


def decides(change: Callable[[Kind, Decision], Decision]) -> AbstractContextManager[object]:
    """Changes what Latch does if nobody knows whether an action has happened."""

    def changed(tool: str, kind: Kind, state: RunState, now: datetime) -> Decision:
        return change(kind, settle(tool, kind, state, now))

    return patch.object(loop, "settle", changed)


def send_blind_again(trouble: Trouble) -> AbstractContextManager[object]:
    """It doesn't ask a person first."""
    return decides(lambda kind, decision: SendAgain() if kind == "blind" else decision)


def believe_not_found(trouble: Trouble) -> AbstractContextManager[object]:
    """It looks at once. But the request could still be on its way."""
    return decides(lambda kind, decision: LookUp() if isinstance(decision, WaitUntil) else decision)


@contextmanager
def send_before_saving(trouble: Trouble) -> Generator[None]:
    """If the worker dies in between, nothing says that something was sent."""

    async def do_outside(
        turn: loop.Turn, state: RunState, action_id: str, tool: Tool, hold: Hold | None, call: Call
    ) -> None:
        result = await call()
        sent = ActionSent(action_id=action_id, hold=hold)
        await turn.save(state, sent)
        await turn.save(apply(state, sent), loop.happened(action_id, result))

    with patch.object(loop, "do_outside", do_outside):
        yield


def release_when_unsure(trouble: Trouble) -> AbstractContextManager[object]:
    """It believes that something costs nothing if no reply comes."""

    def free(action_id: str, reason: str, cost: Money | None = None) -> ActionUnsure:
        return ActionUnsure(action_id=action_id, reason=reason, cost=NOTHING)

    return patch.object(loop, "ActionUnsure", free)


@contextmanager
def save_money_later(trouble: Trouble) -> Generator[None]:
    """The result is saved first and the money after that. In between, the worker can die."""

    async def not_now(
        connection: AsyncConnection, run_id: UUID, action_id: str, cost: Money | None
    ) -> None:
        pass

    async def append(
        connection: AsyncConnection, run_id: UUID, ticket: int, event: Event, status: Status
    ) -> int:
        if not isinstance(event, ActionSettled):
            return await runs.append(connection, run_id, ticket, event, status)
        with patch.object(budgets, "settle", not_now):
            number = await runs.append(connection, run_id, ticket, event, status)
        await trouble.place("between the result and the money")
        nothing = event.cost is None and event.outcome != "happened"
        cost = NOTHING if nothing else event.cost
        await budgets.settle(connection, run_id, event.action_id, cost)
        return number

    with patch.object(loop, "append", append):
        yield


@contextmanager
def approve_by_name(trouble: Trouble) -> Generator[None]:
    """A yes counts for the action, whatever is in it later."""
    first: dict[str, str] = {}

    def never_changes(tool: str, arguments: Mapping[str, Any]) -> str:
        return first.setdefault(tool, fingerprint(tool, arguments))

    with patch.object(loop, "fingerprint", never_changes):
        yield


@contextmanager
def forget_what_was_sent(trouble: Trouble) -> Generator[None]:
    """A cancelled run simply ends, and nobody finds out any more what happened to the money."""

    def at_once(state: RunState) -> list[Event]:
        return [RunCancelled()]

    with patch.object(cancel, "ending", at_once), patch.object(steps, "ending", at_once):
        yield


@dataclass(frozen=True)
class Bug:
    what: str
    plant: Callable[[Trouble], AbstractContextManager[object]]
    noticed: tuple[str, ...]  # by which of the lab's checks, by their first word. One is enough.


BUGS = {
    "B1": Bug("doesn't check the ticket", no_ticket_check, ("3,",)),
    "B2": Bug("makes a new key for each try", new_key_for_each_try, ("1,",)),
    "B3": Bug("sends a blind tool again", send_blind_again, ("1,",)),
    "B4": Bug('believes the first "not found"', believe_not_found, ("1,",)),
    "B5": Bug('sends before it saves "sent"', send_before_saving, ("1,", "2,")),
    "B6": Bug("gives money back when it's unsure", release_when_unsure, ("4,",)),
    "B7": Bug("saves the result and the money apart", save_money_later, ("the tables",)),
    "B8": Bug("a yes counts for any amount", approve_by_name, ("5,",)),
    "B9": Bug("uses one key for the whole run", one_key_for_the_run, ("2,",)),
    "B10": Bug("a cancel forgets what was sent", forget_what_was_sent, ("a cancel",)),
}


def plant(name: str | None, trouble: Trouble) -> AbstractContextManager[object]:
    """Without a name, Latch stays as it is."""
    return nullcontext() if name is None else BUGS[name].plant(trouble)
