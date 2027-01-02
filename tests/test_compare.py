"""The comparison's own parts. The whole thing runs on each push, in a job of its own."""

import os
import signal
import sys
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import get_args

import httpx
import pytest
from typer import Typer
from typer.testing import CliRunner

from compare import crash, plain_loop, shop
from compare.crash import ENGINES, TROUBLE, Moment, Result, Scene, in_words, main, save, table
from compare.lane import Lane, open_lane, wait_until
from compare.shop import Task
from crashlab.machine import machine
from examples.services.emails import Emails
from tests.helpers import running


def result(engine: str = "Latch", times: int = 1, asked: bool = False) -> Result:
    return Result(engine, "the reply got lost", "email", 2000, times, asked)


def test_a_box_says_how_often_it_happened() -> None:
    assert in_words([result(), result()]) == "once"
    assert in_words([result(times=0), result(times=0)]) == "never"
    assert in_words([result(times=3)]) == "3 times"
    assert in_words([result(times=2), result(), result(times=2)]) == "once in 1, twice in 2"


def test_a_box_says_if_a_person_was_asked() -> None:
    asked = result(asked=True)
    assert in_words([asked, asked]) == "once, and a person was asked"
    assert in_words([asked, result(), asked]) == "once, and a person was asked in 2"


def test_each_result_is_in_its_own_box() -> None:
    results = [
        Result(engine, moment, task, order=2000, times=len(moment + task + engine), asked=False)
        for moment in TROUBLE
        for task in get_args(Task)
        for engine in ENGINES
    ]
    rows = [line.strip("| ").split(" | ") for line in table(results).splitlines()]
    assert rows[0] == ["The worker dies, and", "Action", *ENGINES]
    assert len(rows[2:]) == 9
    for moment, task, *boxes in rows[2:]:
        assert boxes == [f"{len(moment + task + engine)} times" for engine in ENGINES]


@pytest.mark.parametrize(("latch", "other", "exit_code"), [(1, 2, 0), (2, 1, 1), (0, 1, 1)])
def test_only_a_mistake_of_latch_is_a_failure(
    monkeypatch: pytest.MonkeyPatch, latch: int, other: int, exit_code: int
) -> None:
    """The others may do something twice. That's what we want to find out."""
    results = [result("Plain loop", other), result("Latch", latch)]

    def crash_all(runs: int, one_more: object) -> list[Result]:
        return results

    monkeypatch.setattr(crash, "crash_all", crash_all)
    monkeypatch.setattr(crash, "LIBRARIES", ("latch",))  # the others may not be installed
    app = Typer()
    app.command()(main)
    assert CliRunner().invoke(app, ["--runs", "1"]).exit_code == exit_code


def test_the_results_are_saved_for_everyone(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(crash, "FOLDER", tmp_path)
    save([result("DBOS", times=2), result(asked=True)], "The table")
    assert (tmp_path / "results.md").read_text() == "The table"
    assert (tmp_path / "results.csv").read_text().splitlines() == [
        "engine,moment,task,order,times,asked",
        "DBOS,the reply got lost,email,2000,2,False",
        "Latch,the reply got lost,email,2000,1,True",
    ]


def test_it_says_on_which_computer() -> None:
    name, processors, *_ = machine().split(", ")
    assert len(name) > 2
    assert processors == f"{os.cpu_count()} processors"


def test_a_lost_request_never_arrives() -> None:
    with running(Emails(port=0)) as emails, ThreadPoolExecutor() as threads:
        emails.post("/lose-next-request")
        emails.post("/lose-next-request")
        email = {"order": 1042, "text": "Hi"}
        address = f"{emails.base_url}/emails"
        lost = [threads.submit(httpx.post, address, json=email, timeout=0.5) for _ in range(2)]
        wait_until(lambda: emails.get("/on-their-way").json() == 2)
        for each in lost:
            assert isinstance(each.exception(), httpx.ReadTimeout)
        wait_until(lambda: emails.get("/on-their-way").json() == 0)
        assert emails.get("/").json() == []
        assert emails.post("/emails", json=email).json()["id"] == "e1"


def test_a_late_request_is_on_its_way_until_it_arrives(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Emails, "delay", 0.5)
    with running(Emails(port=0)) as emails, ThreadPoolExecutor() as threads:
        emails.post("/delay-next-request")
        late = threads.submit(emails.post, "/emails", json={"order": 1042, "text": "Hi"})
        wait_until(lambda: emails.get("/on-their-way").json() == 1)
        assert emails.get("/").json() == []
        assert late.result().json()["id"] == "e1"
        assert emails.get("/on-their-way").json() == 0


def test_the_plain_loop_keeps_its_key_while_it_tries(monkeypatch: pytest.MonkeyPatch) -> None:
    """Like Stripe's own library. But each new call has a new key."""
    keys: list[str] = []

    def refund(key: str, order: int) -> str:
        keys.append(key)
        if len(keys) % 3:
            raise httpx.ReadTimeout("Nobody answers")
        return "r1"

    monkeypatch.setattr(plain_loop, "PAUSES", (0, 0))
    monkeypatch.setattr(shop, "refund", refund)
    plain_loop.main("refund", 1042)
    plain_loop.main("refund", 1042)
    first, second = keys[:3], keys[3:]
    assert len(set(first)) == len(set(second)) == 1
    assert first != second


def test_the_plain_loop_gives_up_in_the_end(monkeypatch: pytest.MonkeyPatch) -> None:
    def refund(key: str, order: int) -> str:
        raise httpx.ReadTimeout("Nobody answers")

    monkeypatch.setattr(plain_loop, "PAUSES", (0, 0))
    monkeypatch.setattr(shop, "refund", refund)
    with pytest.raises(httpx.ReadTimeout):
        plain_loop.main("refund", 1042)


@pytest.fixture
def lane() -> Iterator[Lane]:
    with open_lane() as lane:
        yield lane


@pytest.mark.parametrize(
    ("moment", "asked"), [("the request got lost", True), ("the reply got lost", True)]
)
def test_latch_sends_one_email_whatever_happened(lane: Lane, moment: Moment, asked: bool) -> None:
    for order in (2000, 2001):
        scene = Scene(lane, moment, "email", order)
        assert ENGINES["Latch"](scene) == asked
        assert scene.times() == 1
    killed = [p for p in lane.running if p.returncode == -signal.SIGKILL]
    assert len(killed) >= 2  # really with `kill -9`, so that no clean-up code runs


@pytest.mark.parametrize(("engine", "library"), [("LangGraph", "langgraph"), ("DBOS", "dbos")])
def test_the_others_are_built_well(lane: Lane, engine: str, library: str) -> None:
    """Otherwise the table would blame them for our mistake.

    With a key, or if the service is asked first, they don't do anything twice either.
    """
    pytest.importorskip(library)
    tasks: list[Task] = ["refund", "parcel", "refund"]
    for order, task in enumerate(tasks, start=2000):
        scene = Scene(lane, "the reply got lost", task, order)
        ENGINES[engine](scene)
        assert scene.times() == 1, task


def test_an_agent_that_stops_too_early_is_an_error(lane: Lane) -> None:
    """Otherwise we would wait for its crash forever."""
    scene = Scene(lane, "the reply got lost", "email", 2000)
    with pytest.raises(RuntimeError, match="before the crash:\nI give up"):
        scene.crash([sys.executable, "-c", "print('I give up')"])
