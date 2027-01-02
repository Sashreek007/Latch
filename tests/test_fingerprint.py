import subprocess
import sys
from datetime import date, timedelta
from typing import Any

import pytest
from psycopg import AsyncConnection

from latch.core.events import ActionPlanned, RunStarted
from latch.core.fingerprint import fingerprint
from latch.core.money import Money, usd
from latch.store.runs import append, history, start
from latch.tools.tool import tool
from tests.helpers import NOON

REFUND = {"order": 1045, "amount": usd("220")}


def test_the_same_action_has_the_same_one() -> None:
    other_order = dict(reversed(REFUND.items()))
    assert list(other_order) != list(REFUND)
    assert fingerprint("refund", other_order) == fingerprint("refund", REFUND)


@pytest.mark.parametrize(
    "name, arguments",
    [
        ("refund", REFUND | {"amount": usd("220.01")}),
        ("refund", REFUND | {"order": 1046}),
        ("refund", REFUND | {"order": "1045"}),
        ("refund", REFUND | {"note": None}),
        ("refund", {"order": 1045}),
        ("refund_", REFUND),
        ("refund", {"order": usd("220"), "amount": 1045}),
    ],
)
def test_any_change_makes_another_one(name: str, arguments: dict[str, Any]) -> None:
    assert fingerprint(name, arguments) != fingerprint("refund", REFUND)


def test_is_the_same_in_another_process() -> None:
    code = (
        "from latch.core.fingerprint import fingerprint;"
        "print(fingerprint('refund', {'amount': 220_000_000, 'order': 1045}))"
    )
    other = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert other.stdout.strip() == fingerprint("refund", REFUND)


@tool(kind="keyed", key_lifetime=timedelta(hours=1))
async def pay(key: str, to: dict[str, float], amount: Money, day: date, note: str = "") -> str:
    """A bit of everything."""
    return key


async def test_is_the_same_after_saving(database: AsyncConnection) -> None:
    arguments: dict[str, Any] = {
        "amount": "220.00",
        "to": {"zoe": 1e16, "ada": 0.5, "é": 1.0},  # Postgres gives 1e16 back as a whole number
        "day": "2030-01-01",
    }
    planned = ActionPlanned(action_id="a1", tool="pay", arguments=arguments)
    run_id = await start(database, RunStarted(agent="support", task="Help"), NOON)
    await append(database, run_id, 0, planned, "ready")
    [_, saved] = await history(database, run_id)

    assert isinstance(saved, ActionPlanned)
    assert list(saved.arguments) != list(arguments)
    before, after = (fingerprint("pay", pay.check(each.arguments)) for each in (planned, saved))
    assert before == after
    # What nobody wrote is in it too, because it's sent as well.
    assert before != fingerprint("pay", pay.check(arguments) | {"note": "Hi"})
