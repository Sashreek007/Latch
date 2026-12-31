"""The `latch` command. Every other command gets added to `app`."""

from importlib import metadata
from typing import Annotated

import typer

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
