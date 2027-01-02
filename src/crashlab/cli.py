"""The `latch-lab` command."""

import asyncio
from collections import Counter
from collections.abc import Iterable, Iterator, Sequence
from datetime import date
from importlib import metadata
from typing import Annotated, Literal

import typer

from crashlab.bugs import BUGS
from crashlab.every import LEFT_OUT, Result, calm_cases, judge, play_all, play_one
from crashlab.machine import machine
from crashlab.recipe import KINDS, from_name
from crashlab.speed import in_words, measure
from latch.core.settle import Kind

SHOWN = 10  # failures, if there are many

app = typer.Typer(no_args_is_help=True, add_completion=False)


@app.callback()
def lab() -> None:
    """Crash Latch on purpose, in every small way there is, and see if it keeps its promises."""


@app.command("run")
def run(
    case: Annotated[
        str | None, typer.Option(help="Play only this one, and tell its story step by step.")
    ] = None,
    kind: Annotated[
        list[Kind] | None, typer.Option(help="Only tools of this kind. Can be used twice.")
    ] = None,
    quick: Annotated[
        bool, typer.Option("--quick", help="Leave out the cases with two troubles at once.")
    ] = False,
    bug: Annotated[
        Literal["B1", "B2", "B3", "B4", "B5", "B6", "B7", "B8", "B9", "B10"] | None,
        typer.Option(help="Plant this bug in Latch first. Then promises have to break."),
    ] = None,
) -> None:
    """Play all cases and print one table."""
    if bug is not None:
        typer.echo(f"With {bug}: Latch {BUGS[bug].what}.")
    if case is not None:
        tell(case, bug)
        return
    kinds = kind or KINDS
    with typer.progressbar(length=len(list(calm_cases(kinds))), label="Crashing") as bar:
        results = play_all(kinds, quick, lambda: bar.update(1), [bug])[bug]
    typer.echo("\n".join(table(results, bug)))
    if any(is_wrong(result) for result in results):
        raise typer.Exit(1)


@app.command("bugs")
def try_all_bugs() -> None:
    """Plant each bug, one after the other, and see if the lab notices it."""
    missed: list[str] = []
    with typer.progressbar(length=len(BUGS) * len(list(calm_cases())), label="Crashing") as bar:
        found = play_all(KINDS, True, lambda: bar.update(1), list(BUGS))
    for name, bug in BUGS.items():
        results = found[name]
        wrong = [result for result in results if is_wrong(result)]
        typer.echo(f"{name:3}  {bug.what:38}{len(wrong):>6,} of {len(results):,} cases broken")
        typer.echo("\n".join(counted(wrong)))
        if not any(why.startswith(bug.noticed) for result in wrong for why in result.broken):
            missed.append(name)
    if missed:
        typer.echo(f"\nNot noticed: {', '.join(missed)}")
        raise typer.Exit(1)
    typer.echo(f"\nAll {len(BUGS)} bugs are noticed.")


@app.command("speed")
def speed(
    kills: Annotated[int, typer.Option(help="Workers to kill, ten at a time.")] = 50,
    lease: Annotated[float, typer.Option(help="In seconds. Latch's own is 30.")] = 30,
    workers: Annotated[int, typer.Option(help="How many work together.")] = 8,
    runs: Annotated[int, typer.Option(help="For them, with 21 steps each.")] = 200,
) -> None:
    """Measure how fast Latch is, with real workers. Takes about seven minutes."""
    typer.echo(in_words(asyncio.run(measure(kills, lease, workers, runs))))
    typer.echo(f"\n{date.today()}, latch {metadata.version('latch')}. {machine()}.")


def tell(name: str, bug: str | None) -> None:
    """One story, from beginning to end."""
    try:
        case = from_name(name)
    except ValueError as error:
        typer.echo(str(error), err=True)
        raise typer.Exit(1) from None
    story = asyncio.run(play_one(case, bug))
    typer.echo("\n".join(story.diary))
    result = judge(story)
    for promise, problems in result.broken.items():
        typer.echo(f"\nBroken: {promise}\n" + "\n".join(f"  {problem}" for problem in problems))
    if not result.broken:
        typer.echo("\nAll promises kept.")
    elif not is_wrong(result):
        typer.echo("\nThat's the known gap. Only the service could stop it.")
    if is_wrong(result):
        raise typer.Exit(1)


# What happens in the known gap. Any other promise has to hold there too.
GAP = {"1, no silent repeats", "2, no silent losses", "4, never over budget"}


def is_wrong(result: Result) -> bool:
    return bool(result.broken) and not (result.known_gap and result.broken.keys() <= GAP)


def table(results: Sequence[Result], bug: str | None = None) -> Iterator[str]:
    line = "{:8}{:10}{:>8}{:>8}{:>6}{:>8}{:>14}{:>8}{:>7}"
    yield line.format("", "", "cases", "kept", "gap", "broken", "paid: never", "once", "twice")
    rows: dict[tuple[str, str], list[Result]] = {}
    for result in results:
        rows.setdefault((result.case.kind, result.case.twist), []).append(result)
    for (kind, twist), row in [*rows.items(), (("all", ""), list(results))]:
        wrong = sum(is_wrong(result) for result in row)
        kept = sum(not result.broken for result in row)
        paid = Counter(min(result.paid, 2) for result in row)
        numbers = [len(row), kept, len(row) - kept - wrong, wrong, paid[0], paid[1], paid[2]]
        yield line.format(kind, twist, *(f"{number:,}" for number in numbers))
    yield '\nIn the rows called "twice", the agent wants to pay two times. In others, it\'s wrong.'
    yield from cancelled(results)
    yield "\nLeft out:"
    yield from (f"  {what}" for what in LEFT_OUT)
    wrong = [result for result in results if is_wrong(result)]
    for result in wrong[:SHOWN]:
        yield f"\n{result.case}"
        yield from (f"  {promise}: {why[0]}" for promise, why in result.broken.items())
    if wrong:
        yield f"\n{len(wrong):,} broken:"
        yield from counted(wrong)
        again = f"{wrong[0].case} --bug {bug}" if bug else str(wrong[0].case)
        yield f"\nTo see one: latch-lab run --case {again}"


def cancelled(results: Sequence[Result]) -> Iterator[str]:
    """How the runs ended that somebody has cancelled. All of them would be wrong too."""
    asked = [result for result in results if result.case.cancel is not None]
    ended = [result for result in asked if result.cancelled]
    paid = sum(result.paid > 0 for result in ended)
    if asked:
        yield f"\nIn {len(asked):,} cases, a person cancels. {len(ended):,} of these runs end"
        yield f"as cancelled, and {paid:,} of them had paid already. In the others, it's too late."


def counted(wrong: Iterable[Result]) -> Iterator[str]:
    """How often each promise was broken."""
    for promise, number in sorted(Counter(p for result in wrong for p in result.broken).items()):
        yield f"{number:>10,}  {promise}"
