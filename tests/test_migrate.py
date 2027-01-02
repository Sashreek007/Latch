import shutil
from pathlib import Path
from uuid import uuid4

import pytest
from psycopg import AsyncConnection
from psycopg.conninfo import make_conninfo
from psycopg.errors import SyntaxError, UndefinedTable
from typer.testing import CliRunner

from latch.cli.app import app
from latch.core.events import ActionPlanned, ActionSettled, Event, to_json
from latch.store.database import LOCAL
from latch.store.migrate import FILES, migrate
from latch.store.runs import append


@pytest.fixture
def files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """An empty folder that migrate uses, in place of the real one."""
    monkeypatch.setattr("latch.store.migrate.FILES", tmp_path)
    return tmp_path


async def test_runs_only_the_new_files_in_order(connection: AsyncConnection, files: Path) -> None:
    (files / "002_color.sql").write_text("ALTER TABLE cups ADD COLUMN color text")
    (files / "001_cups.sql").write_text("CREATE TABLE cups (name text)")
    assert await migrate(connection) == ["001_cups.sql", "002_color.sql"]
    assert await migrate(connection) == []

    (files / "003_size.sql").write_text("ALTER TABLE cups ADD COLUMN size text")
    assert await migrate(connection) == ["003_size.sql"]


async def test_a_mistake_leaves_nothing_behind(connection: AsyncConnection, files: Path) -> None:
    (files / "001_cups.sql").write_text("CREATE TABLE cups (name text)")
    (files / "002_mistake.sql").write_text("CREATE TABEL plates (name text)")

    with pytest.raises(SyntaxError):
        await migrate(connection)

    with pytest.raises(UndefinedTable):
        await connection.execute("SELECT * FROM cups")


async def test_runs_from_before_get_their_actions_too(
    connection: AsyncConnection, files: Path
) -> None:
    for name in ("001_runs_and_events.sql", "002_leases.sql", "003_tickets.sql"):
        shutil.copy(FILES / name, files)
    await migrate(connection)

    ask = ActionPlanned(action_id="a1", tool="model", arguments={})
    asked = ActionSettled(action_id="a1", outcome="happened", result="Look it up")
    look_up = ActionPlanned(action_id="a2", tool="look_up_order", arguments={"order": 1042})
    found = ActionSettled(action_id="a2", outcome="happened", result="One blue mug")
    old: dict[str, list[Event]] = {
        "done": [ask, asked, look_up, found],
        "halfway": [ask, asked, look_up],
        "new": [],
    }
    ids = {agent: uuid4() for agent in old}
    for agent, events in old.items():
        await connection.execute(
            "INSERT INTO runs (id, agent, status, next_seq) VALUES (%s, %s, 'ready', %s)",
            [ids[agent], agent, len(events) + 1],
        )
        for seq, event in enumerate(events, 1):
            await connection.execute(
                "INSERT INTO events (run_id, seq, data) VALUES (%s, %s, %s)",
                [ids[agent], seq, to_json(event)],
            )

    shutil.copy(FILES / "004_actions.sql", files)
    assert await migrate(connection) == ["004_actions.sql"]

    async def actions() -> list[tuple[str, str, str, str]]:
        cursor = await connection.execute(
            "SELECT agent, action_id, tool, actions.status FROM actions JOIN runs ON run_id = id"
            " ORDER BY agent, action_id"
        )
        return await cursor.fetchall()

    asks = [(agent, "a1", "model", "settled") for agent in ("done", "halfway")]
    assert await actions() == [
        asks[0],
        ("done", "a2", "look_up_order", "settled"),
        asks[1],
        ("halfway", "a2", "look_up_order", "planned"),
    ]

    for file in FILES.glob("*.sql"):  # today's code needs the newer tables too
        shutil.copy(file, files)
    await migrate(connection)
    await append(connection, ids["halfway"], 0, found, "ready")  # and it can be finished
    assert (await actions())[3] == ("halfway", "a2", "look_up_order", "settled")


def test_the_command(connection: AsyncConnection, monkeypatch: pytest.MonkeyPatch) -> None:
    address = make_conninfo(LOCAL, dbname=connection.info.dbname)
    monkeypatch.setenv("LATCH_DATABASE_URL", address)

    first = CliRunner().invoke(app, ["migrate"])
    second = CliRunner().invoke(app, ["migrate"])

    names = sorted(file.name for file in FILES.glob("*.sql"))
    assert names[0] == "001_runs_and_events.sql"
    assert first.output.splitlines() == [f"Ran {name}" for name in names]
    assert second.output == "Nothing to do. The tables are up to date.\n"


def test_the_command_says_when_postgres_is_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LATCH_DATABASE_URL", "postgresql://latch:secret@127.0.0.1:1/latch")

    result = CliRunner().invoke(app, ["migrate"])

    assert result.exit_code == 1
    assert "Is it running?" in result.output
    assert "secret" not in result.output
