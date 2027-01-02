"""Keeps track of the money: how much may be spent, and how much is set aside or gone."""

from collections.abc import Mapping
from uuid import UUID

from psycopg import AsyncConnection

from latch.core.money import Money, in_dollars


class NotEnough(Exception):
    """The budget doesn't have that much left. The model reads the message."""


async def create(connection: AsyncConnection, run_id: UUID, budgets: Mapping[str, Money]) -> None:
    """Gives a new run its own budgets. Nothing is spent yet."""
    for name, most in budgets.items():
        await connection.execute(
            "INSERT INTO budgets (run_id, name, most) VALUES (%s, %s, %s)", [run_id, name, most]
        )


async def hold(
    connection: AsyncConnection, run_id: UUID, action_id: str, name: str, amount: Money
) -> None:
    """Sets money aside for one try of an action, or raises NotEnough.

    Has to be in the transaction that saves the event.
    """
    cursor = await connection.execute(
        "SELECT id FROM budgets WHERE name = %s AND (run_id = %s OR run_id IS NULL)"
        " ORDER BY run_id NULLS LAST LIMIT 1",  # the run's own budget comes before a shared one
        [name, run_id],
    )
    row = await cursor.fetchone()
    if row is None:
        raise LookupError(f"This run has no budget {name!r}")
    budget_id: int = row[0]

    # Look and take in one command. In between, another run could take the same money.
    cursor = await connection.execute(
        "UPDATE budgets SET held = held + %(amount)s"
        " WHERE id = %(id)s AND spent + held + %(amount)s <= most",
        {"amount": amount, "id": budget_id},
    )
    if cursor.rowcount == 0:
        raise NotEnough(f"{name} has less than ${in_dollars(amount)} left")
    await connection.execute(
        "INSERT INTO holds (run_id, action_id, try, budget_id, amount, status)"
        " SELECT %(run)s, %(action)s, count(*) + 1, %(budget)s, %(amount)s, 'held'"
        " FROM holds WHERE run_id = %(run)s AND action_id = %(action)s",
        {"run": run_id, "action": action_id, "budget": budget_id, "amount": amount},
    )
