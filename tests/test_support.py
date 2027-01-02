from pathlib import Path

import pytest
from psycopg import AsyncConnection

from examples.support import tools
from examples.support.tools import add_note, look_up_order
from latch.core.actions import Refused


async def test_looks_up_an_order() -> None:
    assert await look_up_order(1042) == "One blue mug, delivered"


async def test_says_when_there_is_no_such_order() -> None:
    assert await look_up_order(1) == "There is no order 1"


def test_looking_up_an_order_changes_nothing() -> None:
    assert look_up_order.kind == "read"


async def test_notes_are_saved_in_the_shops_own_table(connection: AsyncConnection) -> None:
    await connection.execute((Path(tools.__file__).parent / "tables.sql").read_bytes())
    assert await add_note(connection, 1043, "Call Ada") == "Noted for order 1043"
    assert await add_note(connection, 1042, "It's broken") == "Noted for order 1042"
    with pytest.raises(Refused, match="There is no order 7"):
        await add_note(connection, 7, "Lost")

    cursor = await connection.execute("SELECT order_number, text FROM notes ORDER BY id")
    assert await cursor.fetchall() == [(1043, "Call Ada"), (1042, "It's broken")]
