"""The same things as on the command line, but asked by a browser."""

import asyncio
from collections.abc import AsyncGenerator
from datetime import datetime, timedelta
from uuid import UUID, uuid4

import httpx
import pytest
from psycopg import AsyncConnection

from examples.support.agent import support
from latch.api.app import create_app
from latch.api.login import Login
from latch.core.events import (
    ActionPlanned,
    ActionSent,
    ActionSettled,
    ActionUnsure,
    EmptyBudget,
    Event,
    Hold,
    PersonDecided,
    RunCancelled,
    RunFinished,
    RunStarted,
    RunStopped,
    RunWaiting,
)
from latch.core.money import usd
from latch.core.state import RunState, apply
from latch.store import budgets, runs
from latch.store.clock import PostgresClock
from latch.store.database import LOCAL
from latch.store.runs import append, claim, history, lock, put_back, start
from latch.worker.loop import take_a_turn
from tests.helpers import TASK, another, ignore, stop

AGENTS = {"support": support}


@pytest.fixture
async def browser(
    database: AsyncConnection, monkeypatch: pytest.MonkeyPatch
) -> AsyncGenerator[httpx.AsyncClient]:
    """It talks to the API without a network, and the API uses the test's database."""
    monkeypatch.setenv("LATCH_DATABASE_URL", f"{LOCAL.rpartition('/')[0]}/{database.info.dbname}")
    login = Login("http://127.0.0.1:8400")
    transport = httpx.ASGITransport(create_app(AGENTS, login))
    async with httpx.AsyncClient(transport=transport, base_url=f"{login.address}/api") as client:
        await client.get(login.link or "")
        yield client


async def begin(database: AsyncConnection, task: str = TASK) -> UUID:
    return await start(database, support.new_run(task), await PostgresClock(database).now())


async def told(database: AsyncConnection, task: str, *events: Event, agent: str = "a") -> UUID:
    """A run in which exactly this has happened."""
    now = await PostgresClock(database).now()
    started = RunStarted(agent=agent, task=task)
    run_id, state = await start(database, started, now), apply(RunState(), started)
    for event in events:
        state = apply(state, event)
        await append(database, run_id, 0, event, state.status)
    return run_id


def paid(amount: str, budget: str = "model", action_id: str = "a1") -> list[Event]:
    hold = Hold(budget=budget, amount=usd(amount))
    return [
        ActionPlanned(action_id=action_id, tool="pay", arguments={"order": 1045}),
        ActionSent(action_id=action_id, hold=hold),
        ActionSettled(action_id=action_id, outcome="happened", result="Paid"),
    ]


async def turn(database: AsyncConnection, worker: str = "Ann") -> bool:
    """One worker does one step of one run."""
    clock = PostgresClock(database)
    lease = timedelta(seconds=30)
    return await take_a_turn(database, clock, lease, AGENTS, ignore, stop, worker)


async def test_shows_a_run(browser: httpx.AsyncClient, database: AsyncConnection) -> None:
    await budgets.share(database, "refunds", usd("9"))
    run_id = await begin(database)
    await turn(database)

    run = (await browser.get(f"/runs/{run_id}")).raise_for_status().json()
    assert run["id"] == str(run_id)
    assert (run["agent"], run["task"], run["steps"], run["most_steps"]) == ("support", TASK, 1, 50)
    assert [each["event"]["type"] for each in run["events"]] == [
        "run_started",
        "action_planned",
        "action_sent",
        "action_settled",
    ]
    assert [each["number"] for each in run["events"]] == [1, 2, 3, 4]
    assert [each["worker"] for each in run["events"]] == [None, "Ann", "Ann", "Ann"]
    assert run["where"]["place"] == "ready"
    assert run["budgets"] == [
        {"name": "refunds", "shared": True, "most": 9_000_000, "held": 0, "spent": 0}
    ]


async def test_says_who_has_the_run(browser: httpx.AsyncClient, database: AsyncConnection) -> None:
    run_id = await begin(database)
    now = await PostgresClock(database).now()
    await claim(database, now, timedelta(seconds=30), worker="Ann")

    run = (await browser.get(f"/runs/{run_id}")).json()
    where = run["where"]
    assert (where["place"], where["worker"]) == ("borrowed", "Ann")
    assert datetime.fromisoformat(where["heard_at"]) == now
    assert datetime.fromisoformat(where["lease_ends_at"]) == now + timedelta(seconds=30)
    assert now <= datetime.fromisoformat(run["now"]) < now + timedelta(seconds=10)


async def test_there_is_no_such_run(browser: httpx.AsyncClient) -> None:
    nobody = uuid4()
    answer = await browser.get(f"/runs/{nobody}")
    assert (answer.status_code, answer.json()) == (404, {"detail": f"There is no run {nobody}"})
    assert (await browser.get("/runs/1042")).status_code == 422


async def test_postgres_is_gone(
    browser: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LATCH_DATABASE_URL", "postgresql://127.0.0.1:1/latch")
    answer = await browser.get(f"/runs/{uuid4()}")
    assert answer.status_code == 503
    assert answer.json() == {"detail": "Can't use Postgres. Is it running?"}


async def tasks(browser: httpx.AsyncClient, query: str = "") -> list[str]:
    runs = (await browser.get(f"/runs{query}")).raise_for_status().json()["runs"]
    return [run["task"] for run in runs]


async def test_lists_the_newest_runs_first(
    browser: httpx.AsyncClient, database: AsyncConnection
) -> None:
    for number in range(27):
        await told(database, f"Task {number}")
    first = (await browser.get("/runs")).json()
    assert [run["task"] for run in first["runs"]] == [f"Task {n}" for n in range(26, 1, -1)]
    assert (first["total"], first["places"], first["exact"]) == (27, {"ready": 27}, True)
    assert await tasks(browser, "?page=1") == ["Task 1", "Task 0"]
    assert await tasks(browser, "?page=2") == []


async def test_a_row_says_the_most_important_things(
    browser: httpx.AsyncClient, database: AsyncConnection
) -> None:
    await budgets.share(database, "model", usd("5"))
    await budgets.share(database, "refunds", usd("100"))
    again = ActionSent(action_id="a2", hold=Hold(budget="refunds", amount=usd("8")))
    lost = ActionUnsure(action_id="a2", reason="No reply")
    refund = [*paid("8", "refunds", "a2")[:2], lost, again]
    run_id = await told(
        database, "My mug is broken", *paid("0.02"), *refund, RunWaiting(reason="Help")
    )
    await told(database, "Where is it?", RunFinished(answer="Here"))

    done, waiting = (await browser.get("/runs")).json()["runs"]
    assert (waiting["id"], waiting["agent"]) == (str(run_id), "a")
    assert waiting["where"]["place"] == "waiting"
    assert waiting["ended_at"] is None
    assert waiting["money"] == [
        {"budget": "model", "spent": 20_000, "held": 0},
        {"budget": "refunds", "spent": 8_000_000, "held": 8_000_000},
    ]
    assert done["ended_at"] > done["started_at"]
    assert done["summary"] == {"answer": "Here", "helped": False, "taken_over": 0, "said_no": None}


async def test_counts_the_runs_in_each_place(
    browser: httpx.AsyncClient, database: AsyncConnection
) -> None:
    await told(database, "borrowed")
    now = await PostgresClock(database).now()
    await claim(database, now)
    asleep = await told(database, "asleep")
    await put_back(database, asleep, 0, now + timedelta(hours=1))
    await told(database, "ready")
    await told(database, "waiting", RunWaiting(reason="Help"))
    await told(database, "stopped", RunStopped(reason="Too long"))
    await told(database, "done", RunFinished(answer="Yes"))
    await told(database, "cancelled", RunCancelled())

    everywhere = ["cancelled", "done", "stopped", "waiting", "ready", "asleep", "borrowed"]
    found = (await browser.get("/runs")).json()
    assert [run["task"] for run in found["runs"]] == everywhere
    assert [run["where"]["place"] for run in found["runs"]] == everywhere
    assert found["places"] == dict.fromkeys(everywhere, 1)

    found = (await browser.get("/runs?place=waiting&place=stopped")).json()
    assert [run["task"] for run in found["runs"]] == ["stopped", "waiting"]
    assert found["total"] == 2
    assert found["places"] == dict.fromkeys(everywhere, 1)  # so the other tabs keep their numbers


async def test_finds_a_run_by_its_words(
    browser: httpx.AsyncClient, database: AsyncConnection
) -> None:
    await budgets.share(database, "model", usd("5"))
    broken = await told(database, "My mug is broken", *paid("1"))
    await told(database, "Where is my blue mug?", RunFinished(answer="It's on its way"))
    await told(database, "Do you sell plates?", agent="Sales")

    assert await tasks(browser, "?text=MUG") == ["Where is my blue mug?", "My mug is broken"]
    assert await tasks(browser, "?text=blue+mug") == ["Where is my blue mug?"]
    assert await tasks(browser, "?text=mug+1045") == ["My mug is broken"]  # the order is in a step
    assert await tasks(browser, "?text=way") == ["Where is my blue mug?"]  # and this in the answer
    assert await tasks(browser, f"?text={str(broken)[:8]}") == ["My mug is broken"]
    assert await tasks(browser, "?text=sales") == ["Do you sell plates?"]
    assert await tasks(browser, "?text=%25") == []


async def test_finds_what_comes_closest(
    browser: httpx.AsyncClient, database: AsyncConnection
) -> None:
    await told(database, "The handle of order 1127 is off")
    await told(database, "Where is my blue mug?")
    await told(database, "Is the blue mug sold out?")

    async def closest(text: str) -> list[str]:
        found = (await browser.get("/runs", params={"text": text})).json()
        assert found["exact"] == (not found["runs"])
        return [run["task"] for run in found["runs"]]

    blue = ["Is the blue mug sold out?", "Where is my blue mug?"]
    assert await closest("broken blue mug") == blue
    assert await closest("my blue mug of order 1127") == ["The handle of order 1127 is off"]
    assert await closest("a big green plate mug") == []  # that's only one of five


async def test_sorts_by_time_and_by_money(
    browser: httpx.AsyncClient, database: AsyncConnection
) -> None:
    for budget in ("model", "refunds"):
        await budgets.share(database, budget, usd("100"))
    done = RunFinished(answer="Yes")
    await told(database, "slow", *paid("2"), *paid("1", "refunds", "a2"))
    await told(database, "cheap", *paid("1"), *paid("9", "refunds", "a2"), done)
    await told(database, "free", done)

    assert await tasks(browser, "?down=false") == ["slow", "cheap", "free"]
    assert await tasks(browser, "?sort=cost") == ["slow", "cheap", "free"]
    assert await tasks(browser, "?sort=cost&budget=refunds") == ["cheap", "slow", "free"]
    assert await tasks(browser, "?sort=cost&down=false") == ["free", "cheap", "slow"]
    assert await tasks(browser, "?sort=took") == ["slow", "cheap", "free"]  # it isn't over yet
    assert await tasks(browser, "?sort=took&down=false") == ["free", "cheap", "slow"]


async def test_lists_one_agent_or_one_time(
    browser: httpx.AsyncClient, database: AsyncConnection
) -> None:
    await told(database, "before", agent="sales")
    moment = (await PostgresClock(database).now()).isoformat()
    await told(database, "after", agent="support")

    assert await tasks(browser, "?agent=sales") == ["before"]
    for name, expected in (("since", ["after"]), ("until", ["before"])):
        found = (await browser.get("/runs", params={name: moment})).json()
        assert [run["task"] for run in found["runs"]] == expected
        assert found["agents"] == ["sales", "support"]  # the menu always has all of them


@pytest.mark.parametrize("query", ["color=red", "page=-1", "place=here", "since=2030-01-01T12:00"])
async def test_refuses_a_filter_that_it_doesnt_know(browser: httpx.AsyncClient, query: str) -> None:
    assert (await browser.get(f"/runs?{query}")).status_code == 422


async def decide(browser: httpx.AsyncClient, run_id: UUID, **decision: str) -> httpx.Response:
    return await browser.post(f"/runs/{run_id}/decision", json=decision)


REFUND = ActionPlanned(action_id="a1", tool="refund", arguments={"order": 1045, "amount": "220"})
ASKS = [REFUND, RunWaiting(reason="It's a lot", approve="a14b")]


async def test_says_yes_to_what_you_saw(
    browser: httpx.AsyncClient, database: AsyncConnection
) -> None:
    run_id = await told(database, "All my mugs are broken", *ASKS)
    question = (await browser.get(f"/runs/{run_id}")).json()["question"]
    assert question["choices"] == ["approve", "refuse"]
    assert question["action"]["arguments"] == REFUND.arguments

    old = await decide(browser, run_id, decision="approve", action_id="a1", fingerprint="0000")
    assert old.status_code == 409
    assert old.json() == {"detail": "This isn't what you've seen any more. Look at it again."}

    seen = question["fingerprint"]
    yes = await decide(browser, run_id, decision="approve", action_id="a1", fingerprint=seen)
    assert yes.status_code == 200
    run = yes.json()
    assert (run["question"], run["where"]["place"]) == (None, "ready")
    decided = run["events"][-1]["event"]
    assert (decided["decision"], decided["by"]) == ("approved", "this computer")
    assert decided["fingerprint"] == "a14b"


async def test_says_no(browser: httpx.AsyncClient, database: AsyncConnection) -> None:
    run_id = await told(database, "All my mugs are broken", *ASKS)
    run = (await decide(browser, run_id, decision="refuse", action_id="a1")).json()
    *_, decided, settled = [each["event"] for each in run["events"]]
    assert (decided["decision"], settled["outcome"]) == ("refused", "refused")


async def test_only_the_first_answer_counts(
    browser: httpx.AsyncClient, database: AsyncConnection
) -> None:
    run_id = await told(database, "All my mugs are broken", *ASKS)
    async with await another(database) as other:
        answers = await asyncio.gather(
            decide(browser, run_id, decision="approve", action_id="a1", fingerprint="a14b"),
            decide(browser, run_id, decision="refuse", action_id="a1"),
            decide(browser, run_id, decision="approve", action_id="a1", fingerprint="a14b"),
        )
        events = await history(other, run_id)
    assert sorted(each.status_code for each in answers) == [200, 409, 409]
    [said] = [event.decision for event in events if isinstance(event, PersonDecided)]
    for late in answers:
        if late.status_code == 409:
            assert late.json()["detail"].startswith(f"this computer was faster: {said}. This run")


async def test_says_what_a_person_found_out(
    browser: httpx.AsyncClient, database: AsyncConnection
) -> None:
    lost = ActionUnsure(action_id="a1", reason="No reply")
    unsure = [REFUND, ActionSent(action_id="a1"), lost, RunWaiting(reason="Nobody knows")]
    for said in ("happened", "did_not_happen"):
        run_id = await told(database, "My mug is broken", *unsure)
        question = (await browser.get(f"/runs/{run_id}")).json()["question"]
        assert question["choices"] == ["happened", "did_not_happen"]
        run = (await decide(browser, run_id, decision=said, action_id="a1")).json()
        assert run["events"][-1]["event"]["outcome"] == said


async def test_lets_a_run_go_on(browser: httpx.AsyncClient, database: AsyncConnection) -> None:
    run_id = await told(database, "Where is it?", RunStopped(reason="Too long"))
    question = (await browser.get(f"/runs/{run_id}")).json()["question"]
    assert (question["choices"], question["reason"]) == (["go_on"], "Too long")
    run = (await decide(browser, run_id, decision="go_on")).json()
    assert (run["where"]["place"], run["question"]) == ("ready", None)

    again = await decide(browser, run_id, decision="go_on")
    assert again.status_code == 409
    assert again.json()["detail"].startswith("this computer was faster: go_on. This run")


async def test_nobody_was_faster(browser: httpx.AsyncClient, database: AsyncConnection) -> None:
    problem = "This run doesn't wait for a yes. It's"
    ready = await told(database, "Where is it?")
    answer = await decide(browser, ready, decision="refuse", action_id="a1")
    assert answer.json() == {"detail": f"{problem} ready."}
    other = await told(database, "Where is it?", RunWaiting(reason="Help"))
    answer = await decide(browser, other, decision="refuse", action_id="a1")
    assert answer.json() == {"detail": f"{problem} waiting."}


async def test_adds_money(browser: httpx.AsyncClient, database: AsyncConnection) -> None:
    now = await PostgresClock(database).now()
    started = RunStarted(agent="a", task="Where is it?", budgets={"model": usd("0.50")})
    run_id = await start(database, started, now)
    empty = EmptyBudget(name="model", shared=False)
    await append(database, run_id, 0, RunWaiting(reason="No money", empty=empty), "waiting")

    question = (await browser.get(f"/runs/{run_id}")).json()["question"]
    assert question["choices"] == ["go_on", "add_money"]
    for wrong in ("-1", "1.005", "a lot", 1):
        answer = await browser.post(
            f"/runs/{run_id}/decision", json={"decision": "go_on", "add": wrong}
        )
        assert answer.status_code == 422
        assert "Write dollars" in answer.json()["detail"]
    run = (await decide(browser, run_id, decision="go_on", add="0.25")).json()
    assert run["budgets"][0]["most"] == 750_000


@pytest.mark.parametrize(
    "decision",
    [
        {"decision": "approve", "action_id": "a1"},  # without saying what was on the screen
        {"decision": "refuse"},
        {"decision": "maybe", "action_id": "a1"},
        {"decision": "refuse", "action_id": "a1", "because": "no"},
        {},
    ],
)
async def test_refuses_half_a_decision(
    browser: httpx.AsyncClient, database: AsyncConnection, decision: dict[str, str]
) -> None:
    run_id = await told(database, "All my mugs are broken", *ASKS)
    answer = await decide(browser, run_id, **decision)
    assert (answer.status_code, type(answer.json()["detail"])) == (422, str)
    assert len(await history(database, run_id)) == 3


async def test_cancels_a_run(browser: httpx.AsyncClient, database: AsyncConnection) -> None:
    run_id = await told(database, "Forget it")
    run = (await browser.post(f"/runs/{run_id}/cancel")).json()
    assert run["where"]["place"] == "cancelled"
    assert run["events"][1]["event"]["by"] == "this computer"

    again = await browser.post(f"/runs/{run_id}/cancel")
    assert again.status_code == 409
    assert again.json() == {"detail": "It's too late to cancel this run. It's cancelled."}
    assert (await browser.post(f"/runs/{uuid4()}/cancel")).status_code == 404


async def test_a_busy_run_can_be_tried_again(
    browser: httpx.AsyncClient, database: AsyncConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(runs, "PATIENCE", timedelta(milliseconds=20))
    run_id = await told(database, "Forget it")
    async with database.transaction():
        await lock(database, run_id, 0)
        answer = await browser.post(f"/runs/{run_id}/cancel")
    assert (answer.status_code, answer.json()["detail"][-10:]) == (409, "Try again.")


async def test_starts_a_run(browser: httpx.AsyncClient, database: AsyncConnection) -> None:
    answer = await browser.post("/runs", json={"agent": "support", "task": TASK})
    assert answer.status_code == 201
    run = answer.json()
    assert (run["agent"], run["task"], run["where"]["place"]) == ("support", TASK, "ready")
    assert await history(database, UUID(run["id"])) == [support.new_run(TASK)]


async def test_the_same_key_is_the_same_run(
    browser: httpx.AsyncClient, database: AsyncConnection
) -> None:
    async def begin(key: str | None, task: str = TASK) -> httpx.Response:
        headers = {} if key is None else {"Idempotency-Key": key}
        return await browser.post("/runs", json={"agent": "support", "task": task}, headers=headers)

    answers = await asyncio.gather(*(begin("monday") for _ in range(5)))  # all at the same moment
    answers.append(await begin("monday"))
    assert {each.status_code for each in answers} == {201}
    [run_id] = {each.json()["id"] for each in answers}

    other = await begin("monday", "Another task")
    assert other.status_code == 409
    assert other.json()["detail"] == f"The key 'monday' belongs to another run already: {run_id}"
    await begin("tuesday")
    await begin(None)
    await begin(None)
    assert (await browser.get("/runs")).json()["total"] == 4


@pytest.mark.parametrize(
    ("new", "problem"),
    [
        ({"agent": "nobody", "task": TASK}, "There is no agent 'nobody', only: support"),
        ({"agent": "support"}, "task: Field required"),
        ({"agent": "support", "task": ""}, "task: String should have at least 1 character"),
    ],
)
async def test_cant_start_this(
    browser: httpx.AsyncClient, new: dict[str, str], problem: str
) -> None:
    answer = await browser.post("/runs", json=new)
    assert (answer.status_code, answer.json()) == (422, {"detail": problem})


async def test_lists_what_needs_a_person(
    browser: httpx.AsyncClient, database: AsyncConnection
) -> None:
    await told(database, "done", RunFinished(answer="Yes"))
    stopped = await told(database, "stopped", RunStopped(reason="Too long"))
    await told(database, "asks", *ASKS)
    questions = (await browser.get("/questions")).json()
    assert [each["task"] for each in questions["waiting"]] == ["asks", "stopped"]
    assert questions["answered"] == []

    await browser.post(f"/runs/{stopped}/cancel")
    await browser.post(f"/runs/{await told(database, 'ready')}/cancel")  # nobody was asked here
    run_id = questions["waiting"][0]["run_id"]
    await decide(browser, run_id, decision="refuse", action_id="a1")

    questions = (await browser.get("/questions")).json()
    assert questions["waiting"] == []
    refused, cancelled = questions["answered"]
    assert (refused["task"], refused["decision"], refused["by"]) == (
        "asks",
        "refused",
        "this computer",
    )
    assert refused["action"]["arguments"] == REFUND.arguments
    assert refused["answered_at"] > refused["asked_at"]
    assert (cancelled["decision"], cancelled["action"]) == ("cancel", None)


async def test_lists_the_shared_budgets(
    browser: httpx.AsyncClient, database: AsyncConnection
) -> None:
    await budgets.share(database, "refunds", usd("1000"))
    await begin(database)  # and not the ones of a single run
    assert (await browser.get("/budgets")).json() == [
        {"name": "refunds", "shared": True, "most": 1_000_000_000, "held": 0, "spent": 0}
    ]
