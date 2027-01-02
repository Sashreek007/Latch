"""Compares the tables with the events that they follow from."""

from collections.abc import Mapping
from itertools import pairwise
from typing import LiteralString
from uuid import UUID

from psycopg import AsyncConnection
from psycopg.rows import TupleRow

from latch.core.events import from_json
from latch.core.money import Money, in_dollars
from latch.core.rebuild import rebuild
from latch.core.state import fold


async def check(connection: AsyncConnection, run_id: UUID) -> list[str]:
    """What doesn't fit, one sentence for each problem. Nothing means that everything fits."""
    async with connection.transaction():
        # A worker may be saving something right now. So look at everything as it was at one moment.
        await connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")

        async def read(query: LiteralString) -> list[TupleRow]:
            return await (await connection.execute(query, [run_id])).fetchall()

        rows = await read("SELECT seq, data::text, ticket FROM events WHERE run_id = %s ORDER BY 1")
        if not rows:
            raise LookupError(f"There is no run {run_id}")
        [(status, next_seq, ticket)] = await read(
            "SELECT status, next_seq, ticket FROM runs WHERE id = %s"
        )
        actions = await read("SELECT action_id, tool, status FROM actions WHERE run_id = %s")
        budgets = await read("SELECT name, most, held, spent FROM budgets WHERE run_id = %s")
        holds = await read(
            # The same try can hold money in the run's own budget and in the shared one.
            "SELECT DISTINCT action_id, try, name, amount, status FROM holds"
            " JOIN budgets ON budget_id = budgets.id WHERE holds.run_id = %s"
        )

    events = [from_json(data) for _, data, _ in rows]
    right = rebuild(events)
    problems: list[str] = []

    def compare(what: str, table: Mapping[str, object], after: Mapping[str, object]) -> None:
        for name in sorted(table.keys() | after.keys()):
            one, other = table.get(name, "missing"), after.get(name, "missing")
            if one != other:
                problems.append(f"{what} {name}: {one} in the table, {other} after the events")

    compare(
        "Run",
        {"status": status, "next event": next_seq},
        {"status": fold(events).status, "next event": len(events) + 1},
    )
    compare(
        "Action",
        {action_id: f"{tool}, {status}" for action_id, tool, status in actions},
        {action_id: f"{tool}, {status}" for action_id, (tool, status) in right.actions.items()},
    )
    compare(
        "Budget",
        {name: budget(most, held, spent) for name, most, held, spent in budgets},
        {name: budget(book.most, book.held, book.spent) for name, book in right.budgets.items()},
    )
    tries: dict[str, str] = {}
    for action_id, number, name, amount, status in holds:
        each = f"{action_id}, try {number}, from {name}"
        money = f"${in_dollars(amount)} {status}"
        tries[each] = f"{tries[each]} and {money}" if each in tries else money
    compare(
        "Money for",
        tries,
        {
            f"{hold.action_id}, try {hold.number}, from {hold.budget}": (
                f"${in_dollars(hold.amount)} {hold.status}"
            )
            for hold in right.holds
        },
    )

    if [seq for seq, _, _ in rows] != list(range(1, len(rows) + 1)):
        problems.append("An event is missing in between")
    saved = [(f"Event {seq}", number) for seq, _, number in rows if number is not None]
    for (before, earlier), (after, later) in pairwise([*saved, ("The run", ticket)]):
        if later < earlier:
            problems.append(f"{after} has ticket {later}, but {before} before it has {earlier}")
    return problems


def budget(most: Money, held: Money, spent: Money) -> str:
    return f"${in_dollars(held)} held and ${in_dollars(spent)} spent of ${in_dollars(most)}"
