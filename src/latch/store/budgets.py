"""Keeps track of the money: how much may be spent, and how much is set aside or gone."""

from collections.abc import Mapping
from dataclasses import dataclass
from uuid import UUID

from psycopg import AsyncConnection

from latch.core.events import EmptyBudget
from latch.core.money import NOTHING, Money, in_dollars


class NotEnough(Exception):
    """The budget doesn't have that much left. The model or a person reads the message."""

    def __init__(self, budget: str, shared: bool, left: Money, needed: Money) -> None:
        whose = "The budget that all runs share" if shared else "This run's budget"
        super().__init__(
            f"{whose} for {budget} has ${in_dollars(left)} left, and this needs"
            f" ${in_dollars(needed)}"
        )
        self.empty = EmptyBudget(name=budget, shared=shared)


async def create(connection: AsyncConnection, run_id: UUID, budgets: Mapping[str, Money]) -> None:
    """Gives a new run its own budgets. Nothing is spent yet."""
    for name, most in budgets.items():
        await connection.execute(
            "INSERT INTO budgets (run_id, name, most) VALUES (%s, %s, %s)", [run_id, name, most]
        )


async def share(connection: AsyncConnection, name: str, most: Money) -> None:
    """Sets a limit for all runs together. What they've spent from it still counts."""
    await connection.execute(
        "INSERT INTO budgets (name, most) VALUES (%s, %s)"
        " ON CONFLICT (run_id, name) DO UPDATE SET most = excluded.most",
        [name, most],
    )


async def add(connection: AsyncConnection, run_id: UUID, name: str, more: Money) -> None:
    """Raises the limit of one run. Has to be in the transaction that saves the event."""
    await connection.execute(
        "UPDATE budgets SET most = most + %s WHERE run_id = %s AND name = %s", [more, run_id, name]
    )


@dataclass(frozen=True)
class Budget:
    name: str
    shared: bool
    most: Money
    held: Money
    spent: Money


async def overview(connection: AsyncConnection, run_id: UUID | None) -> list[Budget]:
    """The budgets that a run has to keep to, or without a run, the ones that all runs share."""
    cursor = await connection.execute(
        "SELECT name, run_id IS NULL, most, held, spent FROM budgets"
        " WHERE run_id = %s OR run_id IS NULL ORDER BY name, run_id",
        [run_id],
    )
    return [Budget(*row) for row in await cursor.fetchall()]


async def hold(
    connection: AsyncConnection, run_id: UUID, action_id: str, name: str, amount: Money
) -> None:
    """Sets money aside for one try of an action, or raises NotEnough.

    The run can have a budget with this name, and all runs can share one. If there are both, both
    need to have enough. Has to be in the transaction that saves the event.
    """
    cursor = await connection.execute(
        "SELECT id, run_id IS NULL FROM budgets WHERE name = %s AND (run_id = %s OR run_id IS NULL)"
        " ORDER BY run_id",  # the shared one comes last, so others wait for it as short as possible
        [name, run_id],
    )
    budgets = await cursor.fetchall()
    if not budgets:
        raise LookupError(f"This run has no budget {name!r}, and there's no shared one")
    cursor = await connection.execute(
        "SELECT coalesce(max(try), 0) + 1 FROM holds WHERE run_id = %s AND action_id = %s",
        [run_id, action_id],
    )
    [(number,)] = await cursor.fetchall()

    for budget_id, shared in budgets:
        # Look and take in one command. In between, another run could take the same money.
        cursor = await connection.execute(
            "UPDATE budgets SET held = held + %(amount)s"
            " WHERE id = %(id)s AND spent + held + %(amount)s <= most",
            {"amount": amount, "id": budget_id},
        )
        if cursor.rowcount == 0:
            cursor = await connection.execute(
                "SELECT greatest(most - held - spent, 0) FROM budgets WHERE id = %s", [budget_id]
            )
            [(left,)] = await cursor.fetchall()
            raise NotEnough(name, shared, left, needed=amount)
        await connection.execute(
            "INSERT INTO holds (run_id, action_id, try, budget_id, amount, status)"
            " VALUES (%s, %s, %s, %s, %s, 'held')",
            [run_id, action_id, number, budget_id, amount],
        )


async def settle(
    connection: AsyncConnection, run_id: UUID, action_id: str, cost: Money | None
) -> None:
    """Gives back the money that's held for an action, except for what it cost.

    None means that it cost all of it. It can also have cost more. Does nothing if no money is held.
    Has to be in the transaction that saves the event.
    """
    cursor = await connection.execute(
        "UPDATE holds SET status = %s WHERE run_id = %s AND action_id = %s AND status = 'held'"
        " RETURNING budget_id, amount",
        ["released" if cost == NOTHING else "spent", run_id, action_id],
    )
    for budget_id, amount in await cursor.fetchall():
        await connection.execute(
            "UPDATE budgets SET held = held - %s, spent = spent + %s WHERE id = %s",
            [amount, amount if cost is None else cost, budget_id],
        )
