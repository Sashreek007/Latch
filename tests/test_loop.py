import asyncio
import re
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import replace
from datetime import date, datetime, timedelta
from itertools import pairwise
from uuid import UUID

import pytest
from psycopg import AsyncConnection, OperationalError
from psycopg.errors import DivisionByZero
from psycopg.pq import TransactionStatus

from examples.support.tools import look_up_order
from latch.core.actions import DidNotHappen, Refused
from latch.core.events import (
    MODEL,
    ActionPlanned,
    ActionSent,
    ActionSettled,
    ActionUnsure,
    Event,
    Outcome,
    RunFinished,
    RunStarted,
    RunStopped,
    RunWaiting,
    TryFailed,
)
from latch.core.money import Money
from latch.core.person import go_on
from latch.core.settle import Kind
from latch.core.state import Status
from latch.core.steps import Answer, UseTool
from latch.models.model import NoAnswer, Reply
from latch.models.scripted import ScriptedModel
from latch.store import runs
from latch.store.runs import LEASE, claim, history, overview, start
from latch.tools.tool import WrongRequest, tool
from latch.worker.loop import Agent, take_a_turn, work
from tests.helpers import (
    NOON,
    Finds,
    PretendClock,
    after,
    another,
    broken,
    finish,
    ignore,
    stop,
    work_for,
)

LOOK_UP = UseTool(tool="look_up_order", arguments={"order": 1042})
ANSWER = Answer(text="It was delivered.")

STARTED = RunStarted(agent="support", task="Where is order 1042?")
WHOLE_RUN: list[Event] = [
    STARTED,
    ActionPlanned(action_id="a1", tool=MODEL, arguments={}),
    ActionSent(action_id="a1"),
    ActionSettled(action_id="a1", outcome="happened", result=LOOK_UP.model_dump_json()),
    ActionPlanned(action_id="a2", tool="look_up_order", arguments={"order": 1042}),
    ActionSent(action_id="a2"),
    ActionSettled(action_id="a2", outcome="happened", result="One blue mug for $8.00, delivered"),
    ActionPlanned(action_id="a3", tool=MODEL, arguments={}),
    ActionSent(action_id="a3"),
    ActionSettled(action_id="a3", outcome="happened", result=ANSWER.model_dump_json()),
    RunFinished(answer="It was delivered."),
]


def new_agent(name: str = "support") -> Agent:
    """After a crash everything is new, so the tests never use an agent twice."""
    model = ScriptedModel([LOOK_UP, ANSWER])
    return Agent(name=name, model=model, tools=[look_up_order])


def agent_with(function: Callable[..., Awaitable[str]]) -> Agent:
    """An agent whose `look_up_order` does something else."""
    return replace(new_agent(), tools=[replace(look_up_order, function=function)])


async def start_at(database: AsyncConnection, events: int) -> UUID:
    """A run that already has its first events. Nobody has it."""
    run_id = await start(database, STARTED, NOON)
    for event in WHOLE_RUN[1:events]:
        status = "done" if isinstance(event, RunFinished) else "ready"
        await runs.append(database, run_id, 0, event, status)
    return run_id


def crashed_after(events: int) -> list[Event]:
    """The whole run, if its worker died when it had this many events."""
    last = WHOLE_RUN[events - 1]
    if not isinstance(last, ActionSent):
        return WHOLE_RUN
    lost = ActionUnsure(action_id=last.action_id, reason="It was sent, but no result was saved")
    return [*WHOLE_RUN[:events], lost, *WHOLE_RUN[events - 1 :]]  # so it's sent a second time


def one_turn(events: int) -> int:
    """How many events a worker saves in its turn, if the run has this many before."""
    todo = WHOLE_RUN[events]
    # The plan, "sent" and the result belong together. After "sent", it only says that it's unsure.
    return 3 if isinstance(todo, ActionPlanned) else 2 if isinstance(todo, ActionSent) else 1


async def lease_ends_at(database: AsyncConnection) -> datetime | None:
    """For a test with only one run."""
    cursor = await database.execute("SELECT lease_ends_at FROM runs")
    [(ends,)] = await cursor.fetchall()
    return ends


async def test_two_runs_take_turns_until_both_are_done(database: AsyncConnection) -> None:
    first = await start(database, STARTED, after(0))
    second = await start(database, STARTED, after(1))
    clock = PretendClock(after(2))
    told: list[tuple[UUID, int, Event]] = []

    def saved(run_id: UUID, number: int, event: Event) -> None:
        told.append((run_id, number, event))

    while await take_a_turn(database, clock, LEASE, {"support": new_agent()}, saved, stop):
        clock.advance(1)

    everything = list(enumerate(WHOLE_RUN, 1))
    turns = [[2, 3, 4], [5, 6, 7], [8, 9, 10], [11]]  # each action, and the end
    assert told == [
        (run_id, *everything[number - 1])
        for numbers in turns
        for run_id in (first, second)
        for number in numbers
    ]
    assert await history(database, first) == await history(database, second) == WHOLE_RUN
    cursor = await database.execute("SELECT status FROM runs")
    assert await cursor.fetchall() == [("done",), ("done",)]


async def test_each_tool_is_found_by_its_name(database: AsyncConnection) -> None:
    @tool(kind="read")
    async def count_mugs(day: date) -> str:
        return f"12 mugs in {day.year}"  # it gets a real date, not only text

    count = UseTool(tool="count_mugs", arguments={"day": "2027-01-01"})
    model = ScriptedModel([LOOK_UP, count, LOOK_UP, ANSWER])
    run_id = await start(database, STARTED, NOON)
    await finish(database, PretendClock(), Agent("support", model, [count_mugs, look_up_order]))

    events = await history(database, run_id)
    results = [event.result for event in events if isinstance(event, ActionSettled)]
    assert results[1::2] == [  # every second one is from a tool, the others are from the model
        "One blue mug for $8.00, delivered",
        "12 mugs in 2027",
        "One blue mug for $8.00, delivered",
    ]


@pytest.mark.parametrize(
    ("wrong", "problem"),
    [
        (
            UseTool(tool="look_up", arguments={"order": 1042}),
            "'look_up', only: look_up_order$",
        ),
        (UseTool(tool="look_up_order", arguments={"order": "blue"}), "order: Input should be"),
        (UseTool(tool="look_up_order", arguments={}), "order: Field required"),
        (UseTool(tool="look_up_order", arguments={"order": "\x00"}), "�"),
        (UseTool(tool="look_up_order", arguments={"\ud83d": 1}), "�"),
    ],
    ids=["no such tool", "wrong type", "missing", "zero", "half an emoji"],
)
async def test_a_wrong_request_goes_back_to_the_model(
    database: AsyncConnection, wrong: UseTool, problem: str
) -> None:
    used: list[int] = []

    async def counts(order: int) -> str:
        used.append(order)
        return await look_up_order(order)

    agent = replace(agent_with(counts), model=ScriptedModel([wrong, LOOK_UP, ANSWER]))
    run_id = await start(database, STARTED, NOON)
    await finish(database, PretendClock(), agent)

    events = await history(database, run_id)
    planned, refused, asked_again = events[4:7]  # so it never says that it was sent
    assert planned == ActionPlanned(action_id="a2", tool=wrong.tool, arguments=wrong.arguments)
    assert isinstance(refused, ActionSettled)
    assert (refused.action_id, refused.outcome) == ("a2", "refused")
    assert re.search(problem, refused.result)
    assert asked_again == ActionPlanned(action_id="a3", tool=MODEL, arguments={})
    assert events[-1] == WHOLE_RUN[-1]
    assert used == [1042]  # only the right request


async def test_a_sent_action_is_never_called_refused(database: AsyncConnection) -> None:
    only_planned, sent, unsure = [await start_at(database, events=saved) for saved in (5, 6, 6)]
    no_reply = ActionUnsure(action_id="a2", reason="TimeoutError()")
    await runs.append(database, unsure, 0, no_reply, "ready")
    renamed = replace(new_agent(), tools=[replace(look_up_order, name="find_order")])

    await finish(database, PretendClock(), renamed)

    refused = (await history(database, only_planned))[5]
    assert isinstance(refused, ActionSettled)
    assert refused.outcome == "refused"
    # "Refused" would mean that nothing happened, and that isn't certain any more.
    for run_id, before in ((sent, crashed_after(6)[:7]), (unsure, [*WHOLE_RUN[:6], no_reply])):
        *events, problem = await history(database, run_id)
        assert events == before
        assert isinstance(problem, TryFailed)
        assert "no tool 'look_up_order'" in problem.reason


@pytest.mark.parametrize(
    ("no", "outcome"),
    [(Refused("Order 1042 is\x00 secret"), "refused"), (DidNotHappen("No line"), "did_not_happen")],
    ids=["refused", "did not happen"],
)
async def test_the_model_is_told_after_a_clear_no(
    database: AsyncConnection, no: Exception, outcome: Outcome
) -> None:
    used: list[int] = []
    told: list[Event] = []

    async def says_no_once(order: int) -> str:
        used.append(order)
        if len(used) == 1:
            raise no
        return await look_up_order(order)

    class Model(ScriptedModel):
        async def ask(self, events: Sequence[Event]) -> Reply:
            told.append(events[-2])  # the last event is the plan to ask the model
            return await super().ask(events)

    agent = replace(agent_with(says_no_once), model=Model([LOOK_UP, LOOK_UP, ANSWER]))
    run_id = await start(database, STARTED, NOON)
    await finish(database, PretendClock(), agent)  # the clock stands still, so nobody waited

    settled = ActionSettled(action_id="a2", outcome=outcome, result=str(no).replace("\x00", "�"))
    events = await history(database, run_id)
    assert events[:7] == [*WHOLE_RUN[:6], settled]
    assert told[1] == settled
    assert events[-1] == WHOLE_RUN[-1]
    assert used == [1042, 1042]


async def test_a_model_that_says_no_is_asked_once(database: AsyncConnection) -> None:
    """And not 50 times. Each question costs money, and the answer would be the same."""
    run_id = await start(database, STARTED, NOON)
    no = NoAnswer("It can't help with that")
    agent = replace(new_agent(), model=ScriptedModel([no, LOOK_UP, no, ANSWER]))
    clock = PretendClock()
    await work_for(60, database, clock, agent)

    refused = ActionSettled(action_id="a1", outcome="refused", result=no.reason)
    waits = RunWaiting(reason="The model gave no answer. It can't help with that")
    assert await history(database, run_id) == [*WHOLE_RUN[:3], refused, waits]

    for _ in range(2):  # a person says "go on", and the model says no once more
        await runs.decide(database, run_id, clock.time, go_on)
        await finish(database, clock, agent)
    events = await history(database, run_id)
    assert events.count(waits) == 2
    assert events[-1] == WHOLE_RUN[-1]


@pytest.mark.parametrize("breaks", ["model", "tool"])
@pytest.mark.parametrize(
    "error",
    [
        TimeoutError(),
        OperationalError("The tool's own database is gone"),
        WrongRequest("Only Latch says this before it sends something"),
        ExceptionGroup("Two at once", [Refused("No"), ValueError()]),
    ],
    ids=lambda error: type(error).__name__,
)
async def test_any_other_error_makes_it_unsure(
    database: AsyncConnection, error: Exception, breaks: str
) -> None:
    calls: list[str] = []

    def call(what: str) -> None:
        calls.append(what)
        if what == breaks and calls.count(what) < 3:
            raise error

    async def breaks_twice(order: int) -> str:
        call("tool")
        return await look_up_order(order)

    class Model(ScriptedModel):
        async def ask(self, events: Sequence[Event]) -> Reply:
            call("model")
            return await super().ask(events)

    clock = PretendClock()
    agent = replace(agent_with(breaks_twice), model=Model([LOOK_UP, ANSWER]))
    run_id = await start(database, STARTED, NOON)
    planned = 2 if breaks == "model" else 5
    action_id = "a1" if breaks == "model" else "a2"
    sent, unsure = (
        ActionSent(action_id=action_id),
        ActionUnsure(action_id=action_id, reason=repr(error)),
    )

    await finish(database, clock, agent)
    assert await history(database, run_id) == [*WHOLE_RUN[:planned], sent, unsure]
    cursor = await database.execute("SELECT status FROM actions WHERE action_id = %s", [action_id])
    assert await cursor.fetchall() == [("unsure",)]

    for _ in range(2):  # it's tried again later, and each try is saved
        clock.advance(60)
        await finish(database, clock, agent)
    tries = [sent, unsure, sent, unsure]
    assert await history(database, run_id) == [*WHOLE_RUN[:planned], *tries, *WHOLE_RUN[planned:]]


@pytest.mark.parametrize("kind", ["blind", "read"])
async def test_only_a_read_tool_is_used_again(database: AsyncConnection, kind: Kind) -> None:
    timed_out, crashed, new = [await start_at(database, events=saved) for saved in (6, 6, 5)]
    no_reply = ActionUnsure(action_id="a2", reason="TimeoutError()")
    await runs.append(database, timed_out, 0, no_reply, "ready")
    used: list[int] = []

    async def counts(order: int) -> str:
        used.append(order)
        return await look_up_order(order)

    clock = PretendClock()
    agent = replace(new_agent(), tools=[replace(look_up_order, function=counts, kind=kind)])
    for _ in range(3):
        await finish(database, clock, agent)
        clock.advance(60)

    assert await history(database, new) == WHOLE_RUN  # the first time, every kind is used
    after_timeout = await history(database, timed_out)
    after_crash = await history(database, crashed)
    if kind == "read":
        assert used == [1042] * 3  # once for each run
        assert after_timeout == [*WHOLE_RUN[:6], no_reply, *WHOLE_RUN[5:]]
        assert after_crash == crashed_after(6)
    else:
        assert used == [1042]  # only for the new run
        waiting = RunWaiting(reason="Nobody knows if look_up_order happened")
        assert after_timeout == [*WHOLE_RUN[:6], no_reply, waiting]
        assert after_crash == [*crashed_after(6)[:7], waiting]


async def test_a_tool_that_returns_nothing_still_happened(database: AsyncConnection) -> None:
    used: list[int] = []

    async def forgets_to_return(order: int) -> None:
        used.append(order)

    agent = agent_with(forgets_to_return)  # pyright: ignore[reportArgumentType]
    run_id = await start(database, STARTED, NOON)
    await finish(database, PretendClock(), agent)

    settled = ActionSettled(action_id="a2", outcome="happened", result="None")
    assert await history(database, run_id) == [*WHOLE_RUN[:6], settled, *WHOLE_RUN[7:]]
    assert used == [1042]


def test_two_tools_cant_have_the_same_name() -> None:
    @tool(kind="read")
    async def count_mugs() -> str:
        return "12"

    other = replace(look_up_order, kind="blind")
    with pytest.raises(ValueError, match="'support' has two tools called 'look_up_order'"):
        Agent("support", new_agent().model, [look_up_order, count_mugs, other])


async def test_a_run_that_goes_in_circles_is_stopped(database: AsyncConnection) -> None:
    looks_again = replace(new_agent("circles"), model=ScriptedModel([LOOK_UP] * 99))
    agents = {"circles": looks_again, "support": new_agent()}
    circles = await start(database, RunStarted(agent="circles", task="Look"), NOON)
    good = await start(database, STARTED, NOON)

    while await take_a_turn(database, PretendClock(), LEASE, agents, ignore, stop):
        pass

    events = await history(database, circles)
    assert sum(isinstance(event, ActionSettled) for event in events) == 50
    assert events[-1] == RunStopped(reason="It wasn't finished after 50 steps")
    assert await history(database, good) == WHOLE_RUN
    assert await overview(database, NOON) == [
        (circles, "circles", 152, "stopped"),  # 50 times planned, sent and settled
        (good, "support", 11, "done"),
    ]


async def test_a_run_gets_50_more_steps_from_a_person(database: AsyncConnection) -> None:
    """Two steps for each time it looks: asking the model, and using the tool."""
    short, long = [await start(database, STARTED, NOON) for _ in range(2)]
    agents = {
        short: replace(new_agent(), model=ScriptedModel([LOOK_UP] * 30 + [ANSWER])),
        long: replace(new_agent(), model=ScriptedModel([LOOK_UP] * 99)),
    }
    for run_id in (short, long):
        await database.execute("UPDATE runs SET agent = %s WHERE id = %s", [str(run_id), run_id])

    async def work() -> list[str]:
        """Until nobody has anything to do. Then it returns where the two runs are."""
        by_name = {str(run_id): agent for run_id, agent in agents.items()}
        clock = PretendClock()
        while await take_a_turn(database, clock, LEASE, by_name, ignore, stop):
            pass
        return [place for *_, place in await overview(database, NOON)]

    assert await work() == ["stopped", "stopped"]
    for run_id in (long, short):
        await runs.decide(database, run_id, NOON, go_on)
    assert await work() == ["done", "stopped"]

    finished, stopped = await history(database, short), await history(database, long)
    assert finished[-1] == WHOLE_RUN[-1]
    assert sum(isinstance(event, ActionSettled) for event in finished) == 61
    assert sum(isinstance(event, ActionSettled) for event in stopped) == 100
    assert stopped[-1] == RunStopped(reason="It wasn't finished after 100 steps")


async def test_leaves_runs_of_other_agents_alone(database: AsyncConnection) -> None:
    """They have a worker of their own, or they'll get one."""
    helper = await start(database, RunStarted(agent="helper", task="Hi"), after(0))  # the oldest
    mine = await start(database, STARTED, after(1))
    clock = PretendClock(after(2))
    await finish(database, clock, new_agent())

    assert await history(database, mine) == WHOLE_RUN
    assert await history(database, helper) == [RunStarted(agent="helper", task="Hi")]
    assert await overview(database, clock.time) == [
        (helper, "helper", 1, "ready"),
        (mine, "support", 11, "done"),
    ]
    await finish(database, clock, new_agent("helper"))
    assert (await history(database, helper))[-1] == WHOLE_RUN[-1]


async def test_every_run_gets_its_own_agent(database: AsyncConnection) -> None:
    await start(database, STARTED, after(0))
    await start(database, RunStarted(agent="refunds", task="I paid twice"), after(1))
    clock = PretendClock(after(2))
    asked: list[str] = []

    def find_agent(name: str) -> Agent:
        asked.append(name)
        return new_agent(name)

    agents = Finds(find_agent, "support", "refunds")
    await take_a_turn(database, clock, LEASE, agents, ignore, stop)
    await take_a_turn(database, clock, LEASE, agents, ignore, stop)

    assert asked == ["support", "refunds"]


async def test_many_workers_share_the_runs(database: AsyncConnection) -> None:
    runs = [await start(database, STARTED, NOON) for _ in range(5)]
    steps = [0, 0, 0]
    everyone = asyncio.Barrier(3)

    async def worker(number: int) -> None:
        async with await another(database) as mine:
            await everyone.wait()  # so that they all begin at the same moment
            while await take_a_turn(
                mine, PretendClock(), LEASE, {"support": new_agent()}, ignore, stop
            ):
                steps[number] += 1

    await asyncio.gather(*(worker(number) for number in range(3)))

    assert [await history(database, run_id) for run_id in runs] == [WHOLE_RUN] * 5
    assert all(steps)


async def test_finds_a_run_that_comes_later(database: AsyncConnection) -> None:
    clock = PretendClock()
    done = asyncio.Event()

    def saved(run_id: UUID, number: int, event: Event) -> None:
        if isinstance(event, RunFinished):
            done.set()

    worker = asyncio.create_task(
        work(database, clock, LEASE, {"support": new_agent()}, saved, stop, lambda: None)
    )
    async with await another(database) as mine, asyncio.timeout(5):
        while not clock.sleeping:  # it looks, and finds nothing
            await asyncio.sleep(0.001)
        run_id = await start(mine, STARTED, NOON)

        clock.advance(0.9)
        await asyncio.sleep(0.05)
        assert await history(mine, run_id) == [STARTED]  # it looks once a second, not all the time

        clock.advance(0.1)
        await done.wait()
        assert await history(mine, run_id) == WHOLE_RUN

    worker.cancel()


@pytest.mark.parametrize("seconds", [30, 3])
async def test_a_slow_tool_is_used_only_once(database: AsyncConnection, seconds: int) -> None:
    clock, lease = PretendClock(), timedelta(seconds=seconds)
    run_id = await start(database, STARTED, NOON)
    used: list[int] = []

    async def takes_three_leases(order: int) -> str:
        used.append(order)
        async with await another(database) as mine, asyncio.timeout(5):
            assert await lease_ends_at(mine) == clock.time + lease
            for _ in range(10):
                clock.advance(seconds / 3)
                # Now it's the heartbeat's turn. Wait until it has renewed the lease.
                while await lease_ends_at(mine) != clock.time + lease or not clock.sleeping:
                    await asyncio.sleep(0.001)
                assert await claim(mine, clock.time) is None  # nobody else can take the run
        return await look_up_order(order)

    agent = agent_with(takes_three_leases)
    await finish(database, clock, agent, lease)

    assert used == [1042]
    assert await history(database, run_id) == WHOLE_RUN
    assert await lease_ends_at(database) is None


async def test_stops_when_another_worker_has_the_run(database: AsyncConnection) -> None:
    clock = PretendClock()
    run_id = await start_at(database, events=5)

    async def falls_asleep(order: int) -> str:
        async with await another(database) as mine:
            assert await claim(mine, after(40)) == (run_id, "support", 2)
        clock.advance(40)  # only now this worker notices how late it is
        await asyncio.sleep(5)
        return "This is too late"

    agent = agent_with(falls_asleep)
    async with asyncio.timeout(2):
        assert await take_a_turn(database, clock, LEASE, {agent.name: agent}, ignore, stop)

    assert await history(database, run_id) == WHOLE_RUN[:6]  # it was sent, and that's all we know
    assert await lease_ends_at(database) == after(70)  # and left the other one's lease alone


@pytest.mark.parametrize(
    ("saved", "saves"),
    # It freezes before each save of each turn.
    [(saved, saves) for saved in range(1, 11) for saves in range(one_turn(saved))],
)
async def test_a_worker_that_wakes_up_too_late_saves_nothing(
    database: AsyncConnection, monkeypatch: pytest.MonkeyPatch, saved: int, saves: int
) -> None:
    run_id = await start_at(database, events=saved)
    frozen_at = saved + saves
    whole_run = crashed_after(frozen_at)
    now_saved = whole_run[: frozen_at + one_turn(frozen_at)]
    sent: list[str] = []

    class Model(ScriptedModel):
        async def ask(self, events: Sequence[Event]) -> Reply:
            sent.append("model")
            return await super().ask(events)

    async def counts(order: int) -> str:
        sent.append("tool")
        return await look_up_order(order)

    late = replace(agent_with(counts), model=Model([LOOK_UP, ANSWER]))
    frozen, wake_up = asyncio.Event(), asyncio.Event()
    told: list[int] = []

    def tell(run_id: UUID, number: int, event: Event) -> None:
        told.append(number)

    async def freeze_then_save(
        connection: AsyncConnection, run_id: UUID, ticket: int, event: Event, status: Status
    ) -> int:
        if len(told) == saves:
            frozen.set()
            await wake_up.wait()
        return await runs.append(connection, run_id, ticket, event, status)

    async with await another(database) as mine, asyncio.timeout(5):
        with monkeypatch.context() as patch:
            patch.setattr("latch.worker.loop.append", freeze_then_save)
            # Its clock stands still too, so its heartbeat doesn't warn it.
            late_worker = asyncio.create_task(
                take_a_turn(mine, PretendClock(), LEASE, {late.name: late}, tell, stop)
            )
            await frozen.wait()

        # The lease ends, and another worker has the run.
        assert await take_a_turn(
            database, PretendClock(after(30)), LEASE, {"support": new_agent()}, ignore, stop
        )
        assert await history(database, run_id) == now_saved

        wake_up.set()
        assert await late_worker  # it was refused, and it can go on with another run

    assert told == list(range(saved + 1, frozen_at + 1))
    it_saved_sent = saves > 0 and isinstance(WHOLE_RUN[frozen_at - 1], ActionSent)
    assert len(sent) == it_saved_sent  # if it can't save "sent", it doesn't send anything
    assert await history(database, run_id) == now_saved
    await finish(database, PretendClock(after(30)), new_agent())
    assert await history(database, run_id) == whole_run


class NoPrice(ScriptedModel):
    async def most_it_can_cost(self, events: Sequence[Event]) -> Money:
        raise ValueError("Bad day")


@pytest.mark.parametrize("problem", ["no price", "no answer", "broken tool", "broken local tool"])
async def test_after_eight_tries_a_person_has_to_look(
    database: AsyncConnection, problem: str
) -> None:
    async def breaks(order: int) -> str:
        raise ValueError("Bad day")

    async def breaks_here(connection: AsyncConnection, order: int) -> str:
        raise ValueError("Bad day")

    broken_local_tool = replace(look_up_order, kind="local", function=breaks_here)
    agent = {
        "no price": replace(new_agent(), model=NoPrice([])),
        "no answer": replace(new_agent(), model=ScriptedModel([])),
        "broken tool": agent_with(breaks),
        "broken local tool": replace(new_agent(), tools=[broken_local_tool]),
    }[problem]
    clock = PretendClock()
    bad = await start(database, RunStarted(agent="bad", task="Where is order 1042?"), NOON)
    good = await start(database, STARTED, after(1))
    agents = {"support": new_agent(), "bad": agent}
    failed_at: list[datetime] = []

    def saved(run_id: UUID, number: int, event: Event) -> None:
        if isinstance(event, ActionUnsure | TryFailed):
            assert run_id == bad
            failed_at.append(clock.time)

    for _ in range(2000):
        while await take_a_turn(database, clock, LEASE, agents, saved, stop):
            pass
        clock.advance(0.1)

    assert await history(database, good) == WHOLE_RUN  # the other run didn't have to wait
    *events, last = await history(database, bad)
    reasons = [event.reason for event in events if isinstance(event, ActionUnsure | TryFailed)]
    no_answer = "IndexError('list index out of range')"
    assert reasons == [no_answer if problem == "no answer" else "ValueError('Bad day')"] * 8
    assert last == RunWaiting(reason=f"It failed 8 times. The last time: {reasons[0]}")
    assert await overview(database, clock.time) == [
        (bad, "bad", len(events) + 1, "waiting"),
        (good, "support", 11, "done"),
    ]

    pauses = [(b - a).total_seconds() for a, b in pairwise(failed_at)]
    for seconds, expected_pause in zip(pauses, (1, 2, 4, 8, 16, 32, 64), strict=True):
        assert expected_pause <= seconds <= expected_pause * 1.5 + 0.2


async def test_only_tries_in_a_row_count(database: AsyncConnection) -> None:
    run_id = await start(database, STARTED, NOON)
    calls = {"model": 0, "tool": 0}

    def call(what: str) -> None:
        calls[what] += 1
        if calls[what] % 8:  # seven times it fails, and then it works
            raise TimeoutError

    async def breaks_often(order: int) -> str:
        call("tool")
        return await look_up_order(order)

    class Model(ScriptedModel):
        async def ask(self, events: Sequence[Event]) -> Reply:
            call("model")
            return await super().ask(events)

    clock = PretendClock()
    agent = replace(agent_with(breaks_often), model=Model([LOOK_UP, ANSWER]))
    for _ in range(30):
        await finish(database, clock, agent)
        clock.advance(100)

    assert calls == {"model": 16, "tool": 8}
    assert (await history(database, run_id))[-1] == WHOLE_RUN[-1]


async def test_a_tool_that_kills_its_worker_is_used_eight_times(database: AsyncConnection) -> None:
    run_id = await start(database, STARTED, NOON)
    clock = PretendClock()
    used: list[int] = []

    async def crashes(order: int) -> str:
        used.append(order)
        raise SystemExit

    for _ in range(12):
        with suppress(SystemExit):
            await finish(database, clock, agent_with(crashes))
        clock.advance(60)

    assert used == [1042] * 8
    lost = "It was sent, but no result was saved"
    last = (await history(database, run_id))[-1]
    assert last == RunWaiting(reason=f"It failed 8 times. The last time: {lost}")


async def test_two_runs_dont_come_back_at_the_same_moment(database: AsyncConnection) -> None:
    for _ in range(5):
        await start(database, STARTED, NOON)
    agents = Finds(broken, "support")
    while await take_a_turn(database, PretendClock(), LEASE, agents, ignore, stop):
        pass

    cursor = await database.execute("SELECT wake_at FROM runs")
    wakes = {wake_at for (wake_at,) in await cursor.fetchall()}
    assert len(wakes) == 5
    assert after(1) <= min(wakes) and max(wakes) <= after(1.5)


@pytest.mark.tables_by_hand
async def test_a_run_from_a_newer_latch_is_left_alone(database: AsyncConnection) -> None:
    newer = await start(database, STARTED, NOON)
    good = await start(database, STARTED, after(1))
    await database.execute(
        """UPDATE events SET data = '{"type": "from_the_future"}' WHERE run_id = %s""", [newer]
    )
    clock = PretendClock(after(2))
    failures: list[tuple[UUID, str]] = []

    def failed(run_id: UUID, error: Exception) -> None:
        failures.append((run_id, type(error).__name__))

    while await take_a_turn(database, clock, LEASE, {"support": new_agent()}, ignore, failed):
        pass

    assert failures == [(newer, "ValidationError")]
    assert await history(database, good) == WHOLE_RUN
    clock.advance(59)
    assert not await take_a_turn(database, clock, LEASE, {"support": new_agent()}, ignore, failed)
    clock.advance(1)
    assert await take_a_turn(database, clock, LEASE, {"support": new_agent()}, ignore, failed)


async def test_a_problem_isnt_saved_if_the_run_is_lost(database: AsyncConnection) -> None:
    run_id = await start(database, STARTED, NOON)

    async with await another(database) as other:

        def somebody_else_takes_it(name: str) -> Agent:
            other.pgconn.exec_(b"UPDATE runs SET ticket = ticket + 1")
            raise LookupError

        assert await take_a_turn(
            database, PretendClock(), LEASE, Finds(somebody_else_takes_it, "support"), ignore, stop
        )

    assert await history(database, run_id) == [STARTED]
    assert await lease_ends_at(database) == after(30)  # the other worker still has it


async def test_stops_when_the_database_is_gone(database: AsyncConnection) -> None:
    await start(database, STARTED, NOON)
    failures: list[Exception] = []

    async with await another(database) as mine:

        def loses_the_database(name: str) -> Agent:
            mine.pgconn.finish()
            raise LookupError

        with pytest.raises(OperationalError):
            await take_a_turn(
                mine,
                PretendClock(),
                LEASE,
                Finds(loses_the_database, "support"),
                ignore,
                lambda run_id, error: failures.append(error),
            )

    assert failures == []  # it can't promise to try this run again


async def test_ctrl_c_waits_for_the_tool(database: AsyncConnection) -> None:
    clock = PretendClock()
    run_id = await start(database, STARTED, NOON)
    started, waiting = asyncio.Event(), asyncio.Event()
    used: list[int] = []

    async def takes_three_leases(order: int) -> str:
        used.append(order)
        started.set()
        await waiting.wait()
        async with await another(database) as mine, asyncio.timeout(5):
            for _ in range(10):
                clock.advance(10)
                while await lease_ends_at(mine) != clock.time + LEASE or not clock.sleeping:
                    await asyncio.sleep(0.001)
                assert await claim(mine, clock.time) is None  # the heartbeat goes on too
        return await look_up_order(order)

    agent = agent_with(takes_three_leases)
    worker = asyncio.create_task(
        work(database, clock, LEASE, {agent.name: agent}, ignore, stop, waiting.set)
    )
    async with asyncio.timeout(5):
        await started.wait()
        worker.cancel()  # this is what Ctrl-C does
        with pytest.raises(asyncio.CancelledError):
            await worker

    assert used == [1042]
    assert await history(database, run_id) == WHOLE_RUN[:7]  # the result is saved, and no more
    assert await claim(database, clock.time) is not None


async def test_ctrl_c_twice_stops_at_once(database: AsyncConnection) -> None:
    run_id = await start(database, STARTED, NOON)
    started, waiting = asyncio.Event(), asyncio.Event()

    async def takes_forever(order: int) -> str:
        started.set()
        await asyncio.sleep(60)
        return "This is too late"

    agent = agent_with(takes_forever)
    worker = asyncio.create_task(
        work(database, PretendClock(), LEASE, {agent.name: agent}, ignore, stop, waiting.set)
    )
    async with asyncio.timeout(5):
        await started.wait()
        worker.cancel()
        await waiting.wait()
        await asyncio.sleep(0.05)
        assert not worker.done()

        worker.cancel()
        with pytest.raises(asyncio.CancelledError):
            await worker

    assert await history(database, run_id) == WHOLE_RUN[:6]  # the next worker makes it unsure
    assert await claim(database, NOON) is not None


@pytest.mark.parametrize("end", ["an error", "Ctrl-C twice"])
async def test_a_broken_transaction_doesnt_stop_the_worker(
    database: AsyncConnection, end: str
) -> None:
    """A save that's stopped at a bad moment leaves one behind. The nightly lab found that."""
    broken = asyncio.Event()

    @tool(kind="read")
    async def look() -> str:
        await database.execute("BEGIN")
        try:
            await database.execute("SELECT 1 / 0")
        except DivisionByZero:
            broken.set()
            if end == "an error":
                raise
        return await asyncio.sleep(60, "Nothing")

    agent = Agent("a", ScriptedModel([UseTool(tool="look", arguments={})]), [look])
    clock = PretendClock()
    run_id = await start(database, agent.new_run("Look"), NOON)
    await take_a_turn(database, clock, LEASE, {"a": agent}, ignore, stop)
    turn = asyncio.create_task(take_a_turn(database, clock, LEASE, {"a": agent}, ignore, stop))
    await broken.wait()
    if end == "an error":
        assert await turn
        assert isinstance((await history(database, run_id))[-1], ActionUnsure)
    else:
        turn.cancel()
        with suppress(asyncio.CancelledError):
            await turn
    assert database.info.transaction_status == TransactionStatus.IDLE
    clock.advance(LEASE.total_seconds() - 1)  # so it was put back, and not only forgotten
    assert await claim(database, clock.time, LEASE, ["a"]) is not None


@pytest.mark.parametrize("twice", [True, False])
async def test_ctrl_c_works_when_postgres_has_just_gone(
    database: AsyncConnection, twice: bool
) -> None:
    await start(database, STARTED, NOON)
    started, waiting = asyncio.Event(), asyncio.Event()

    async def takes_a_while(order: int) -> str:
        started.set()
        await waiting.wait()
        await asyncio.sleep(60 if twice else 0.01)
        return "Nobody can save this"

    agent = agent_with(takes_a_while)
    async with asyncio.timeout(5), await another(database) as mine:
        worker = asyncio.create_task(
            work(mine, PretendClock(), LEASE, {agent.name: agent}, ignore, stop, waiting.set)
        )
        await started.wait()
        mine.pgconn.finish()  # the worker doesn't know it yet
        worker.cancel()
        if twice:
            await waiting.wait()
            worker.cancel()
        with pytest.raises(asyncio.CancelledError):  # not an OperationalError
            await worker


@pytest.mark.parametrize("twice", [True, False])
@pytest.mark.parametrize("moment", ["before", "after"])
@pytest.mark.parametrize(
    ("slow", "agents", "before", "events"),
    [
        # It finishes the plan, "sent", the call and the result.
        ("claim", {"support": new_agent()}, 1, 4),
        ("append", {"support": new_agent()}, 1, 4),
        ("append", {"support": new_agent()}, 2, 4),
        ("put_back", {"support": new_agent()}, 1, 4),
        ("append", Finds(broken, "support"), 1, 2),  # the run has an error
        ("put_back", Finds(broken, "support"), 1, 2),
    ],
)
async def test_ctrl_c_can_come_at_any_moment(
    database: AsyncConnection,
    monkeypatch: pytest.MonkeyPatch,
    slow: str,
    agents: Mapping[str, Agent],
    before: int,
    events: int,
    moment: str,
    twice: bool,
) -> None:
    run_id = await start_at(database, events=before)
    now, waiting = asyncio.Event(), asyncio.Event()
    real = getattr(runs, slow)

    async def slower(*arguments: object) -> object:
        if moment == "before":
            now.set()
            await asyncio.sleep(0.02)
        result = await real(*arguments)
        now.set()
        await asyncio.sleep(0.02)
        return result

    monkeypatch.setattr(f"latch.worker.loop.{slow}", slower)
    worker = asyncio.create_task(
        work(database, PretendClock(), LEASE, agents, ignore, stop, waiting.set)
    )
    async with asyncio.timeout(5):
        await now.wait()
        worker.cancel()
        if twice:
            await waiting.wait()
            worker.cancel()
        with pytest.raises(asyncio.CancelledError):
            await worker

    saved = await history(database, run_id)
    failed = [STARTED, TryFailed(reason="LookupError('Bad day')")]
    expected = failed if isinstance(agents, Finds) else WHOLE_RUN
    if twice:
        assert before <= len(saved) <= events
        assert saved == expected[: len(saved)]
    else:
        assert saved == expected[:events]  # a turn that had begun is finished
        if expected == WHOLE_RUN:  # after an error, the run sleeps for a while
            assert await claim(database, NOON) is not None
            return
    assert await claim(database, after(60)) is not None  # at the latest when the lease ends


async def test_ctrl_c_while_a_save_is_refused(
    database: AsyncConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_id = await start(database, STARTED, NOON)
    saving = asyncio.Event()

    async def late_append(
        connection: AsyncConnection, run_id: UUID, ticket: int, event: Event, status: Status
    ) -> int:
        if not saving.is_set():  # somebody else takes the run, just before the first save
            assert await claim(connection, after(40)) == (run_id, "support", 2)
            saving.set()
            await asyncio.sleep(0.02)
        return await runs.append(connection, run_id, ticket, event, status)

    monkeypatch.setattr("latch.worker.loop.append", late_append)
    worker = asyncio.create_task(
        work(database, PretendClock(), LEASE, {"support": new_agent()}, ignore, stop, lambda: None)
    )
    async with asyncio.timeout(5):
        await saving.wait()
        worker.cancel()
        with pytest.raises(asyncio.CancelledError):
            await worker

    # The worker stopped, it saved nothing, and the other one still has the run.
    assert await history(database, run_id) == WHOLE_RUN[:1]
    assert await claim(database, after(41)) is None


@pytest.mark.parametrize("saved", range(1, 12))
async def test_a_new_worker_carries_on_after_any_event(
    database: AsyncConnection, saved: int
) -> None:
    run_id = await start_at(database, events=saved)
    assert await history(database, run_id) == WHOLE_RUN[:saved]

    await finish(database, PretendClock(), new_agent())

    assert await history(database, run_id) == crashed_after(saved)


async def test_a_lost_result_is_looked_up_again(database: AsyncConnection) -> None:
    clock = PretendClock()
    run_id = await start(database, STARTED, NOON)
    asked: list[int] = []

    async def crashes_once(order: int) -> str:
        asked.append(order)
        if len(asked) == 1:
            raise SystemExit("Crashed before the result was saved")
        return await look_up_order(order)

    agent = agent_with(crashes_once)
    with pytest.raises(SystemExit):
        await finish(database, clock, agent)
    clock.advance(29.9)
    await finish(database, clock, agent)
    assert asked == [1042]  # the run is still borrowed

    clock.advance(0.1)
    await finish(database, clock, agent)

    assert asked == [1042, 1042]
    assert await history(database, run_id) == crashed_after(6)


async def test_it_is_saved_as_sent_before_the_tool_is_used(database: AsyncConnection) -> None:
    run_id = await start(database, STARTED, NOON)
    seen: list[Event] = []

    async def looks_around(order: int) -> str:
        assert database.info.transaction_status == TransactionStatus.IDLE
        assert await claim(database, NOON) is None  # nobody else can take it
        seen.extend(await history(database, run_id))
        cursor = await database.execute("SELECT status FROM actions ORDER BY action_id")
        assert await cursor.fetchall() == [("settled",), ("sent",)]
        return await look_up_order(order)

    agent = agent_with(looks_around)
    await finish(database, PretendClock(), agent)

    assert seen == WHOLE_RUN[:6]
