import asyncio
import os
import signal
import subprocess
import sys
from datetime import timedelta
from pathlib import Path
from typing import LiteralString
from uuid import UUID, uuid4

import pytest
from psycopg import AsyncConnection
from psycopg.conninfo import make_conninfo
from typer.testing import CliRunner, Result

from latch.cli.app import app
from latch.core.events import (
    ActionPlanned,
    ActionSent,
    ActionSettled,
    ActionUnsure,
    EmptyBudget,
    Event,
    Hold,
    RunFinished,
    RunStarted,
    RunStopped,
    RunWaiting,
)
from latch.core.money import usd
from latch.core.state import apply, fold
from latch.store import runs
from latch.store.budgets import share
from latch.store.clock import PostgresClock
from latch.store.database import LOCAL
from latch.store.runs import append, history, overview, start
from tests.helpers import LINES, TASK

FINISHING = "Finishing this step first. Press Ctrl-C again to stop at once.\n"


def latch(*words: str) -> Result:
    return CliRunner().invoke(app, words)


def work(lines: int) -> list[str]:
    """Starts a real worker, reads this many lines, and presses Ctrl-C.

    Returns these lines, and what it still prints after that.
    """
    command = [Path(sys.executable).parent / "latch", "work"]
    with subprocess.Popen(command, stdout=subprocess.PIPE, text=True) as worker:
        assert worker.stdout is not None
        name = os.environ.get("LATCH_WORKER") or worker.pid
        hello = f"Worker {name}. Until Ctrl-C, it works on the runs of: support, "
        assert worker.stdout.readline().startswith(hello)
        printed = [worker.stdout.readline().rstrip() for _ in range(lines)]
        worker.send_signal(signal.SIGINT)
        *more, empty, stopped = worker.stdout.read().splitlines()
        assert (empty, stopped) == ("", "Stopped. Type `latch work` to carry on.")
    assert worker.returncode == 130
    return printed + more


@pytest.fixture(autouse=True)
def settings(database: AsyncConnection, monkeypatch: pytest.MonkeyPatch) -> None:
    """The commands use the test's database, and an agent that doesn't wait."""
    address = make_conninfo(LOCAL, dbname=database.info.dbname)
    monkeypatch.setenv("LATCH_DATABASE_URL", address)
    monkeypatch.setenv("LATCH_AGENTS", "tests.quick")


def test_start_work_and_show() -> None:
    run_id = latch("start", "support", TASK).output.strip()
    assert latch("show", run_id).output.splitlines() == LINES[:1]

    assert work(10) == [f"{run_id[:8]}  {line}" for line in LINES[1:]]
    assert latch("show", run_id).output.splitlines() == LINES


async def test_a_new_run_gets_the_budgets_of_its_agent(
    database: AsyncConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LATCH_AGENTS", "examples.support.agent")
    without = (await asyncio.to_thread(latch, "start", "support", TASK)).output.strip()
    with_one = (await asyncio.to_thread(latch, "start", "refunds", TASK)).output.strip()

    cursor = await database.execute("SELECT run_id, name, most FROM budgets")
    assert await cursor.fetchall() == [(UUID(with_one), "refunds", 300_000_000)]
    for run_id, budgets in ((with_one, {"refunds": usd("300")}), (without, {})):
        [started] = await history(database, UUID(run_id))
        assert isinstance(started, RunStarted)
        assert started.budgets == budgets


async def test_show_says_how_much_is_held_and_spent(database: AsyncConnection) -> None:
    now = await PostgresClock(database).now()
    started = RunStarted(agent="support", task=TASK, budgets={"refunds": usd("300")})
    run_id = await start(database, started, now)
    planned = ActionPlanned(action_id="a1", tool="refund", arguments={"amount": "8.5"})
    sent = ActionSent(action_id="a1", hold=Hold(budget="refunds", amount=usd("8.5")))
    settled = ActionSettled(action_id="a1", outcome="happened", result="Ok", cost=usd("8"))
    for event in (planned, sent, settled):
        await append(database, run_id, 0, event, "ready")

    shown = await asyncio.to_thread(latch, "show", str(run_id))
    assert shown.output.splitlines()[-2:] == [
        "  3  action_sent     holds $8.50 of refunds",
        "  4  action_settled  happened: 'Ok' for $8.00",
    ]


def test_sets_and_shows_the_shared_budgets(database: AsyncConnection) -> None:
    assert latch("budgets").output == "No budgets\n"

    parcels = "parcels       all runs  $0.00 spent and $0.00 held, of $50.00\n"
    refunds = "refunds       all runs  $0.00 spent and $0.00 held, of $1000.50\n"
    assert latch("budget", "parcels", "50").output == parcels
    assert latch("budget", "refunds", "10").output == refunds.replace("1000.50", "10.00")
    assert latch("budget", "refunds", "1000.50").output == refunds  # that one is changed
    assert latch("budgets").output == parcels + refunds


@pytest.mark.parametrize("dollars", ["lots", "-5", "0.001"])
def test_a_budget_is_an_amount_in_dollars(database: AsyncConnection, dollars: str) -> None:
    result = latch("budget", "refunds", "--", dollars)
    assert (result.exit_code, result.stderr) == (1, 'Write dollars like "8.50"\n')
    assert latch("budgets").output == "No budgets\n"


async def test_shows_what_a_run_may_spend(database: AsyncConnection) -> None:
    now = await PostgresClock(database).now()
    started = RunStarted(agent="support", task=TASK, budgets={"refunds": usd("300")})
    run_id = await start(database, started, now)
    await start(database, started, now)
    sent = ActionSent(action_id="a1", hold=Hold(budget="refunds", amount=usd("8.5")))
    for event in (ActionPlanned(action_id="a1", tool="refund", arguments={}), sent):
        await append(database, run_id, 0, event, "ready")
    await share(database, "parcels", usd("50"))

    shown = await asyncio.to_thread(latch, "budgets", str(run_id))
    assert shown.output.splitlines() == [
        "parcels       all runs  $0.00 spent and $0.00 held, of $50.00",
        "refunds       this run  $0.00 spent and $8.50 held, of $300.00",
    ]
    nobody = await asyncio.to_thread(latch, "budgets", str(UUID(int=1)))
    assert (nobody.exit_code, nobody.stderr) == (1, f"There is no run {UUID(int=1)}\n")


async def test_a_new_run_keeps_what_its_model_is_told(database: AsyncConnection) -> None:
    run_id = (await asyncio.to_thread(latch, "start", "thrifty", TASK)).output.strip()
    [started] = await history(database, UUID(run_id))

    assert isinstance(started, RunStarted)
    assert started.instructions == "Use as few words as you can."
    [tool] = started.tools
    assert tool.name == "look_up_order"
    assert tool.description == "Say what was ordered, and where it is now."
    assert tool.arguments["required"] == ["order"]


def test_runs_lists_every_run() -> None:
    assert latch("runs").output == "0 of 0 done\n"

    first = latch("start", "support", TASK).output.strip()
    work(10)
    second = latch("start", "support", TASK).output.strip()

    assert latch("runs").output.splitlines() == [
        f"{first}  support       done       at event 11",
        f"{second}  support       ready      at event 1",
        "1 of 2 done",
    ]


async def test_shows_why_a_run_was_stopped(database: AsyncConnection) -> None:
    now = await PostgresClock(database).now()
    run_id = await start(database, RunStarted(agent="support", task=TASK), now)
    stopped = RunStopped(reason="It wasn't finished after 50 steps")
    await append(database, run_id, 0, stopped, "stopped")

    runs = (await asyncio.to_thread(latch, "runs")).output
    assert runs.splitlines() == [f"{run_id}  support       stopped    at event 2", "0 of 1 done"]
    shown = (await asyncio.to_thread(latch, "show", str(run_id))).output
    assert shown.splitlines()[1:] == ["  2  run_stopped     It wasn't finished after 50 steps"]


async def add_run(database: AsyncConnection, *events: Event, agent: str = "support") -> UUID:
    """A run that already has these events. Nobody has it."""
    now = await PostgresClock(database).now()
    run_id = await start(database, RunStarted(agent=agent, task=TASK), now)
    state = fold([RunStarted(agent=agent, task=TASK)])
    for event in events:
        state = apply(state, event)
        await append(database, run_id, 0, event, state.status)
    return run_id


EMAIL: list[Event] = [
    ActionPlanned(action_id="a1", tool="send_email", arguments={"order": 1042}),
    ActionSent(action_id="a1"),
    ActionUnsure(action_id="a1", reason="ReadTimeout('')"),
]
NOBODY_KNOWS = RunWaiting(reason="Nobody knows if send_email happened")
CIRCLES = RunStopped(reason="It wasn't finished after 50 steps")


async def test_waiting_lists_the_runs_that_need_a_person(database: AsyncConnection) -> None:
    assert (await asyncio.to_thread(latch, "waiting")).output == "0 of 0 need a person\n"

    stopped = await add_run(database, CIRCLES, agent="circles")
    await add_run(database, *EMAIL)  # Latch hasn't looked at it yet
    waiting = await add_run(database, *EMAIL, NOBODY_KNOWS, agent="emails")
    await add_run(database, RunFinished(answer="Done"))

    assert (await asyncio.to_thread(latch, "waiting")).output.splitlines() == [
        f"{stopped}  circles       It wasn't finished after 50 steps",
        f"  To try again:   latch continue {stopped}",
        f"{waiting}  emails        Nobody knows if send_email happened",
        "  a1  send_email {'order': 1042}",
        f"  Find out, then: latch answer {waiting} a1 happened",
        f"              or: latch answer {waiting} a1 did-not-happen",
        "2 of 4 need a person",
    ]


def no_money(shared: bool) -> RunWaiting:
    return RunWaiting(reason="No money", empty=EmptyBudget(name="model", shared=shared))


async def test_says_how_to_give_a_run_more_money(database: AsyncConnection) -> None:
    mine = await add_run(database, no_money(shared=False), agent="thrifty")
    everybody = await add_run(database, no_money(shared=True), agent="thrifty")
    assert (await asyncio.to_thread(latch, "waiting")).output.splitlines() == [
        f"{mine}  thrifty       No money",
        f"  For more money: latch continue {mine} --add DOLLARS",
        f"{everybody}  thrifty       No money",
        "  For all runs:   latch budget model DOLLARS",
        f"  To try again:   latch continue {everybody}",
        "2 of 2 need a person",
    ]

    wrong = await asyncio.to_thread(latch, "continue", str(mine), "--add", "lots")
    assert (wrong.exit_code, wrong.stderr) == (1, 'Write dollars like "8.50"\n')
    wrong = await asyncio.to_thread(latch, "continue", str(everybody), "--add", "1")
    problem = "All runs share this money. Use: latch budget model DOLLARS\n"
    assert (wrong.exit_code, wrong.stderr) == (1, problem)
    more = await asyncio.to_thread(latch, "continue", str(mine), "--add", "0.50")
    assert more.output == "  3  person_decided  go_on with $0.50 more for model, by terminal\n"


def test_a_run_that_got_more_money_is_finished(database: AsyncConnection) -> None:
    run_id = latch("start", "thrifty", TASK).output.strip()
    reason = "This run's budget for model has $0.04 left, and this needs $0.05"
    assert reason in work(8)[-1]
    assert reason in latch("waiting").output
    latch("continue", run_id, "--add", "0.01")
    work(3)
    assert latch("runs").output.endswith("1 of 1 done\n")
    assert latch("budgets", run_id).output == (
        "model         this run  $0.04 spent and $0.00 held, of $0.07\n"
    )


@pytest.mark.parametrize(
    ("word", "outcome", "looked"),
    [
        ("happened", "happened", "it happened"),
        ("did-not-happen", "did_not_happen", "it didn't happen"),
    ],
)
async def test_a_person_can_answer(
    database: AsyncConnection, word: str, outcome: str, looked: str
) -> None:
    run_id = str(await add_run(database, *EMAIL, NOBODY_KNOWS))
    saved = (await asyncio.to_thread(latch, "answer", run_id, "a1", word)).output.splitlines()
    assert saved == [
        f"  6  person_decided  {outcome} a1, by terminal",
        f"  7  action_settled  {outcome}: {f'A person looked, and {looked}'!r}",
    ]
    assert (await asyncio.to_thread(latch, "show", run_id)).output.splitlines()[5:] == saved

    again = await asyncio.to_thread(latch, "answer", run_id, "a1", word)
    assert again.exit_code == 1
    assert again.stderr == "Nobody has to find out anything for this run. It's ready.\n"
    nobody = str(uuid4())
    unknown = await asyncio.to_thread(latch, "answer", nobody, "a1", word)
    assert (unknown.exit_code, unknown.stderr) == (1, f"There is no run {nobody}\n")
    assert (await asyncio.to_thread(latch, "answer", run_id, "a1", "maybe")).exit_code == 2


REFUND = ActionPlanned(action_id="a1", tool="refund", arguments={"amount": "220.00"})
NEEDS_YES = RunWaiting(reason="Above $50.00", approve="9f3a")


async def test_a_person_can_approve_or_refuse(database: AsyncConnection) -> None:
    yes = await add_run(database, REFUND, NEEDS_YES, agent="refunds")
    no = await add_run(database, REFUND, NEEDS_YES, agent="refunds")
    assert (await asyncio.to_thread(latch, "waiting")).output.splitlines() == [
        f"{yes}  refunds       Above $50.00",
        "  a1  refund {'amount': '220.00'}",
        f"  To say yes:     latch approve {yes} a1",
        f"  To say no:      latch refuse {yes} a1",
        f"{no}  refunds       Above $50.00",
        "  a1  refund {'amount': '220.00'}",
        f"  To say yes:     latch approve {no} a1",
        f"  To say no:      latch refuse {no} a1",
        "2 of 2 need a person",
    ]
    for word in ("approve", "refuse"):
        wrong = await asyncio.to_thread(latch, word, str(yes), "a2")
        problem = "This run doesn't wait with a2 any more. Look at it again.\n"
        assert (wrong.exit_code, wrong.stderr) == (1, problem)

    saved = (await asyncio.to_thread(latch, "approve", str(yes), "a1")).output
    assert saved == "  4  person_decided  approved a1, by terminal\n"
    saved = (await asyncio.to_thread(latch, "refuse", str(no), "a1")).output
    assert saved.splitlines() == [
        "  4  person_decided  refused a1, by terminal",
        "  5  action_settled  refused: 'A person looked at it and said no. Nothing was sent.'",
    ]
    for word in ("approve", "refuse"):  # somebody else was faster
        again = await asyncio.to_thread(latch, word, str(yes), "a1")
        problem = "This run doesn't wait for a yes. It's ready.\n"
        assert (again.exit_code, again.stderr) == (1, problem)


async def test_a_person_can_cancel(database: AsyncConnection) -> None:
    waits = str(await add_run(database, REFUND, NEEDS_YES, agent="refunds"))
    saved = (await asyncio.to_thread(latch, "cancel", waits)).output
    assert saved.splitlines() == [
        "  4  person_decided  cancel, by terminal",
        "  5  action_settled  refused: 'The run was cancelled. Nothing was sent.'",
        "  6  run_cancelled",
    ]
    assert (await asyncio.to_thread(latch, "show", waits)).output.endswith(saved)
    again = await asyncio.to_thread(latch, "cancel", waits)
    problem = "It's too late to cancel this run. It's cancelled.\n"
    assert (again.exit_code, again.stderr) == (1, problem)
    assert (await asyncio.to_thread(latch, "runs")).output.splitlines() == [
        f"{waits}  refunds       cancelled  at event 6",
        "0 of 1 done",
    ]

    unsure = str(await add_run(database, *EMAIL))
    assert (await asyncio.to_thread(latch, "cancel", unsure)).output.splitlines() == [
        "  5  person_decided  cancel, by terminal",
        "Something was already sent. The run ends when it's clear if that happened.",
    ]


async def test_says_when_a_run_is_busy(
    database: AsyncConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_id = str(await add_run(database))
    monkeypatch.setattr(runs, "PATIENCE", timedelta(seconds=0.1))
    async with database.transaction():
        await database.execute("SELECT FROM runs FOR UPDATE")  # like a worker with a local tool
        busy = await asyncio.to_thread(latch, "cancel", run_id)
    problem = "A worker is writing something in this run right now. Try again.\n"
    assert (busy.exit_code, busy.stderr) == (1, problem)


async def test_a_person_can_let_a_run_go_on(database: AsyncConnection) -> None:
    run_id = str(await add_run(database, CIRCLES))
    saved = (await asyncio.to_thread(latch, "continue", run_id)).output
    assert saved == "  3  person_decided  go_on, by terminal\n"
    assert (await asyncio.to_thread(latch, "show", run_id)).output.endswith(saved)

    again = await asyncio.to_thread(latch, "continue", run_id)
    problem = "This run doesn't have to be continued. It's ready.\n"
    assert (again.exit_code, again.stderr) == (1, problem)


async def test_shows_why_an_action_is_unsure(database: AsyncConnection) -> None:
    now = await PostgresClock(database).now()
    run_id = await start(database, RunStarted(agent="support", task=TASK), now)
    for event in (
        ActionPlanned(action_id="a1", tool="model", arguments={}),
        ActionSent(action_id="a1"),
        ActionUnsure(action_id="a1", reason="TimeoutError()"),
    ):
        await append(database, run_id, 0, event, "ready")

    shown = (await asyncio.to_thread(latch, "show", str(run_id))).output
    assert shown.splitlines() == [*LINES[:3], "  4  action_unsure   TimeoutError()"]


@pytest.mark.parametrize("command", ["work", "runs"])
def test_says_when_postgres_is_not_there(monkeypatch: pytest.MonkeyPatch, command: str) -> None:
    monkeypatch.setenv("LATCH_DATABASE_URL", "postgresql://127.0.0.1:1/latch")

    result = latch(command)

    assert result.exit_code == 1
    assert result.stderr.startswith("Can't use Postgres. Is it running?\n")
    assert result.stdout == ""


@pytest.mark.parametrize(("setting", "seconds"), [("", 30), ("0.5", 0.5), ("90", 90)])
def test_a_setting_says_how_long_a_lease_is(
    monkeypatch: pytest.MonkeyPatch, setting: str, seconds: float
) -> None:
    told: list[object] = []

    async def pretend_to_work(*everything: object) -> None:
        told.append(everything[2])

    monkeypatch.setenv("LATCH_LEASE", setting)
    monkeypatch.setattr("latch.cli.app.work", pretend_to_work)
    latch("work")

    assert told == [timedelta(seconds=seconds)]


@pytest.mark.parametrize("setting", ["soon", "0", "-5", "inf", "nan"])
def test_says_when_the_lease_makes_no_sense(monkeypatch: pytest.MonkeyPatch, setting: str) -> None:
    monkeypatch.setenv("LATCH_LEASE", setting)

    result = latch("work")

    assert result.exit_code == 1
    assert result.output == (
        f"LATCH_LEASE has to be a number of seconds above 0, not {setting!r}\n"
    )


async def test_carries_on_after_ctrl_c(
    database: AsyncConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = PostgresClock(database)
    run_id = await start(database, RunStarted(agent="support", task=TASK), await clock.now())

    # The example's model needs a second for its answer, so this is in the middle of a step.
    monkeypatch.setenv("LATCH_AGENTS", "examples.support.agent")
    assert work(2) == [f"{str(run_id)[:8]}  {line}" for line in LINES[1:4]]
    assert await overview(database, await clock.now()) == [(run_id, "support", 4, "ready")]

    monkeypatch.setenv("LATCH_AGENTS", "tests.quick")
    assert work(7) == [f"{str(run_id)[:8]}  {line}" for line in LINES[4:]]


async def test_ctrl_c_twice_stops_at_once(
    database: AsyncConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = PostgresClock(database)
    run_id = await start(database, RunStarted(agent="support", task=TASK), await clock.now())

    monkeypatch.setenv("LATCH_AGENTS", "tests.stuck")  # its model never answers
    command = [Path(sys.executable).parent / "latch", "work"]
    with subprocess.Popen(
        command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
    ) as worker:
        assert worker.stdout is not None and worker.stderr is not None
        for _ in range(3):
            worker.stdout.readline()
        try:
            worker.send_signal(signal.SIGINT)
            assert [worker.stderr.readline() for _ in range(2)] == ["\n", FINISHING]
            await asyncio.sleep(0.2)
            assert worker.poll() is None

            worker.send_signal(signal.SIGINT)
            assert worker.wait(5) == 130
        finally:
            worker.kill()  # if it didn't stop, the test shouldn't wait for it forever
        assert worker.stdout.read() == "\nStopped. Type `latch work` to carry on.\n"
        assert worker.stderr.read() == ""
    assert await overview(database, await clock.now()) == [(run_id, "support", 3, "ready")]

    monkeypatch.setenv("LATCH_AGENTS", "tests.quick")
    lines = [
        "  4  action_unsure   It was sent, but no result was saved",
        "  5  action_sent",  # asking the model again does no harm
        *[f"{number:3}{line[3:]}" for number, line in enumerate(LINES[3:], 6)],
    ]
    assert work(10) == [f"{str(run_id)[:8]}  {line}" for line in lines]


def test_stops_when_nobody_reads_what_it_prints() -> None:
    """Like `latch work | head -2`."""
    latch("start", "support", TASK)
    command = [Path(sys.executable).parent / "latch", "work"]
    with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as worker:
        assert worker.stdout is not None and worker.stderr is not None
        for _ in range(2):
            worker.stdout.readline()
        worker.stdout.close()
        try:
            assert worker.wait(10) == 1
            assert worker.stderr.read() == b""
        finally:
            worker.kill()  # if it didn't stop, the test shouldn't wait for it forever


async def test_says_when_there_is_no_such_agent(
    database: AsyncConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    wrong_name = await asyncio.to_thread(latch, "start", "suport", TASK)
    assert wrong_name.exit_code == 1
    assert wrong_name.output == "There is no agent 'suport', only: support, thrifty\n"

    monkeypatch.setenv("LATCH_AGENTS", "no.such.module")
    for command in (["start", "support", TASK], ["work"]):
        wrong_module = await asyncio.to_thread(latch, *command)
        assert wrong_module.exit_code == 1
        assert "Can't load the agents in no.such.module" in wrong_module.output

    cursor = await database.execute("SELECT id FROM runs")
    assert await cursor.fetchall() == []


async def test_a_worker_only_takes_runs_of_its_own_agents(database: AsyncConnection) -> None:
    clock = PostgresClock(database)
    other = await start(database, RunStarted(agent="helper", task=TASK), await clock.now())
    mine = await start(database, RunStarted(agent="support", task=TASK), await clock.now())

    assert work(10) == [f"{str(mine)[:8]}  {line}" for line in LINES[1:]]
    assert sorted(await overview(database, await clock.now())) == sorted(
        [(other, "helper", 1, "ready"), (mine, "support", 11, "done")]
    )


@pytest.mark.parametrize("name", ["kitchen", ""])
async def test_a_worker_can_have_a_name(
    database: AsyncConnection, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    now = await PostgresClock(database).now()
    await start(database, RunStarted(agent="support", task=TASK), now)
    monkeypatch.setenv("LATCH_WORKER", name)

    work(10)

    cursor = await database.execute("SELECT DISTINCT worker FROM events WHERE seq > 1")
    [(saved,)] = await cursor.fetchall()
    assert saved == name or (name == "" and saved.isdigit())


@pytest.mark.tables_by_hand
async def test_says_when_a_run_is_too_new(
    database: AsyncConnection, capfd: pytest.CaptureFixture[str]
) -> None:
    clock = PostgresClock(database)
    newer = await start(database, RunStarted(agent="support", task=TASK), await clock.now())
    await database.execute("""UPDATE events SET data = '{"type": "from_the_future"}'""")
    good = await start(database, RunStarted(agent="support", task=TASK), await clock.now())

    assert work(10) == [f"{str(good)[:8]}  {line}" for line in LINES[1:]]

    err = capfd.readouterr().err
    assert err.startswith(f"{str(newer)[:8]}  Looking at it again in a minute. ValidationError: ")
    assert "from_the_future" in err


def test_says_when_there_is_no_such_run() -> None:
    run_id = str(uuid4())

    result = latch("show", run_id)

    assert result.exit_code == 1
    assert result.output == f"There is no run {run_id}\n"


@pytest.mark.tables_by_hand
@pytest.mark.parametrize(
    "old",
    [
        "DROP TABLE holds, budgets, events, actions, runs CASCADE",
        "DROP TABLE migrations",
        "ALTER TABLE runs DROP wake_at",
        "DELETE FROM migrations WHERE name = '005_budgets.sql'",
    ],
    ids=["missing", "never migrated", "too old", "one file is new"],
)
async def test_says_when_the_tables_need_an_update(
    database: AsyncConnection, old: LiteralString
) -> None:
    await database.execute(old)

    result = await asyncio.to_thread(latch, "work")

    assert result.exit_code == 1
    assert result.stderr == ("Latch's tables are missing or too old. Type `latch migrate` first.\n")
