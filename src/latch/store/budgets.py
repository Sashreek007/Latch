"""Keeps track of the money: how much may be spent, and how much is set aside or gone."""

from collections.abc import Mapping
from uuid import UUID

from psycopg import AsyncConnection

from latch.core.money import Money


async def create(connection: AsyncConnection, run_id: UUID, budgets: Mapping[str, Money]) -> None:
    """Gives a new run its own budgets. Nothing is spent yet."""
    for name, most in budgets.items():
        await connection.execute(
            "INSERT INTO budgets (run_id, name, most) VALUES (%s, %s, %s)", [run_id, name, most]
        )
