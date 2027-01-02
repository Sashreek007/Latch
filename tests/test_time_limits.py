"""Tools and models that never come back."""

import asyncio
from collections.abc import Sequence
from datetime import timedelta
from uuid import UUID

import pytest
from psycopg import AsyncConnection

from latch.core.actions import Found, NotFound
from latch.core.events import (
    ActionSettled,
    ActionUnsure,
    Event,
    RunFinished,
    RunStarted,
    RunWaiting,
    TryFailed,
)
from latch.core.money import NOTHING, Money, usd
from latch.core.steps import Answer, UseTool
from latch.models.model import Reply
from latch.models.scripted import ScriptedModel
from latch.store.runs import history, start
from latch.tools.tool import Tool, tool
from latch.worker import loop
from latch.worker.loop import Agent
from tests.helpers import NOON, PretendClock, work_for

SHORT = timedelta(milliseconds=50)
TOO_LONG = "TimeoutError('It took longer than 0.05 seconds')"


async def run_with(database: AsyncConnection, hangs: Tool) -> list[Event]:
    """A run that uses this tool and then answers. Returns its events after the plan to use it."""
    script = [UseTool(tool=hangs.name, arguments={}), Answer(text="Done")]
    run_id = await start(database, RunStarted(agent="support", task="Help"), NOON)
    agent = Agent("support", ScriptedModel(script), [hangs])
    await work_for(60, database, PretendClock(), agent)
    return (await history(database, run_id))[5:]


def test_a_tool_has_ten_minutes_and_a_model_has_two() -> None:
    @tool(kind="read")
    async def look() -> str:
        return ""

    assert look.time_limit == timedelta(minutes=10)
    assert loop.ASK_WITHIN == timedelta(minutes=2)


async def test_a_tool_that_never_comes_back_is_unsure(database: AsyncConnection) -> None:
    calls: list[int] = []

    @tool(kind="read", time_limit=SHORT)
    async def hangs_once() -> str:
        calls.append(1)
        if len(calls) == 1:
            await asyncio.sleep(3600)
        return "Here I am"

    events = await run_with(database, hangs_once)
    assert events[1] == ActionUnsure(action_id="a2", reason=TOO_LONG)
    assert events[3] == ActionSettled(action_id="a2", outcome="happened", result="Here I am")
    assert events[-1] == RunFinished(answer="Done")


async def test_a_run_doesnt_stay_with_it_forever(database: AsyncConnection) -> None:
    @tool(kind="blind", time_limit=SHORT)
    async def always_hangs() -> str:
        await asyncio.sleep(3600)
        return ""

    events = await run_with(database, always_hangs)
    assert events[1:] == [
        ActionUnsure(action_id="a2", reason=TOO_LONG),
        RunWaiting(reason="Nobody knows if always_hangs happened"),
    ]


async def test_what_a_slow_local_tool_wrote_is_undone(database: AsyncConnection) -> None:
    await database.execute("CREATE TABLE words (word text)")
    calls: list[int] = []

    @tool(kind="local", time_limit=SHORT)
    async def writes(connection: AsyncConnection) -> str:
        calls.append(1)
        await connection.execute("INSERT INTO words VALUES (%s)", [f"try {len(calls)}"])
        if len(calls) == 1:
            await connection.execute("SELECT pg_sleep(60)")  # it's Postgres that doesn't answer
        if len(calls) == 2:
            await asyncio.sleep(3600)
        return "Written"

    events = await run_with(database, writes)
    written = ActionSettled(action_id="a2", outcome="happened", result="Written")
    assert events[:3] == [TryFailed(reason=TOO_LONG), TryFailed(reason=TOO_LONG), written]
    cursor = await database.execute("SELECT word FROM words")
    assert await cursor.fetchall() == [("try 3",)]


async def test_a_lookup_has_a_limit_too(database: AsyncConnection) -> None:
    looks: list[int] = []

    async def look(key: str) -> Found | NotFound:
        looks.append(1)
        if len(looks) == 1:
            await asyncio.sleep(3600)
        return Found("It's there")

    @tool(kind="lookup", lookup=look, late_window=timedelta(seconds=1), time_limit=SHORT)
    async def loses_replies(key: str) -> str:
        raise ConnectionError

    events = await run_with(database, loses_replies)
    found = ActionSettled(action_id="a2", outcome="happened", result="It's there")
    assert events[1:4] == [
        ActionUnsure(action_id="a2", reason="ConnectionError()"),
        TryFailed(reason=TOO_LONG),
        found,
    ]


async def test_a_tools_own_timeout_keeps_its_words(database: AsyncConnection) -> None:
    @tool(kind="blind")
    async def gives_up() -> str:
        raise TimeoutError("No line")

    events = await run_with(database, gives_up)
    assert events[1] == ActionUnsure(action_id="a2", reason="TimeoutError('No line')")


@pytest.mark.parametrize("slow", ["ask", "most_it_can_cost"])
async def test_the_model_has_a_limit_too(
    database: AsyncConnection, monkeypatch: pytest.MonkeyPatch, slow: str
) -> None:
    monkeypatch.setattr(loop, "ASK_WITHIN", SHORT)
    calls: list[str] = []

    async def maybe_hang(method: str) -> None:
        calls.append(method)
        if calls == [slow] or calls == ["most_it_can_cost", slow]:
            await asyncio.sleep(3600)

    class Model:
        async def most_it_can_cost(self, events: Sequence[Event]) -> Money:
            await maybe_hang("most_it_can_cost")
            return usd("0.10")

        async def ask(self, events: Sequence[Event]) -> Reply:
            await maybe_hang("ask")
            return Reply(Answer(text="Hi"), usd("0.01"))

    budgets = {"model": usd("1")}
    started = RunStarted(agent="support", task="Help", budgets=budgets)
    run_id: UUID = await start(database, started, NOON)
    await work_for(10, database, PretendClock(), Agent("support", Model(), []))

    events = await history(database, run_id)
    lost = ActionUnsure(action_id="a1", reason=TOO_LONG)
    assert (lost if slow == "ask" else TryFailed(reason=TOO_LONG)) in events
    assert events[-1] == RunFinished(answer="Hi")
    cursor = await database.execute("SELECT held, spent FROM budgets")
    spent = usd("0.11") if slow == "ask" else usd("0.01")  # a lost answer may have been billed
    assert await cursor.fetchall() == [(NOTHING, spent)]
