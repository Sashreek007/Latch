"""Everything that the command line can do with a run, as web addresses.

It calls the same functions as the command line, so there's no second set of rules.
"""

from collections import Counter
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from functools import partial
from itertools import pairwise
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from psycopg import AsyncConnection, OperationalError

from latch.api.shapes import (
    Approve,
    Decision,
    Filter,
    FoundOut,
    GoOn,
    NewRun,
    Problem,
    Question,
    Questions,
    Refuse,
    Row,
    Run,
    Runs,
)
from latch.core.cancel import cancel
from latch.core.events import Event, PersonDecided, RunStarted, RunStopped, RunWaiting, SavedEvent
from latch.core.person import NoQuestion, answer, approve, choices, go_on, refuse
from latch.core.state import RunState, fold
from latch.core.steps import MAX_STEPS
from latch.core.summary import summarize
from latch.store import budgets, reading
from latch.store.clock import PostgresClock
from latch.store.database import connect
from latch.store.runs import Busy, KeyUsed, NoRun, decide, start_once
from latch.store.runs import start as start_run
from latch.worker.loop import Agent

PAGE = 25  # runs on one page
LAST = 50  # answers

api = APIRouter(
    prefix="/api",
    responses={status: {"model": Problem} for status in (404, 409, 422, 503)},
)


def create_app(agents: Mapping[str, Agent]) -> FastAPI:
    """The API. These agents can get new runs."""
    # No page with the documentation. It would load a program from somewhere else, and that could
    # then approve refunds.
    app = FastAPI(title="Latch", openapi_url=None)
    app.state.agents = agents
    app.include_router(api)
    app.add_exception_handler(NoRun, partial(problem, 404))
    for conflict in (NoQuestion, Busy, KeyUsed):
        app.add_exception_handler(conflict, partial(problem, 409))
    app.add_exception_handler(RequestValidationError, wrong_request)
    app.add_exception_handler(OperationalError, no_database)
    return app


async def problem(status: int, request: Request, error: Exception) -> JSONResponse:
    return JSONResponse({"detail": str(error)}, status)


async def wrong_request(request: Request, error: Exception) -> JSONResponse:
    assert isinstance(error, RequestValidationError)
    problems = [f"{each['loc'][-1]}: {each['msg']}" for each in error.errors()]
    return JSONResponse({"detail": "; ".join(problems)}, 422)


async def no_database(request: Request, error: Exception) -> JSONResponse:
    return JSONResponse({"detail": "Can't use Postgres. Is it running?"}, 503)


async def connected() -> AsyncIterator[AsyncConnection]:
    """Each request has its own connection. So if one breaks, it's over with the request."""
    async with await connect() as connection:
        yield connection


def known_agents(request: Request) -> Mapping[str, Agent]:
    return request.app.state.agents


Connection = Annotated[AsyncConnection, Depends(connected)]
Agents = Annotated[Mapping[str, Agent], Depends(known_agents)]


@api.get("/runs")
async def list_runs(connection: Connection, what: Annotated[Filter, Query()]) -> Runs:
    """25 runs, and how many there are in each place."""
    search = reading.Search(
        words=what.text.lower().split(),
        agent=what.agent,
        since=what.since,
        until=what.until,
        sort=what.sort,
        budget=what.budget,
        down=what.down,
    )
    async with reading.one_moment(connection):
        now = await PostgresClock(connection).now()
        found, exact = await reading.search(connection, now, search)
        here = [run for run in found if not what.place or run.place in what.place]
        runs = here[what.page * PAGE : (what.page + 1) * PAGE]
        ids = [run.id for run in runs]
        where = await reading.whereabouts(connection, ids, now)
        events = await reading.saved_events(connection, ids)
        money = await reading.spending(connection, ids)
        agents = await reading.agent_names(connection)
    return Runs(
        now=now,
        places=Counter(run.place for run in found),
        total=len(here),
        exact=exact,
        agents=agents,
        runs=[
            Row(
                id=run.id,
                agent=run.agent,
                task=run.task,
                started_at=run.started_at,
                ended_at=run.ended_at,
                where=where[run.id],
                summary=summarize(events[run.id]),
                money=money[run.id],
            )
            for run in runs
        ],
    )


@api.post("/runs", status_code=201)
async def start(
    connection: Connection,
    agents: Agents,
    new: NewRun,
    idempotency_key: Annotated[str | None, Header()] = None,
) -> Run:
    """A new run. Ask again with the same key if no answer comes, and there's still only one."""
    if new.agent not in agents:
        raise HTTPException(422, f"There is no agent {new.agent!r}, only: {', '.join(agents)}")
    started = agents[new.agent].new_run(new.task)
    now = await PostgresClock(connection).now()
    if idempotency_key is None:
        run_id = await start_run(connection, started, now)
    else:
        run_id = await start_once(connection, started, now, idempotency_key)
    return await look_at(connection, run_id)


@api.get("/runs/{run_id}")
async def show(connection: Connection, run_id: UUID) -> Run:
    """One run: where it is, who has it, its money and everything that happened."""
    return await look_at(connection, run_id)


@api.post("/runs/{run_id}/decision")
async def help_a_run(connection: Connection, run_id: UUID, decision: Decision) -> Run:
    """The answer to what the run is waiting for. Then it goes on."""

    def choose(state: RunState) -> Sequence[Event]:
        match decision:
            case Approve():
                return approve(state, decision.action_id, decision.fingerprint)
            case Refuse():
                return refuse(state, decision.action_id)
            case FoundOut():
                return answer(state, decision.action_id, decision.decision == "happened")
            case GoOn():
                return go_on(state, decision.add)

    try:
        return await save(connection, run_id, choose)
    except NoQuestion as error:
        events = (await reading.saved_events(connection, [run_id]))[run_id]
        raise NoQuestion(f"{who_was_faster(events)}{error}") from None


@api.post("/runs/{run_id}/cancel")
async def cancel_a_run(connection: Connection, run_id: UUID) -> Run:
    """Ends the run. If something was sent, only as soon as it's clear how that ended."""
    return await save(connection, run_id, cancel)


@api.get("/questions")
async def list_questions(connection: Connection) -> Questions:
    async with reading.one_moment(connection):
        now = await PostgresClock(connection).now()
        found, _ = await reading.search(connection, now, reading.Search())
        ids = [run.id for run in found if run.place in ("waiting", "stopped")]
        waiting: list[Question] = []
        for run_id, events in (await reading.saved_events(connection, ids)).items():
            question = asks(run_id, events, await budgets.overview(connection, run_id))
            assert question is not None
            waiting.append(question)
        answered = await reading.last_answers(connection, LAST)
    waiting.sort(key=lambda question: question.since, reverse=True)
    return Questions(now=now, waiting=waiting, answered=answered)


@api.get("/budgets")
async def list_budgets(connection: Connection) -> list[budgets.Budget]:
    """The limits that all runs share."""
    return await budgets.overview(connection, None)


async def look_at(connection: AsyncConnection, run_id: UUID) -> Run:
    async with reading.one_moment(connection):
        now = await PostgresClock(connection).now()
        where = await reading.whereabouts(connection, [run_id], now)
        if run_id not in where:
            raise NoRun(f"There is no run {run_id}")
        events = (await reading.saved_events(connection, [run_id]))[run_id]
        money = await budgets.overview(connection, run_id)
    started = events[0].event
    assert isinstance(started, RunStarted)
    state = fold(each.event for each in events)
    return Run(
        id=run_id,
        agent=started.agent,
        task=started.task,
        now=now,
        where=where[run_id],
        steps=state.steps,
        most_steps=state.steps_before + MAX_STEPS,
        budgets=money,
        question=asks(run_id, events, money),
        events=events,
    )


def asks(
    run_id: UUID, events: Sequence[SavedEvent], money: list[budgets.Budget]
) -> Question | None:
    """What the run needs a person for, or None if it doesn't need one."""
    started, last = events[0].event, events[-1]
    assert isinstance(started, RunStarted)
    if not isinstance(last.event, RunWaiting | RunStopped):
        return None
    state = fold(each.event for each in events)
    return Question(
        run_id=run_id,
        agent=started.agent,
        task=started.task,
        since=last.at,
        reason=last.event.reason,
        choices=choices(state),
        action=state.open_action,
        fingerprint=state.approve,
        spends=last.event.spends if isinstance(last.event, RunWaiting) else None,
        empty=state.empty,
        budgets=money,
    )


async def save(
    connection: AsyncConnection, run_id: UUID, choose: Callable[[RunState], Sequence[Event]]
) -> Run:
    """Saves what a person has decided, and sends back how the run looks now."""
    now = await PostgresClock(connection).now()
    await decide(connection, run_id, now, choose, by="this computer")
    return await look_at(connection, run_id)


def who_was_faster(events: Sequence[SavedEvent]) -> str:
    """Who has answered the run's last question, as a sentence. Empty if nobody has."""
    for asked, said in reversed(list(pairwise(events))):
        if isinstance(asked.event, RunWaiting | RunStopped):
            if isinstance(said.event, PersonDecided):
                return f"{said.event.by or 'Somebody'} was faster: {said.event.decision}. "
            break
    return ""
