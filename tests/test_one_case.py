"""One case in the crash lab, from its recipe to what everybody says about it."""

import random
from collections.abc import AsyncIterator
from dataclasses import replace
from time import monotonic

import pytest
from psycopg import AsyncConnection
from pydantic import ValidationError

from crashlab.case import AMOUNT, QUESTION, Case, Play, Story, prepare
from crashlab.clock import NOON, Time
from crashlab.services import Fate, Service, Silence
from crashlab.trouble import Trouble
from latch.core.events import ActionSent, ActionSettled, ActionUnsure, RunFinished, RunWaiting
from latch.core.money import usd
from latch.core.settle import Kind
from tests.helpers import another

KINDS: list[Kind] = ["read", "local", "keyed", "lookup", "blind"]


@pytest.fixture
async def workers(database: AsyncConnection) -> AsyncIterator[tuple[AsyncConnection, ...]]:
    await prepare(database)
    async with await another(database) as second:
        yield database, second


async def play(case: Case, workers: tuple[AsyncConnection, ...]) -> Story:
    story = await Play(case, *workers).play()
    assert story.errors == []
    return story


def place(story: Story, name: str, time: int = 1) -> int:
    """The number of this place, the first time that the worker passed it, or a later time."""
    return [number for number, each in enumerate(story.places, start=1) if each == name][time - 1]


@pytest.mark.parametrize("kind", KINDS)
async def test_without_any_trouble(workers: tuple[AsyncConnection, ...], kind: Kind) -> None:
    story = await play(Case(kind), workers)
    assert len(story.places) == (26 if kind == "local" else 29)
    assert story.events[-1] == RunFinished(answer="Done")
    assert not any(isinstance(event, ActionUnsure) for event in story.events)
    paid = [payment.amount for payment in story.record]
    assert paid == ([] if kind in ("read", "local") else [usd(AMOUNT)])
    assert story.bill == [QUESTION, QUESTION]


@pytest.mark.parametrize("fate", ["request lost", "reply lost", "late"])
async def test_no_reply(workers: tuple[AsyncConnection, ...], fate: Fate) -> None:
    for kind in ("keyed", "lookup"):
        story = await play(Case(kind, fate), workers)
        assert story.events[-1] == RunFinished(answer="Done")
        assert [e.reason for e in story.events if isinstance(e, ActionUnsure)] == [
            "Silence('No reply')"
        ]
        assert len(story.record) == 1

    story = await play(Case("blind", fate), workers)
    assert isinstance(story.events[-1], RunWaiting)  # only a person can find out
    assert len(story.record) == (fate != "request lost")


async def test_dies_while_sending(workers: tuple[AsyncConnection, ...]) -> None:
    normal = await play(Case("keyed"), workers)
    for name in ("before sending", "after sending"):
        story = await play(Case("keyed", crashes=(place(normal, name),)), workers)
        assert story.events[-1] == RunFinished(answer="Done")
        assert [e.reason for e in story.events if isinstance(e, ActionUnsure)] == [
            "It was sent, but no result was saved"
        ]
        assert len(story.record) == 1


async def test_dies_twice(workers: tuple[AsyncConnection, ...]) -> None:
    first = place(await play(Case("keyed"), workers), "after sending")
    once = await play(Case("keyed", crashes=(first,)), workers)
    second = place(once, "after sending", time=2)
    story = await play(Case("keyed", crashes=(first, second)), workers)
    assert sum(isinstance(event, ActionUnsure) for event in story.events) == 2
    assert story.events[-1] == RunFinished(answer="Done")
    assert len(story.record) == 1


async def test_undoes_what_a_local_tool_wrote(workers: tuple[AsyncConnection, ...]) -> None:
    normal = await play(Case("local"), workers)
    inside = place(normal, "in the transaction, after writing")
    await workers[0].execute("TRUNCATE lab_payments")
    await play(Case("local", crashes=(inside,)), workers)
    cursor = await workers[0].execute("SELECT count(*) FROM lab_payments")
    assert await cursor.fetchone() == (1,)


async def test_a_frozen_worker_wakes_up(workers: tuple[AsyncConnection, ...]) -> None:
    normal = await play(Case("keyed"), workers)
    frozen = place(normal, "before saving action_settled", time=2)  # the payment is done
    story = await play(Case("keyed", freeze=frozen), workers)
    assert story.events[-1] == RunFinished(answer="Done")
    assert len(story.record) == 1
    # The second worker has done everything. So the first one can't save the result when it wakes
    # up, and not even the error that it gets for that.
    assert story.places == [*normal.places[:frozen], "before saving try_failed"]
    assert sum(isinstance(event, ActionSettled) for event in story.events) == 3
    assert sum(isinstance(event, ActionSent) for event in story.events) == 4


async def test_the_heartbeat_freezes_too(workers: tuple[AsyncConnection, ...]) -> None:
    """Otherwise it would keep the lease, and nobody could ever take over."""
    for kind in KINDS:
        normal = await play(Case(kind), workers)
        story = await play(
            Case(kind, freeze=place(normal, "after saving action_planned", time=2)), workers
        )
        assert len(story.places) == place(normal, "after saving action_planned", time=2) + 1
        assert [event.type for event in story.events] == [event.type for event in normal.events]


async def test_the_same_recipe_gives_the_same_story(workers: tuple[AsyncConnection, ...]) -> None:
    case = Case("lookup", "late", crashes=(5, 20))
    one, two = await play(case, workers), await play(case, workers)
    assert one.record[0].key != two.record[0].key  # it contains the run's id, and that's random
    for story in (one, two):
        assert len(story.record) == 1
    same = [replace(story, record=[payment.at for payment in story.record]) for story in (one, two)]
    assert same[0] == same[1]


async def test_chance_is_the_same_each_time(workers: tuple[AsyncConnection, ...]) -> None:
    """The pauses between two tries have some chance in them."""
    next_numbers: list[float] = []
    for fate in ("late", "late", "reply lost"):
        await play(Case("keyed", fate), workers)
        next_numbers.append(random.random())
    assert next_numbers[0] == next_numbers[1] != next_numbers[2]


async def test_the_record_only_knows_the_past() -> None:
    time = Time()
    service = Service(time, Trouble(), fate="late", knows_keys=True)
    with pytest.raises(Silence):
        await service.pay("a", usd("8"))
    assert service.record() == []
    await service.pay("a", usd("8"))  # the second request overtakes the first one
    assert [payment.at for payment in service.record()] == [NOON]
    time.pass_by(30)
    assert [payment.at for payment in service.record()] == [NOON]  # the same key again
    await service.pay("b", usd("8"))
    assert [payment.key for payment in service.record()] == ["a", "b"]


@pytest.mark.tables_by_hand
async def test_tells_which_errors_could_not_be_saved(workers: tuple[AsyncConnection, ...]) -> None:
    play = Play(Case("read", freeze=4), *workers)

    async def break_the_log() -> None:
        await workers[1].execute("""UPDATE events SET data = '{"type": "nonsense"}'""")

    play.trouble.others_go_on = break_the_log
    with pytest.raises(ValidationError):
        await play.play()
    assert play.errors


async def test_waiting_takes_no_time(workers: tuple[AsyncConnection, ...]) -> None:
    started = monotonic()
    play = Play(Case("lookup", "late"), *workers)
    before = play.time.now
    story = await play.play()
    assert (story.record[0].at - before).total_seconds() == 30
    waited = [e for e in story.events if isinstance(e, ActionUnsure)]
    assert waited
    assert monotonic() - started < 5
