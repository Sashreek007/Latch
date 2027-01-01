from pathlib import Path

import pytest
from psycopg import AsyncConnection
from psycopg.conninfo import make_conninfo
from psycopg.errors import SyntaxError, UndefinedTable
from typer.testing import CliRunner

from latch.cli.app import app
from latch.store.database import LOCAL
from latch.store.migrate import migrate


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


def test_the_command(connection: AsyncConnection, monkeypatch: pytest.MonkeyPatch) -> None:
    address = make_conninfo(LOCAL, dbname=connection.info.dbname)
    monkeypatch.setenv("LATCH_DATABASE_URL", address)

    first = CliRunner().invoke(app, ["migrate"])
    second = CliRunner().invoke(app, ["migrate"])

    assert first.output == "Ran 001_runs_and_events.sql\nRan 002_leases.sql\nRan 003_tickets.sql\n"
    assert second.output == "Nothing to do. The tables are up to date.\n"


def test_the_command_says_when_postgres_is_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LATCH_DATABASE_URL", "postgresql://latch:secret@127.0.0.1:1/latch")

    result = CliRunner().invoke(app, ["migrate"])

    assert result.exit_code == 1
    assert "Is it running?" in result.output
    assert "secret" not in result.output
