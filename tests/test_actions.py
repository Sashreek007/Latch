from itertools import product
from uuid import UUID

import pytest
from psycopg import AsyncConnection
from psycopg.errors import UniqueViolation

from latch.core.actions import MOVES, WrongMove
from latch.core.events import (
    ActionPlanned,
    ActionSent,
    ActionSettled,
    ActionUnsure,
    RunStarted,
)
from latch.store.actions import move
from latch.store.runs import append, history, start
from tests.helpers import NOON

STARTED = RunStarted(agent="support", task="My mug arrived broken")
ASK = ActionPlanned(action_id="a1", tool="model", arguments={})
SENT = ActionSent(action_id="a1")
ASKED = ActionSettled(action_id="a1", outcome="happened", result="Look it up")
LOOK_UP = ActionPlanned(action_id="a2", tool="look_up_order", arguments={"order": 1042})

ALLOWED = {
    ("planned", "sent"),
    ("planned", "settled"),
    ("sent", "settled"),
    ("sent", "unsure"),
    ("unsure", "settled"),
    ("unsure", "sent"),
}


async def actions(database: AsyncConnection, run_id: UUID) -> list[tuple[str, str, str]]:
    cursor = await database.execute(
        "SELECT action_id, tool, status FROM actions WHERE run_id = %s ORDER BY action_id",
        [run_id],
    )
    return await cursor.fetchall()


@pytest.mark.tables_by_hand
async def test_only_six_moves_are_allowed(database: AsyncConnection) -> None:
    run_id, other = [await start(database, STARTED, NOON) for _ in range(2)]
    pairs = list(product(MOVES, MOVES))
    assert len(pairs) == 16
    for now, to in pairs:
        for run in (run_id, other):
            await database.execute(
                "INSERT INTO actions VALUES (%s, %s, 'refund', %s)", [run, f"{now} {to}", now]
            )

    for now, to in pairs:
        if (now, to) in ALLOWED:
            await move(database, run_id, f"{now} {to}", to)
        else:
            with pytest.raises(WrongMove, match=f"'{now} {to}' can't be {to}"):
                await move(database, run_id, f"{now} {to}", to)

    assert set(await actions(database, run_id)) == {
        (f"{now} {to}", "refund", to if (now, to) in ALLOWED else now) for now, to in pairs
    }
    assert set(await actions(database, other)) == {
        (f"{now} {to}", "refund", now) for now, to in pairs
    }


async def test_each_event_keeps_its_action_up_to_date(database: AsyncConnection) -> None:
    run_id, other = [await start(database, STARTED, NOON) for _ in range(2)]
    await append(database, other, 0, ASK, "ready")
    assert await actions(database, run_id) == []

    await append(database, run_id, 0, ASK, "ready")
    assert await actions(database, run_id) == [("a1", "model", "planned")]
    await append(database, run_id, 0, SENT, "ready")
    assert await actions(database, run_id) == [("a1", "model", "sent")]
    unsure = ActionUnsure(action_id="a1", reason="TimeoutError()")
    await append(database, run_id, 0, unsure, "ready")
    assert await actions(database, run_id) == [("a1", "model", "unsure")]
    await append(database, run_id, 0, SENT, "ready")
    assert await actions(database, run_id) == [("a1", "model", "sent")]
    await append(database, run_id, 0, ASKED, "ready")
    await append(database, run_id, 0, LOOK_UP, "ready")

    assert await actions(database, run_id) == [
        ("a1", "model", "settled"),
        ("a2", "look_up_order", "planned"),
    ]
    assert await actions(database, other) == [("a1", "model", "planned")]


async def test_a_wrong_move_saves_nothing(database: AsyncConnection) -> None:
    run_id = await start(database, STARTED, NOON)
    with pytest.raises(WrongMove):
        await append(database, run_id, 0, ASKED, "ready")  # it was never planned

    await append(database, run_id, 0, ASK, "ready")
    with pytest.raises(UniqueViolation):
        await append(database, run_id, 0, ASK, "ready")
    await append(database, run_id, 0, ASKED, "ready")
    with pytest.raises(WrongMove, match="'a1' can't be settled"):
        await append(database, run_id, 0, ASKED, "done")

    assert await history(database, run_id) == [STARTED, ASK, ASKED]
    cursor = await database.execute("SELECT status, next_seq FROM runs")
    assert await cursor.fetchall() == [("ready", 4)]


async def test_a_crash_while_saving_leaves_no_action(
    database: AsyncConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_id = await start(database, STARTED, NOON)

    def crash(event: object) -> str:
        raise RuntimeError("Crashed before the event was saved")

    monkeypatch.setattr("latch.store.runs.to_json", crash)
    with pytest.raises(RuntimeError):
        await append(database, run_id, 0, ASK, "ready")

    assert await actions(database, run_id) == []
