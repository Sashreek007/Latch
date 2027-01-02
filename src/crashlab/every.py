"""Every small case there is, and what came out of each."""

import asyncio
import os
from collections.abc import AsyncGenerator, Callable, Iterator, Sequence
from concurrent.futures import ProcessPoolExecutor, as_completed
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from itertools import product
from uuid import uuid4

from psycopg import AsyncConnection
from psycopg.conninfo import make_conninfo
from psycopg.sql import SQL, Identifier

from crashlab.case import Play, Story, prepare
from crashlab.promises import broken
from crashlab.recipe import FATES, KINDS, TWISTS, Case
from latch.core.settle import Kind
from latch.store.database import LOCAL
from latch.store.migrate import migrate

LEFT_OUT = [
    "local, if a request gets lost or comes late: it doesn't send any",
    "read, asks and changed: it changes nothing, so nobody has to say yes",
    "two crashes, if the case isn't plain: possible, but it would take very long",
]


@dataclass(frozen=True)
class Result:
    """What the lab remembers about a case."""

    case: Case
    paid: int  # how often
    broken: dict[str, list[str]]  # the promises that didn't hold, and why
    known_gap: bool


def calm_cases(kinds: Sequence[Kind] = KINDS) -> Iterator[Case]:
    """Every combination that's possible, without a crash."""
    for kind, fate, twist in product(kinds, FATES, TWISTS):
        if kind == "local" and fate != "ok":
            continue
        if kind == "read" and twist in ("asks", "changed"):
            continue
        yield Case(kind, fate, twist)


async def with_trouble(
    calm: Case,
    connections: tuple[AsyncConnection, AsyncConnection],
    quick: bool,
    bug: str | None,
) -> AsyncGenerator[Story]:
    """The same case again and again: a crash at each place, a freeze at each place, two crashes.

    How many places there are only shows when the case is played.
    """

    async def play(case: Case) -> Story:
        return await Play(case, *connections, bug=bug).play()

    story = await play(calm)
    yield story
    places = range(1, len(story.places) + 1)
    for place in places:
        yield await play(replace(calm, freeze=place))
    for place in places:
        story = await play(replace(calm, crashes=(place,)))
        yield story
        if quick or calm.twist != "plain":
            continue
        for second in range(place + 1, len(story.places) + 1):
            yield await play(replace(calm, crashes=(place, second)))


def is_known_gap(story: Story) -> bool:
    """A worker froze in the last instant before it sent something.

    Another one goes on, and then the first one wakes up and sends it after all. Latch can't stop
    that. Only the service could, if it knows keys.
    """
    case = story.case
    return (
        case.kind in ("lookup", "blind")
        and case.freeze is not None
        and story.places[case.freeze - 1] == "before sending"
    )


def judge(story: Story) -> Result:
    return Result(story.case, len(story.record), broken(story), is_known_gap(story))


@asynccontextmanager
async def own_database() -> AsyncGenerator[tuple[AsyncConnection, AsyncConnection]]:
    """A database that nobody else uses, for two workers. It's gone afterwards."""
    server = os.environ.get("LATCH_DATABASE_URL") or LOCAL
    name = f"latch_lab_{uuid4().hex}"
    address = make_conninfo(server, dbname=name)
    # Postgres itself never dies in the lab. So it doesn't have to wait for the disk.
    options = "-c synchronous_commit=off"
    async with await AsyncConnection.connect(server, autocommit=True) as outside:
        await outside.execute(SQL("CREATE DATABASE {}").format(Identifier(name)))
        try:
            async with (
                await AsyncConnection.connect(address, autocommit=True, options=options) as first,
                await AsyncConnection.connect(address, autocommit=True, options=options) as second,
            ):
                await migrate(first)
                await prepare(first)
                yield first, second
        finally:
            await outside.execute(SQL("DROP DATABASE {} WITH (FORCE)").format(Identifier(name)))


async def play_one(case: Case, bug: str | None) -> Story:
    async with own_database() as connections:
        return await Play(case, *connections, bug=bug).play()


def play_group(calm: Case, quick: bool, bug: str | None) -> list[Result]:
    """Everything that can go wrong in one combination. It runs in a process of its own."""

    async def group() -> list[Result]:
        async with own_database() as connections:
            return [judge(story) async for story in with_trouble(calm, connections, quick, bug)]

    return asyncio.run(group())


def play_all(
    kinds: Sequence[Kind],
    quick: bool,
    one_more: Callable[[], None],
    bugs: Sequence[str | None] = (None,),
) -> dict[str | None, list[Result]]:
    """All combinations with each of these bugs, in one queue.

    As many run at the same time as this computer has processors. On a Mac that's too many, because
    everything goes through Docker's network, and that one is slow.
    """
    found: dict[str | None, list[Result]] = {bug: [] for bug in bugs}
    with ProcessPoolExecutor() as pool:
        groups = {
            pool.submit(play_group, calm, quick, bug): bug
            for bug in bugs
            for calm in calm_cases(kinds)
        }
        for _ in as_completed(groups):
            one_more()
        for group, bug in groups.items():  # in the order of the cases, not in which they ended
            found[bug] += group.result()
    return found
