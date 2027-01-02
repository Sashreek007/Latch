from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Thread

import httpx
import pytest
from psycopg import AsyncConnection

from examples.services.warehouse import Warehouse
from examples.support import tools
from examples.support.tools import add_note, call, find_parcel, look_up_order, ship_replacement
from latch.core.actions import Found, NotFound, Refused, TryLater
from tests.helpers import running


async def test_looks_up_an_order() -> None:
    assert await look_up_order(1042) == "One blue mug for $8.00, delivered"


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


async def test_the_warehouse_finds_what_it_shipped(monkeypatch: pytest.MonkeyPatch) -> None:
    with running(Warehouse(port=0)) as client:
        monkeypatch.setattr(tools, "WAREHOUSE", str(client.base_url).rstrip("/"))
        assert await find_parcel("k1", order=1042) == NotFound()
        await ship_replacement("k0", order=1043)
        shipped = await ship_replacement("k1", order=1042)
        assert shipped == "Parcel p2: a new mug for order 1042"
        assert await find_parcel("k1", order=1042) == Found(shipped)  # as if it had replied
        assert await find_parcel("k2", order=1042) == NotFound()


class OneAnswer(BaseHTTPRequestHandler):
    """A service that always gives the same answer."""

    status = 200

    def do_GET(self) -> None:
        self.send_response(self.status)
        self.end_headers()
        self.wfile.write(b'{"error": "Sorry"}')

    def log_message(self, format: str, *args: object) -> None:
        pass


@pytest.mark.parametrize(
    ("status", "error"),
    [
        *((status, Refused) for status in (400, 402, 404, 422)),
        *((status, httpx.HTTPStatusError) for status in (401, 403, 408, 409, 500, 502)),
        *((status, TryLater) for status in (429, 503)),
    ],
)
async def test_not_every_bad_answer_is_a_no(status: int, error: type[Exception]) -> None:
    """With a 409, for example, an earlier request with the same key may still get a yes."""
    with HTTPServer(("127.0.0.1", 0), OneAnswer) as server:
        OneAnswer.status = status
        Thread(target=server.handle_request, daemon=True).start()
        with pytest.raises(error):
            await call("GET", f"http://127.0.0.1:{server.server_port}")
