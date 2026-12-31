"""The `latch` command. Every other command gets added to `app`."""

import asyncio
from importlib import metadata
from typing import Annotated

import typer
from psycopg import OperationalError

from latch.store.database import connect
from latch.store.migrate import migrate

app = typer.Typer(no_args_is_help=True, add_completion=False)


def show_version(asked: bool) -> None:
    if asked:
        typer.echo(f"latch {metadata.version('latch')}")
        raise typer.Exit


@app.callback()
def latch(
    version: Annotated[
        bool,
        typer.Option("--version", callback=show_version, help="Print the version and stop."),
    ] = False,
) -> None:
    """Run AI agents that survive crashes without doing the same thing twice."""


@app.command("migrate")
def update_tables() -> None:
    """Create Latch's tables in Postgres, or update them."""

    async def run() -> list[str]:
        async with await connect() as connection:
            return await migrate(connection)

    try:
        names = asyncio.run(run())
    except OperationalError as error:
        typer.echo(f"Can't use Postgres. Is it running?\n{error}", err=True)
        raise typer.Exit(1) from None

    for name in names:
        typer.echo(f"Ran {name}")
    if not names:
        typer.echo("Nothing to do. The tables are up to date.")
