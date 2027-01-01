"""The `latch` command. Every other command gets added to `app`."""

import asyncio
import importlib
import os
import sys
from collections.abc import Coroutine
from importlib import metadata
from typing import Annotated, Any, NoReturn
from uuid import UUID

import typer
from psycopg import OperationalError
from psycopg.errors import UndefinedColumn, UndefinedTable

from latch.core.events import ActionPlanned, ActionSettled, Event, RunFinished, RunStarted
from latch.store.database import connect
from latch.store.migrate import migrate
from latch.store.runs import find_ready, history, start
from latch.worker.loop import Agent, work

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

    async def command() -> None:
        async with await connect() as connection:
            names = await migrate(connection)
        for name in names:
            typer.echo(f"Ran {name}")
        if not names:
            typer.echo("Nothing to do. The tables are up to date.")

    run(command())


@app.command("start")
def start_a_run(agent: str, task: str) -> None:
    """Save a new run and print its id. `latch work` does the work."""

    async def command() -> None:
        find_agent(agent)  # stops here if there's no such agent
        async with await connect() as connection:
            typer.echo(await start(connection, RunStarted(agent=agent, task=task)))

    run(command())


@app.command("work")
def work_on_a_run() -> None:
    """Take the oldest unfinished run and work until it's done."""

    async def command() -> None:
        async with await connect() as connection:
            found = await find_ready(connection)
            if found is None:
                typer.echo("Nothing to do. Every run is done.")
                return
            run_id, agent = found
            typer.echo(f"Run {run_id}")
            await work(connection, find_agent(agent), run_id, print_event)

    try:
        run(command())
    except KeyboardInterrupt:
        typer.echo("\nStopped. Type `latch work` to carry on.")
        raise typer.Exit(130) from None


@app.command("show")
def show_a_run(run_id: UUID) -> None:
    """Print everything that happened in a run."""

    async def command() -> None:
        async with await connect() as connection:
            try:
                events = await history(connection, run_id)
            except LookupError as error:
                fail(str(error))
        for number, event in enumerate(events, 1):
            print_event(number, event)

    run(command())


def run(command: Coroutine[Any, Any, None]) -> None:
    """Runs a command, and explains the problems we expect in a few words."""
    try:
        asyncio.run(command)
    except OperationalError as error:
        fail(f"Can't use Postgres. Is it running?\n{error}")
    except (UndefinedTable, UndefinedColumn):
        fail("Latch's tables are missing or too old. Type `latch migrate` first.")


def fail(message: str) -> NoReturn:
    typer.echo(message, err=True)
    raise typer.Exit(1)


def find_agent(name: str) -> Agent:
    """Looks in the Python module that LATCH_AGENTS names. Without it, that's the example."""
    module = os.environ.get("LATCH_AGENTS") or "examples.support.agent"
    sys.path.insert(0, os.getcwd())  # so that Python also looks in the folder you're in
    try:
        found = vars(importlib.import_module(module)).values()
    except ModuleNotFoundError as error:
        fail(f"Can't load the agents in {module}: {error}. Are you in the right folder?")

    agents = {value.name: value for value in found if isinstance(value, Agent)}
    if name not in agents:
        fail(f"There is no agent {name!r} in {module}, only: {', '.join(agents)}")
    return agents[name]


def print_event(number: int, event: Event) -> None:
    """One line. `!r` keeps it that way, even if a text has more lines in it."""
    match event:
        case RunStarted(task=task):
            text = f"{task!r}"
        case ActionPlanned(tool=tool, arguments=arguments):
            text = f"{tool} {arguments}"
        case ActionSettled(outcome=outcome, result=result):
            text = f"{outcome}: {result!r}"
        case RunFinished(answer=answer):
            text = f"{answer!r}"
    typer.echo(f"{number:3}  {event.type:14}  {text}")
