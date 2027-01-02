"""What people want to see about the runs. Nothing in here changes anything."""

from collections.abc import AsyncGenerator, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime
from typing import Literal, LiteralString
from uuid import UUID

from psycopg import AsyncConnection

from latch.core.events import MODEL, ActionPlanned, SavedEvent, from_json
from latch.core.money import Money
from latch.store.runs import PLACE, Place


@asynccontextmanager
async def one_moment(connection: AsyncConnection) -> AsyncGenerator[None]:
    """Everything that's read in here is as it was at one moment, even if workers go on."""
    async with connection.transaction():
        await connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        yield


@dataclass(frozen=True)
class Whereabouts:
    """Where a run is, and who has it. That isn't in the events, because it changes all the time."""

    place: Place
    worker: str | None  # also if its lease is over and nobody else has taken the run yet
    heard_at: datetime | None  # when this worker last said that it's still there
    lease_ends_at: datetime | None  # after this, another worker can take the run
    wake_at: datetime  # nobody takes the run before this


async def whereabouts(
    connection: AsyncConnection, run_ids: Sequence[UUID], now: datetime
) -> dict[UUID, Whereabouts]:
    cursor = await connection.execute(
        f"SELECT id, {PLACE}, worker, heard_at, lease_ends_at, wake_at"
        " FROM runs WHERE id = ANY(%(ids)s)",
        {"now": now, "ids": run_ids},
    )
    return {run_id: Whereabouts(*rest) for run_id, *rest in await cursor.fetchall()}


async def saved_events(
    connection: AsyncConnection, run_ids: Sequence[UUID], after: int = 0
) -> dict[UUID, list[SavedEvent]]:
    """Everything that happened in each of these runs after this event, in order."""
    cursor = await connection.execute(
        "SELECT run_id, seq, at, worker, ticket, data::text FROM events"
        " WHERE run_id = ANY(%s) AND seq > %s ORDER BY run_id, seq",
        [run_ids, after],
    )
    events: dict[UUID, list[SavedEvent]] = {run_id: [] for run_id in run_ids}
    for run_id, seq, at, worker, ticket, data in await cursor.fetchall():
        events[run_id].append(SavedEvent(seq, at, worker, ticket, from_json(data)))
    return events


@dataclass(frozen=True)
class Spent:
    """What one run did with one kind of money."""

    budget: str
    spent: Money
    held: Money


async def spending(connection: AsyncConnection, run_ids: Sequence[UUID]) -> dict[UUID, list[Spent]]:
    """Also if the run has no limit of its own."""
    cursor = await connection.execute(
        "SELECT run_id, budget, coalesce(sum(cost), 0)::bigint,"
        " coalesce(sum(amount) FILTER (WHERE cost IS NULL), 0)::bigint"
        " FROM spending WHERE run_id = ANY(%s) GROUP BY run_id, budget ORDER BY budget",
        [run_ids],
    )
    found: dict[UUID, list[Spent]] = {run_id: [] for run_id in run_ids}
    for run_id, budget, spent, held in await cursor.fetchall():
        found[run_id].append(Spent(budget, spent, held))
    return found


@dataclass(frozen=True)
class Search:
    """Which runs somebody wants to see. Without anything, that's all of them."""

    words: Sequence[str] = ()  # small letters, and each one is in something that happened
    agent: str | None = None
    since: datetime | None = None  # when the run started
    until: datetime | None = None
    sort: Literal["started", "took", "cost"] = "started"
    budget: str = MODEL  # which money, if it's sorted by cost
    down: bool = True  # the newest, the longest or the most expensive first


@dataclass(frozen=True)
class Found:
    """One run that fits."""

    id: UUID
    agent: str
    task: str
    place: Place
    started_at: datetime
    ended_at: datetime | None  # None as long as it isn't over


ORDER: dict[str, LiteralString] = {
    "started": "started_at",
    "took": "coalesce(ended_at, %(now)s) - started_at",
    "cost": "(SELECT coalesce(sum(cost), 0) FROM spending"
    " WHERE run_id = id AND budget = %(budget)s)",
}


async def search(
    connection: AsyncConnection, now: datetime, what: Search
) -> tuple[list[Found], bool]:
    """All runs that fit, and True if they have all the words.

    People don't remember the exact words. So if no run has all of them, these are the ones that
    come closest. "1045" says more than "mug", so a word with a number in it counts five times.
    """
    points = {word: 5 if any(each.isdigit() for each in word) else 1 for word in what.words}
    cursor = await connection.execute(
        f"""
        WITH fits AS (
            SELECT id, agent, first.data ->> 'task' AS task, {PLACE} AS place,
                   first.at AS started_at,
                   CASE WHEN status IN ('done', 'cancelled') THEN last.at END AS ended_at,
                   points
            FROM runs
            JOIN events AS first ON first.run_id = id AND first.seq = 1
            JOIN events AS last ON last.run_id = id AND last.seq = next_seq - 1
            CROSS JOIN LATERAL (
                SELECT coalesce(sum(worth), 0) AS points
                FROM unnest(%(words)s::text[], %(worth)s::int[]) AS each (word, worth)
                WHERE position(word IN lower(agent) || ' ' || id) > 0 OR EXISTS (
                    SELECT FROM events
                    WHERE run_id = id AND position(word IN lower(concat_ws(
                        ' ', data ->> 'task', data ->> 'arguments', data ->> 'result',
                        data ->> 'reason', data ->> 'answer'
                    ))) > 0
                )
            ) AS counted
            WHERE (%(agent)s::text IS NULL OR agent = %(agent)s)
              AND (%(since)s::timestamptz IS NULL OR first.at >= %(since)s)
              AND (%(until)s::timestamptz IS NULL OR first.at < %(until)s)
        )
        SELECT id, agent, task, place, started_at, ended_at, points FROM fits
        WHERE points = (SELECT max(points) FROM fits) AND points * 2 >= %(all)s
        ORDER BY {ORDER[what.sort]} {"DESC" if what.down else "ASC"}, started_at DESC, id
        """,
        {
            "now": now,
            "words": list(points),
            "worth": list(points.values()),
            "all": sum(points.values()),
            "agent": what.agent,
            "since": what.since,
            "until": what.until,
            "budget": what.budget,
        },
    )
    rows = await cursor.fetchall()
    exact = all(reached == sum(points.values()) for *_, reached in rows)
    return [Found(*row[:-1]) for row in rows], exact


@dataclass(frozen=True)
class Answered:
    """What a person has said to a run that was waiting."""

    run_id: UUID
    agent: str
    task: str
    asked_at: datetime
    answered_at: datetime
    decision: str
    by: str | None
    action: ActionPlanned | None  # that it was about, if it was about one


async def last_answers(connection: AsyncConnection, most: int) -> list[Answered]:
    """The newest ones first. A cancel is only an answer if the run was waiting."""
    cursor = await connection.execute(
        "SELECT said.run_id, first.data ->> 'agent', first.data ->> 'task', asked.at, said.at,"
        " said.data ->> 'decision', said.data ->> 'by', planned.data::text"
        " FROM events AS said"
        " JOIN events AS asked ON asked.run_id = said.run_id AND asked.seq = said.seq - 1"
        " JOIN events AS first ON first.run_id = said.run_id AND first.seq = 1"
        " LEFT JOIN events AS planned ON planned.run_id = said.run_id"
        " AND planned.type = 'action_planned'"
        " AND planned.data ->> 'action_id' = said.data ->> 'action_id'"
        " WHERE said.type = 'person_decided' AND asked.type IN ('run_waiting', 'run_stopped')"
        " ORDER BY said.at DESC LIMIT %s",
        [most],
    )
    answers: list[Answered] = []
    for *rest, planned in await cursor.fetchall():
        action = None if planned is None else from_json(planned)
        assert action is None or isinstance(action, ActionPlanned)
        answers.append(Answered(*rest, action=action))
    return answers


async def agent_names(connection: AsyncConnection) -> list[str]:
    """Of all runs that there are, for a menu."""
    cursor = await connection.execute("SELECT DISTINCT agent FROM runs ORDER BY agent")
    return [name for (name,) in await cursor.fetchall()]
