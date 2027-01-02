"""The `latch` command. Every other command gets added to `app`."""

import asyncio
import importlib
import os
import socket
import sys
from collections.abc import Callable, Coroutine, Sequence
from contextlib import suppress
from datetime import timedelta
from enum import StrEnum
from importlib import metadata
from typing import TYPE_CHECKING, Annotated, Any, NoReturn
from uuid import UUID

import typer
from psycopg import OperationalError
from psycopg.errors import UndefinedColumn, UndefinedTable

from latch.core.cancel import cancel
from latch.core.events import (
    ActionPlanned,
    ActionSent,
    ActionSettled,
    ActionUnsure,
    Event,
    Hold,
    PersonDecided,
    RunCancelled,
    RunFinished,
    RunStarted,
    RunStopped,
    RunWaiting,
    TryFailed,
)
from latch.core.money import Money, in_dollars, usd
from latch.core.person import (
    NoQuestion,
    answer,
    approve,
    can_answer,
    can_go_on,
    go_on,
    refuse,
)
from latch.core.state import RunState, fold
from latch.store import budgets
from latch.store.check import check
from latch.store.clock import PostgresClock
from latch.store.database import connect, connect_again
from latch.store.migrate import migrate, new_files
from latch.store.runs import LEASE, Busy, decide, history, overview, start
from latch.worker.loop import Agent, work

if TYPE_CHECKING:
    from latch.api.login import Login

STUCK = ("waiting", "stopped")  # these runs need a person
MIGRATE = "Latch's tables are missing or too old. Type `latch migrate` first."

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
        agents = load_agents()
        if agent not in agents:
            fail(f"There is no agent {agent!r}, only: {', '.join(agents)}")
        started = agents[agent].new_run(task)
        async with await connect() as connection:
            now = await PostgresClock(connection).now()
            typer.echo(await start(connection, started, now))

    run(command())


@app.command("work")
def start_a_worker() -> None:
    """Start a worker. It does one step of a run, then one of the next, until Ctrl-C."""

    def saved(run_id: UUID, number: int, event: Event) -> None:
        try:
            typer.echo(f"{str(run_id)[:8]}  {describe(number, event)}")
        except BrokenPipeError:  # nobody reads it any more, for example after `latch work | head`
            os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
            raise SystemExit(1) from None  # it isn't the run's fault, so the worker stops

    def failed(run_id: UUID, error: Exception) -> None:
        problem = f"{type(error).__name__}: {error}"
        typer.echo(f"{str(run_id)[:8]}  Looking at it again in a minute. {problem}", err=True)

    def stopping() -> None:
        typer.echo("\nFinishing this step first. Press Ctrl-C again to stop at once.", err=True)

    lease = read_lease()
    name = os.environ.get("LATCH_WORKER") or str(os.getpid())  # only for people who read the log
    agents = load_agents()  # stops here if they can't be loaded

    async def command() -> None:
        async with await connect(lease) as connection:  # stops here if something is wrong already
            if await new_files(connection):
                fail(MIGRATE)
        connection = await connect(lease)
        known = ", ".join(agents)
        typer.echo(f"Worker {name}. Until Ctrl-C, it works on the runs of: {known}")
        while True:
            try:
                async with connection:
                    clock = PostgresClock(connection)
                    return await work(
                        connection, clock, lease, agents, saved, failed, stopping, name
                    )
            except OperationalError as error:
                reason = str(error).partition("\n")[0]
                typer.echo(f"Lost Postgres, trying again every second. {reason}", err=True)
                connection = await connect_again(lease)
                typer.echo("Connected again.", err=True)

    try:
        run(command())
    except KeyboardInterrupt:
        typer.echo("\nStopped. Type `latch work` to carry on.")
        raise typer.Exit(130) from None


@app.command("web")
def start_the_page(
    port: Annotated[int, typer.Option(help="The number at the end of the address.")] = 8400,
    host: Annotated[
        str, typer.Option(help="Who can reach it. 0.0.0.0 means everybody, and needs GitHub.")
    ] = "127.0.0.1",
) -> None:
    """Show the runs in a browser, until Ctrl-C. It prints a link that signs you in."""
    import uvicorn  # these two are slow to load, and no other command has to wait for them

    from latch.api.app import create_app

    agents = load_agents()
    login = read_login(host, port)

    async def command() -> None:
        async with await connect() as connection:  # stops here if something is wrong already
            if await new_files(connection):
                fail(MIGRATE)

    run(command())
    with socket.socket() as place:
        place.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            place.bind((host, port))
        except OSError as error:
            why = error.strerror or error
            fail(f"Can't use port {port}: {why}. Try another one: latch web --port {port + 1}")
        place.listen()  # from now on, nobody is turned away, only asked to wait
        typer.echo(f"Until Ctrl-C, the page is here: {login.link or login.address}")
        web = create_app(agents, login, is_ending=lambda: server.should_exit)
        server = uvicorn.Server(
            uvicorn.Config(
                web,
                log_level="warning",
                access_log=False,  # or else the secret from the link is written down
                timeout_graceful_shutdown=2,  # seconds, for a browser that doesn't read any more
            )
        )
        with suppress(KeyboardInterrupt):
            server.run([place])


def read_login(host: str, port: int) -> "Login":
    """Who gets in. If others can reach the page, there has to be GitHub, and HTTPS."""
    from latch.api.login import GitHub, Login, is_this_computer

    address = (os.environ.get("LATCH_ADDRESS") or f"http://127.0.0.1:{port}").rstrip("/")
    names = ("LATCH_GITHUB_ID", "LATCH_GITHUB_SECRET", "LATCH_GITHUB_USER")
    app_id, app_secret, user = (os.environ.get(name, "") for name in names)
    github = None
    if app_id or app_secret or user:
        if missing := [name for name in names if not os.environ.get(name)]:
            fail(f"For the sign-in with GitHub, {' and '.join(missing)} is missing")
        if not user.isdecimal():
            fail("LATCH_GITHUB_USER has to be your account's number: gh api user --jq .id")
        github = GitHub(app_id, app_secret, int(user))
    login = Login(address, github)
    if is_this_computer(host) and login.secret:
        return login
    if github is None:
        fail("If others can reach the page, it needs the sign-in with GitHub. See the README.")
    if not login.safe:
        fail("If others can reach the page, set LATCH_ADDRESS to its address with https://")
    return login


@app.command("runs")
def list_runs() -> None:
    """List all runs and where each one is."""

    async def command() -> None:
        async with await connect() as connection:
            runs = await overview(connection, await PostgresClock(connection).now())
        for run_id, agent, events, place in runs:
            typer.echo(f"{run_id}  {agent:12}  {place:9}  at event {events}")
        done = sum(place == "done" for *_, place in runs)
        typer.echo(f"{done} of {len(runs)} done")

    run(command())


@app.command("budget")
def share_a_budget(name: str, dollars: str) -> None:
    """Set a limit for all runs together, for example: latch budget refunds 1000"""
    most = read_dollars(dollars)

    async def command() -> None:
        async with await connect() as connection:
            await budgets.share(connection, name, most)
            shared = await budgets.overview(connection, None)
        print_budgets([budget for budget in shared if budget.name == name])

    run(command())


@app.command("budgets")
def list_budgets(run_id: Annotated[UUID | None, typer.Argument()] = None) -> None:
    """List the budgets that all runs share. With a run's id, also the run's own."""

    async def command() -> None:
        async with await connect() as connection:
            if run_id is not None:
                try:
                    await history(connection, run_id)
                except LookupError as error:  # a wrong id shouldn't look like a run without limits
                    fail(str(error))
            print_budgets(await budgets.overview(connection, run_id))

    run(command())


def print_budgets(found: Sequence[budgets.Budget]) -> None:
    for each in found:
        spent, held, most = (in_dollars(money) for money in (each.spent, each.held, each.most))
        whose = "all runs" if each.shared else "this run"
        typer.echo(f"{each.name:12}  {whose}  ${spent} spent and ${held} held, of ${most}")
    if not found:
        typer.echo("No budgets")


@app.command("waiting")
def list_runs_that_need_a_person() -> None:
    """List the runs that can't go on without a person, and why."""

    async def command() -> None:
        async with await connect() as connection:
            runs = await overview(connection, await PostgresClock(connection).now())
            stuck = [(run_id, agent) for run_id, agent, _, place in runs if place in STUCK]
            for run_id, agent in stuck:
                events = await history(connection, run_id)
                last = events[-1]
                assert isinstance(last, RunWaiting | RunStopped)
                typer.echo(f"{run_id}  {agent:12}  {last.reason}")
                state = fold(events)
                action = state.open_action
                if action is not None:
                    name = action.action_id
                    typer.echo(f"  {name}  {action.tool} {action.arguments}")
                    if state.approve is not None:
                        typer.echo(f"  To say yes:     latch approve {run_id} {name}")
                        typer.echo(f"  To say no:      latch refuse {run_id} {name}")
                    if can_answer(state):
                        typer.echo(f"  Find out, then: latch answer {run_id} {name} happened")
                        typer.echo(f"              or: latch answer {run_id} {name} did-not-happen")
                if state.empty is not None and state.empty.shared:
                    typer.echo(f"  For all runs:   latch budget {state.empty.name} DOLLARS")
                if state.empty is not None and not state.empty.shared:
                    typer.echo(f"  For more money: latch continue {run_id} --add DOLLARS")
                elif can_go_on(state):
                    typer.echo(f"  To try again:   latch continue {run_id}")
        typer.echo(f"{len(stuck)} of {len(runs)} need a person")

    run(command())


class Answer(StrEnum):
    happened = "happened"
    did_not_happen = "did-not-happen"


@app.command("answer")
def answer_a_run(run_id: UUID, action: str, what: Answer) -> None:
    """Say if an action happened, after you've found out. Then the run goes on."""
    help_a_run(run_id, lambda state: answer(state, action, what is Answer.happened))


@app.command("approve")
def approve_an_action(run_id: UUID, action: str) -> None:
    """Say yes to exactly this action. Then it's sent."""
    help_a_run(run_id, lambda state: approve(state, action))


@app.command("refuse")
def refuse_an_action(run_id: UUID, action: str) -> None:
    """Say no to this action. It isn't sent, and the model is told."""
    help_a_run(run_id, lambda state: refuse(state, action))


@app.command("continue")
def continue_a_run(
    run_id: UUID,
    add: Annotated[str | None, typer.Option(help="Dollars, if the run's budget was empty.")] = None,
) -> None:
    """Let a run go on that was stopped, had eight errors in a row, or ran out of money."""
    more = None if add is None else read_dollars(add)
    help_a_run(run_id, lambda state: go_on(state, more))


@app.command("cancel")
def cancel_a_run(run_id: UUID) -> None:
    """End a run that nobody wants any more. What it has already sent can't be taken back."""
    saved = help_a_run(run_id, cancel)
    if not isinstance(saved[-1], RunCancelled):
        typer.echo("Something was already sent. The run ends when it's clear if that happened.")


def help_a_run(run_id: UUID, choose: Callable[[RunState], Sequence[Event]]) -> list[Event]:
    """Saves what a person has decided, and prints it."""
    events: list[Event] = []

    async def command() -> None:
        async with await connect() as connection:
            now = await PostgresClock(connection).now()
            try:
                saved = await decide(connection, run_id, now, choose, by="terminal")
            except (LookupError, NoQuestion, Busy) as error:
                fail(str(error))
        for number, event in saved:
            typer.echo(describe(number, event))
            events.append(event)

    run(command())
    return events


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
            typer.echo(describe(number, event))

    run(command())


@app.command("check")
def check_a_run(run_id: UUID) -> None:
    """Work out from a run's events how its tables have to look, and compare."""

    async def command() -> None:
        async with await connect() as connection:
            try:
                problems = await check(connection, run_id)
            except LookupError as error:
                fail(str(error))
        if problems:
            fail("\n".join(problems))
        typer.echo("The tables fit the events.")

    run(command())


def run(command: Coroutine[Any, Any, None]) -> None:
    """Runs a command, and explains the problems we expect in a few words."""
    try:
        asyncio.run(command)
    except OperationalError as error:
        fail(f"Can't use Postgres. Is it running?\n{error}")
    except (UndefinedTable, UndefinedColumn):
        fail(MIGRATE)


def fail(message: str) -> NoReturn:
    typer.echo(message, err=True)
    raise typer.Exit(1)


def read_dollars(text: str) -> Money:
    try:
        return usd(text)
    except ValueError as error:
        fail(str(error))


def read_lease() -> timedelta:
    """How long a worker borrows a run, in seconds."""
    text = os.environ.get("LATCH_LEASE")
    if not text:
        return LEASE
    try:
        lease = timedelta(seconds=float(text))
    except (ValueError, OverflowError):
        lease = timedelta(0)
    if lease <= timedelta(0):
        fail(f"LATCH_LEASE has to be a number of seconds above 0, not {text!r}")
    return lease


def load_agents() -> dict[str, Agent]:
    """All agents in the Python module that LATCH_AGENTS names. Without it, that's the example."""
    module = os.environ.get("LATCH_AGENTS") or "examples.support.agent"
    if os.getcwd() not in sys.path:  # so that Python also looks in the folder you're in
        sys.path.insert(0, os.getcwd())
    try:
        found = vars(importlib.import_module(module)).values()
    except ModuleNotFoundError as error:
        fail(f"Can't load the agents in {module}: {error}. Are you in the right folder?")
    return {value.name: value for value in found if isinstance(value, Agent)}


def describe(number: int, event: Event) -> str:
    """One line. `!r` keeps it that way, even if a text has more lines in it."""
    match event:
        case RunStarted(task=task):
            text = f"{task!r}"
        case ActionPlanned(tool=tool, arguments=arguments):
            text = f"{tool} {arguments}"
        case ActionSent(hold=Hold(budget=budget, amount=amount)):
            text = f"holds ${in_dollars(amount)} of {budget}"
        case ActionSent():
            text = ""
        case ActionSettled(outcome=outcome, result=result, cost=cost):
            text = f"{outcome}: {result!r}"
            if cost is not None:
                text += f" for ${in_dollars(cost)}"
        case ActionUnsure(reason=reason) | TryFailed(reason=reason):
            text = reason
        case RunWaiting(reason=reason) | RunStopped(reason=reason):
            text = reason
        case PersonDecided(decision=decision, action_id=action_id, added=added, by=by):
            text = f"{decision} {action_id}" if action_id else decision
            if added is not None:
                text += f" with ${in_dollars(added)} more for {event.budget}"
            if by is not None:
                text += f", by {by}"
        case RunFinished(answer=answer):
            text = f"{answer!r}"
        case RunCancelled():
            text = ""
    return f"{number:3}  {event.type:14}  {text}".rstrip()
