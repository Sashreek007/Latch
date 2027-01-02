"""One case in the crash lab, from its recipe to what everybody says about it."""

import random
from collections.abc import AsyncIterator
from dataclasses import replace
from time import monotonic

import pytest
from psycopg import AsyncConnection
from pydantic import ValidationError

from crashlab.case import AMOUNT, QUESTION, Play, Story, prepare
from crashlab.clock import NOON, Time
from crashlab.promises import broken
from crashlab.recipe import KINDS, Case, Fate
from crashlab.services import Service, Silence
from crashlab.trouble import Trouble
from latch.core.events import (
    ActionSent,
    ActionSettled,
    ActionUnsure,
    PersonDecided,
    RunFinished,
    RunWaiting,
)
from latch.core.money import usd
from latch.core.settle import Kind
from tests.helpers import another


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
    assert len(story.places) == (23 if kind == "local" else 26)
    assert story.events[-1] == RunFinished(answer="Done")
    assert not any(isinstance(event, ActionUnsure) for event in story.events)
    paid = [payment.amount for payment in story.record]
    assert paid == ([] if kind == "read" else [usd(AMOUNT)])
    assert story.bill == [QUESTION, QUESTION]


@pytest.mark.parametrize("fate", ["request-lost", "reply-lost", "late"])
async def test_no_reply(workers: tuple[AsyncConnection, ...], fate: Fate) -> None:
    for kind in ("keyed", "lookup"):
        story = await play(Case(kind, fate), workers)
        assert story.events[-1] == RunFinished(answer="Done")
        assert [e.reason for e in story.events if isinstance(e, ActionUnsure)] == [
            "Silence('No reply')"
        ]
        assert len(story.record) == 1

    story = await play(Case("blind", fate), workers)
    assert any(isinstance(event, RunWaiting) for event in story.events)
    paid = fate != "request-lost"
    found_out = PersonDecided(decision="happened" if paid else "did_not_happen", action_id="a2")
    assert found_out in story.events  # only a person can do that
    assert len(story.record) == paid
    assert story.events[-1] == RunFinished(answer="Done")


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
    story = await play(Case("local", crashes=(inside,)), workers)
    assert len(story.record) == 1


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
        planned = place(normal, "after saving action_planned", time=2)
        story = await play(Case(kind, freeze=planned), workers)
        # When it wakes up, it can't save anything. A local tool isn't even called.
        refused = [] if kind == "local" else ["before saving action_sent"]
        assert story.places[planned:] == [*refused, "before saving try_failed"]
        assert [event.type for event in story.events] == [event.type for event in normal.events]


async def test_the_same_recipe_gives_the_same_story(workers: tuple[AsyncConnection, ...]) -> None:
    case = Case("lookup", "late", crashes=(5, 20))
    one, two = await play(case, workers), await play(case, workers)
    assert one.record[0].key != two.record[0].key  # it contains the run's id, and that's random
    for story in (one, two):
        assert len(story.record) == 1
    at = [[payment.at for payment in story.record] for story in (one, two)]
    assert at[0] == at[1]
    assert replace(one, tool=two.tool, record=two.record) == two


async def approval(case: Case, workers: tuple[AsyncConnection, ...]) -> list[str]:
    """What happened to the payment that needs a yes, in a few words."""
    story = await play(case, workers)
    assert story.events[-1] == RunFinished(answer="Done")
    assert broken(story) == {}
    return [
        event.decision if isinstance(event, PersonDecided) else event.type
        for event in story.events
        if isinstance(event, RunWaiting | PersonDecided)
        or (isinstance(event, ActionSent | ActionSettled) and event.action_id == "a2")
    ]


@pytest.mark.parametrize("kind", ["local", "keyed", "lookup", "blind"])
async def test_a_person_says_yes(workers: tuple[AsyncConnection, ...], kind: Kind) -> None:
    done = ["action_settled"] if kind == "local" else ["action_sent", "action_settled"]
    waits = ["run_waiting", "approved"]
    assert await approval(Case(kind, twist="asks"), workers) == [*waits, *done]
    assert await approval(Case(kind, twist="changed"), workers) == [
        *waits,
        *("run_waiting", "refused", "action_settled"),  # $9 isn't what they said yes to
    ]


@pytest.mark.parametrize("kind", ["keyed", "lookup", "blind"])
async def test_the_first_request_gets_a_clear_no(
    workers: tuple[AsyncConnection, ...], kind: Kind
) -> None:
    endings: list[tuple[Fate, str, str]] = [
        ("refused", "refused", "No"),
        ("not-sent", "did_not_happen", "No connection"),
    ]
    for fate, outcome, result in endings:
        story = await play(Case(kind, fate), workers)
        [pay] = [e for e in story.events if isinstance(e, ActionSettled) and e.action_id == "a2"]
        assert (pay.outcome, pay.result) == (outcome, result)
        assert story.record == []
        assert broken(story) == {}


@pytest.mark.parametrize("keeps_a_no", [True, False])
async def test_a_service_has_to_keep_its_no(
    workers: tuple[AsyncConnection, ...], keeps_a_no: bool
) -> None:
    """A worker freezes before it sends. Another one sends, and gets a no. Then the first wakes up.

    If the service has forgotten its no, it pays. Latch can't prevent that, so its contract for
    keyed tools says that the service has to keep it.
    """
    calm = Case("keyed", "refused")
    frozen = place(await play(calm, workers), "before sending")
    last = Play(replace(calm, freeze=frozen), *workers)
    last.service.keeps_a_no = keeps_a_no
    story = await last.play()
    assert len(story.record) == (not keeps_a_no)
    assert broken(story).keys() == (set() if keeps_a_no else {"2, no silent losses"})


@pytest.mark.parametrize("kind", ["local", "keyed", "lookup", "blind"])
async def test_the_model_can_pay_twice(workers: tuple[AsyncConnection, ...], kind: Kind) -> None:
    fates: list[Fate] = ["ok"] if kind == "local" else ["ok", "reply-lost", "request-lost"]
    for fate in fates:
        story = await play(Case(kind, fate, "twice"), workers)
        assert len(story.record) == (1 if (kind, fate) == ("blind", "request-lost") else 2)
        assert broken(story) == {}


async def test_a_person_looks_for_the_second_payment(workers: tuple[AsyncConnection, ...]) -> None:
    """The first one is in the service's record, but that says nothing about the second one."""
    calm = Case("blind", twist="twice")
    second = place(await play(calm, workers), "before sending", time=2)
    story = await play(replace(calm, crashes=(second,)), workers)
    assert len(story.record) == 1
    assert PersonDecided(decision="did_not_happen", action_id="a4") in story.events
    assert broken(story) == {}


async def test_a_crash_can_use_up_the_money(workers: tuple[AsyncConnection, ...]) -> None:
    asked = place(await play(Case("keyed", twist="tight"), workers), "before saving action_settled")
    story = await play(Case("keyed", twist="tight", crashes=(asked,)), workers)
    assert story.bill == 3 * [QUESTION]  # nobody has heard the first answer
    more = PersonDecided(decision="go_on", budget="model", added=QUESTION)
    assert [e for e in story.events if isinstance(e, PersonDecided)] == [more]
    assert broken(story) == {}


async def test_chance_is_the_same_each_time(workers: tuple[AsyncConnection, ...]) -> None:
    """The pauses between two tries have some chance in them."""
    next_numbers: list[float] = []
    for fate in ("late", "late", "reply-lost"):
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
    play = Play(Case("read", freeze=3), *workers)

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
