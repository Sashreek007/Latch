"""The `latch-lab` command."""

import asyncio
from collections import Counter
from collections.abc import Iterable, Sequence
from typing import Annotated

import typer

from crashlab.every import LEFT_OUT, Result, calm_cases, judge, play_all, play_one
from crashlab.recipe import KINDS, from_name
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
        bool, typer.Option("--quick", help="Leave out the cases with two crashes.")
    ] = False,
) -> None:
    """Play all cases and print one table."""
    if case is not None:
        tell(case)
        return
    kinds = kind or KINDS
    with typer.progressbar(length=len(list(calm_cases(kinds))), label="Crashing") as bar:
        groups = play_all(kinds, quick, lambda: bar.update(1))
    results = [result for group in groups.values() for result in group]
    typer.echo("\n".join(table(results)))
    if any(is_wrong(result) for result in results):
        raise typer.Exit(1)


def tell(name: str) -> None:
    """One story, from beginning to end."""
    try:
        case = from_name(name)
    except ValueError as error:
        typer.echo(str(error), err=True)
        raise typer.Exit(1) from None
    story = asyncio.run(play_one(case))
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


def table(results: Sequence[Result]) -> Iterable[str]:
    line = "{:8}{:10}{:>8}{:>8}{:>6}{:>8}{:>14}{:>8}{:>6}"
    yield line.format("", "", "cases", "kept", "gap", "broken", "paid: never", "once", "more")
    rows: dict[tuple[str, str], list[Result]] = {}
    for result in results:
        rows.setdefault((result.case.kind, result.case.twist), []).append(result)
    for (kind, twist), row in [*rows.items(), (("all", ""), list(results))]:
        wrong = sum(is_wrong(result) for result in row)
        kept = sum(not result.broken for result in row)
        paid = Counter(min(result.paid, 2) for result in row)
        numbers = [len(row), kept, len(row) - kept - wrong, wrong, paid[0], paid[1], paid[2]]
        yield line.format(kind, twist, *(f"{number:,}" for number in numbers))
    yield "\nLeft out:"
    yield from (f"  {what}" for what in LEFT_OUT)
    wrong = [result for result in results if is_wrong(result)]
    for result in wrong[:SHOWN]:
        yield f"\n{result.case}"
        yield from (f"  {promise}: {why[0]}" for promise, why in result.broken.items())
    if wrong:
        yield f"\n{len(wrong):,} broken. To see one: latch-lab run --case {wrong[0].case}"
