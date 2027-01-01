import asyncio
import signal
import subprocess
import sys
from pathlib import Path
from typing import LiteralString
from uuid import uuid4

import pytest
from psycopg import AsyncConnection
from psycopg.conninfo import make_conninfo
from typer.testing import CliRunner, Result

from latch.cli.app import app
from latch.store.database import LOCAL

TASK = "Where is order 1042?"
LINES = """\
  1  run_started     'Where is order 1042?'
  2  action_planned  model {}
  3  action_settled  happened: '{"type":"use_tool","tool":"look_up_order","arguments":{"order":1042}}'
  4  action_planned  look_up_order {'order': 1042}
  5  action_settled  happened: 'One blue mug, delivered'
  6  action_planned  model {}
  7  action_settled  happened: '{"type":"answer","text":"Order 1042 is one blue mug, and it was delivered."}'
  8  run_finished    'Order 1042 is one blue mug, and it was delivered.'
""".splitlines()  # noqa: E501


def latch(*words: str) -> Result:
    return CliRunner().invoke(app, words)


@pytest.fixture(autouse=True)
def settings(database: AsyncConnection, monkeypatch: pytest.MonkeyPatch) -> None:
    """The commands use the test's database, and an agent that doesn't wait."""
    address = make_conninfo(LOCAL, dbname=database.info.dbname)
    monkeypatch.setenv("LATCH_DATABASE_URL", address)
    monkeypatch.setenv("LATCH_AGENTS", "tests.quick")


def test_start_work_and_show() -> None:
    run_id = latch("start", "support", TASK).output.strip()
    assert latch("show", run_id).output.splitlines() == LINES[:1]

    assert latch("work").output.splitlines() == [f"Run {run_id}", *LINES[1:]]
    assert latch("show", run_id).output.splitlines() == LINES

    assert latch("work").output == "Nothing to do. Every run is done.\n"


def test_work_takes_the_oldest_run_first() -> None:
    first, second = (latch("start", "support", TASK).output.strip() for _ in range(2))

    assert latch("work").output.startswith(f"Run {first}")
    assert latch("work").output.startswith(f"Run {second}")


def test_carries_on_after_ctrl_c(monkeypatch: pytest.MonkeyPatch) -> None:
    run_id = latch("start", "support", TASK).output.strip()

    # The real command, with the example's agent, which waits a second before it answers.
    monkeypatch.setenv("LATCH_AGENTS", "examples.support.agent")
    command = [Path(sys.executable).parent / "latch", "work"]
    with subprocess.Popen(command, stdout=subprocess.PIPE, text=True) as worker:
        assert worker.stdout is not None
        assert [worker.stdout.readline().rstrip() for _ in range(2)] == [f"Run {run_id}", LINES[1]]
        worker.send_signal(signal.SIGINT)
        assert "Type `latch work` to carry on." in worker.stdout.read()
    assert worker.returncode == 130

    monkeypatch.setenv("LATCH_AGENTS", "tests.quick")
    assert latch("work").output.splitlines() == [f"Run {run_id}", *LINES[2:]]


def test_says_when_there_is_no_such_agent(monkeypatch: pytest.MonkeyPatch) -> None:
    wrong_name = latch("start", "suport", TASK)
    assert wrong_name.exit_code == 1
    assert "There is no agent 'suport' in tests.quick, only: support" in wrong_name.output

    monkeypatch.setenv("LATCH_AGENTS", "no.such.module")
    wrong_module = latch("start", "support", TASK)
    assert wrong_module.exit_code == 1
    assert "Can't load the agents in no.such.module" in wrong_module.output

    assert latch("work").output == "Nothing to do. Every run is done.\n"


def test_says_when_there_is_no_such_run() -> None:
    run_id = str(uuid4())

    result = latch("show", run_id)

    assert result.exit_code == 1
    assert result.output == f"There is no run {run_id}\n"


@pytest.mark.parametrize(
    "old", ["DROP TABLE events, runs", "ALTER TABLE runs DROP wake_at"], ids=["missing", "too old"]
)
async def test_says_when_the_tables_need_an_update(
    database: AsyncConnection, old: LiteralString
) -> None:
    await database.execute(old)

    result = await asyncio.to_thread(latch, "work")

    assert result.exit_code == 1
    assert result.output == ("Latch's tables are missing or too old. Type `latch migrate` first.\n")
