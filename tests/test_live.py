"""A browser that follows a run. Here the API is a real server, because connections break."""

import asyncio
import json
import socket
from collections.abc import AsyncGenerator, Sequence
from contextlib import aclosing
from datetime import timedelta
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
import uvicorn
from psycopg import AsyncConnection

from examples.support.agent import support
from latch.api import app as api
from latch.api.login import Login
from latch.core.events import Event
from latch.core.state import RunState, apply, fold
from latch.store.clock import PostgresClock
from latch.store.database import LOCAL
from latch.store.runs import LEASE, append, claim, history, renew, start
from latch.worker.loop import take_a_turn
from tests.helpers import TASK, another, ignore, stop

type Message = dict[str, Any]


@pytest.fixture
async def browser(
    database: AsyncConnection, monkeypatch: pytest.MonkeyPatch
) -> AsyncGenerator[httpx.AsyncClient]:
    """It's signed in. The API looks for news a hundred times a second, so the tests are fast."""
    monkeypatch.setenv("LATCH_DATABASE_URL", f"{LOCAL.rpartition('/')[0]}/{database.info.dbname}")
    monkeypatch.setattr(api, "EVERY", 0.01)
    with socket.create_server(("127.0.0.1", 0)) as place:
        login = Login(f"http://127.0.0.1:{place.getsockname()[1]}")
        app = api.create_app({"support": support}, login)
        server = uvicorn.Server(uvicorn.Config(app, log_level="warning"))
        serving = asyncio.create_task(server.serve([place]))
        address = f"{login.address}/api"
        async with httpx.AsyncClient(base_url=address, timeout=5, trust_env=False) as client:
            await client.get(login.link or "")
            yield client
        server.should_exit = True
        await serving


async def follow(
    browser: httpx.AsyncClient, run_id: UUID, last: str | None = None
) -> AsyncGenerator[Message]:
    """What a browser gets, until the server ends it. `last` is the number that it has already."""
    headers = {} if last is None else {"Last-Event-ID": last}
    message: Message = {}
    async with browser.stream("GET", f"/runs/{run_id}/events", headers=headers) as answer:
        assert answer.status_code == 200
        assert answer.headers["content-type"].startswith("text/event-stream")
        async for line in answer.aiter_lines():
            name, _, value = line.partition(": ")
            if name == "data":
                message = json.loads(value)
            elif name == "id":
                message["last"] = value
            elif not line and message:
                yield message
                message = {}


async def begin(database: AsyncConnection) -> UUID:
    return await start(database, support.new_run(TASK), await PostgresClock(database).now())


async def whole_run(database: AsyncConnection) -> list[Event]:
    """What happens in a run from beginning to end."""
    run_id = await begin(database)
    while await take_a_turn(
        database, PostgresClock(database), LEASE, {"support": support}, ignore, stop
    ):
        pass
    return await history(database, run_id)


async def save(database: AsyncConnection, run_id: UUID, event: Event) -> None:
    state: RunState = apply(fold(await history(database, run_id)), event)
    await append(database, run_id, 0, event, state.status)


def numbers(messages: Sequence[Message]) -> list[int]:
    return [event["number"] for message in messages for event in message["events"]]


async def test_a_run_from_beginning_to_end(
    database: AsyncConnection, browser: httpx.AsyncClient
) -> None:
    run_id = await begin(database)

    async def watch() -> list[Message]:
        return [message async for message in follow(browser, run_id)]  # it ends by itself

    watching = asyncio.create_task(watch())
    async with await another(database) as connection:
        while await take_a_turn(
            connection, PostgresClock(connection), LEASE, {"support": support}, ignore, stop
        ):
            pass
    messages = await watching

    shown = (await browser.get(f"/runs/{run_id}")).json()
    assert [event for message in messages for event in message["events"]] == shown["events"]
    assert messages[-1]["where"]["place"] == "done"
    assert messages[-1]["last"] == "11"
    assert len(messages) > 1  # it didn't only come at the end


async def test_a_lost_connection_at_every_place(
    database: AsyncConnection, browser: httpx.AsyncClient
) -> None:
    first, *rest = await whole_run(database)
    for cut in range(1, len(rest) + 1):
        now = await PostgresClock(database).now()
        run_id = await start(database, first, now)  # pyright: ignore[reportArgumentType]
        got: list[Message] = []
        async with aclosing(follow(browser, run_id)) as messages:
            got.append(await anext(messages))
            for event in rest[: cut - 1]:
                await save(database, run_id, event)
                got.append(await anext(messages))
        await save(database, run_id, rest[cut - 1])  # nobody is connected
        async with aclosing(follow(browser, run_id, got[-1]["last"])) as messages:
            got.append(await anext(messages))
            for event in rest[cut:]:
                await save(database, run_id, event)
                got.append(await anext(messages))
        assert numbers(got) == list(range(1, len(rest) + 2)), f"cut after {cut}"


async def test_also_says_who_has_the_run(
    database: AsyncConnection, browser: httpx.AsyncClient
) -> None:
    """That changes without any event, so nobody could see it in the list of events."""
    run_id, clock = await begin(database), PostgresClock(database)
    async with aclosing(follow(browser, run_id)) as messages:
        assert (await anext(messages))["where"]["worker"] is None
        await claim(database, await clock.now(), LEASE, ["support"], "Ann")
        taken = await anext(messages)
        assert (taken["where"]["place"], taken["where"]["worker"]) == ("borrowed", "Ann")
        assert taken["events"] == []
        assert taken["last"] == "1"

        await renew(database, run_id, 1, await clock.now(), timedelta(seconds=0.2))
        heard = await anext(messages)
        assert heard["where"]["heard_at"] > taken["where"]["heard_at"]
        silent = await anext(messages)  # only because time has passed
        assert (silent["where"]["place"], silent["where"]["worker"]) == ("ready", "Ann")
        assert silent["now"] >= heard["where"]["lease_ends_at"]


async def test_says_nothing_if_nothing_is_new(
    database: AsyncConnection, browser: httpx.AsyncClient
) -> None:
    run_id = await begin(database)
    async with aclosing(follow(browser, run_id)) as messages:
        await anext(messages)
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(anext(messages), 0.2)


async def test_ends_with_the_login(database: AsyncConnection, browser: httpx.AsyncClient) -> None:
    run_id = await begin(database)
    async with aclosing(follow(browser, run_id)) as messages:
        await anext(messages)
        cookies = dict(browser.cookies)
        await browser.post("/logout")
        with pytest.raises(StopAsyncIteration):
            await asyncio.wait_for(anext(messages), 1)
    browser.cookies.update(cookies)
    assert (await browser.get(f"/runs/{run_id}/events")).status_code == 401


async def test_ends_when_postgres_hangs_up(
    database: AsyncConnection, browser: httpx.AsyncClient, caplog: pytest.LogCaptureFixture
) -> None:
    """The browser comes back by itself, and then it gets the rest."""
    run_id = await begin(database)
    async with aclosing(follow(browser, run_id)) as messages:
        await anext(messages)
        await database.execute(
            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity"
            " WHERE datname = current_database() AND pid <> pg_backend_pid()"
        )
        with pytest.raises(StopAsyncIteration):
            await asyncio.wait_for(anext(messages), 1)
    assert caplog.text == ""
    async with aclosing(follow(browser, run_id, "0")) as messages:
        assert numbers([await anext(messages)]) == [1]


async def test_a_closed_page_leaves_nothing_behind(
    database: AsyncConnection, browser: httpx.AsyncClient
) -> None:
    async def connections() -> int:
        cursor = await database.execute(
            "SELECT count(*) FROM pg_stat_activity"
            " WHERE datname = current_database() AND pid <> pg_backend_pid()"
        )
        [[found]] = await cursor.fetchall()
        return found

    run_id = await begin(database)
    async with aclosing(follow(browser, run_id)) as messages:
        await anext(messages)
        assert await connections() == 1
    async with asyncio.timeout(2):
        while await connections():
            await asyncio.sleep(0.01)


async def test_a_wrong_address(database: AsyncConnection, browser: httpx.AsyncClient) -> None:
    assert (await browser.get(f"/runs/{uuid4()}/events")).status_code == 404
    run_id = await begin(database)
    answer = await browser.get(f"/runs/{run_id}/events", headers={"Last-Event-ID": "-1"})
    assert answer.status_code == 422
