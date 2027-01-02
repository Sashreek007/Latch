"""Each promise has to notice a story that somebody has broken by hand."""

from collections.abc import AsyncIterator
from dataclasses import replace
from typing import Any

import pytest
from psycopg import AsyncConnection

from crashlab.case import Play, Story, prepare
from crashlab.clock import NOON, Time
from crashlab.promises import PROMISES, broken
from crashlab.recipe import FATES, KINDS, Case, Fate
from crashlab.services import Payment, Service, tool_of_kind
from crashlab.trouble import Trouble
from latch.core.events import (
    ActionSent,
    ActionSettled,
    Event,
    PersonDecided,
    RunCancelled,
    RunFinished,
    RunWaiting,
)
from latch.core.fingerprint import fingerprint
from latch.core.money import usd
from latch.core.settle import Kind
from tests.helpers import another

ONE, TWO, THREE, FOUR, FIVE, CANCEL, TABLES = PROMISES


@pytest.fixture
async def workers(database: AsyncConnection) -> AsyncIterator[tuple[AsyncConnection, ...]]:
    await prepare(database)
    async with await another(database) as second:
        yield database, second


@pytest.fixture
async def good(workers: tuple[AsyncConnection, ...]) -> Story:
    """A payment that went well at the second try."""
    story = await Play(Case("keyed", "reply-lost"), *workers).play()
    assert broken(story) == {}
    return story


@pytest.mark.parametrize("fate", FATES)
@pytest.mark.parametrize("kind", KINDS)
async def test_latch_keeps_all_of_them(
    workers: tuple[AsyncConnection, ...], kind: Kind, fate: Fate
) -> None:
    troubled = (Case(kind, fate, crashes=(13,)), Case(kind, fate, freeze=14))
    for case in (Case(kind, fate), *troubled, Case(kind, fate, cancel=14)):
        assert broken(await Play(case, *workers).play()) == {}, case


def test_one_payment_for_one_action(good: Story) -> None:
    twice = replace(good, record=[*good.record, *good.record])
    assert broken(twice) == {ONE: ["The service paid 2 times, for 1 action(s)"]}
    often = replace(good, record=3 * [*good.record])
    assert broken(often)[FOUR] == ["The bill for payments is higher than $20.00"]


def settled_as(story: Story, **change: Any) -> Story:
    """The same story, but the log says something else about the payment."""
    events = [
        event.model_copy(update=change)
        if isinstance(event, ActionSettled) and event.action_id == "a2"
        else event
        for event in story.events
    ]
    return replace(story, events=events)


def test_the_log_is_right_about_what_happened(good: Story) -> None:
    assert broken(replace(good, record=[])) == {
        TWO: ["The log says that it was paid 1 times, but the service only did 0"]
    }
    for outcome in ("did_not_happen", "refused"):
        assert broken(settled_as(good, outcome=outcome)) == {
            TWO: ["The service has paid, but the log says that it didn't happen"]
        }
    assert broken(replace(settled_as(good, outcome="refused"), record=[])) == {}


def test_each_run_comes_to_an_end(good: Story) -> None:
    assert isinstance(good.events[-1], RunFinished)
    cut = replace(good, events=good.events[:-1])
    assert broken(cut) == {TWO: ["The run never came to an end, it's ready"]}
    waits = replace(good, events=[*good.events[:-1], RunWaiting(reason="Help")])
    assert broken(waits) == {TWO: ["The run never came to an end, it's waiting"]}
    assert broken(replace(good, errors=[ValueError("Bad day")])) == {
        TWO: ["Latch couldn't save what went wrong: ValueError('Bad day')"]
    }


def test_an_old_ticket_is_noticed(good: Story) -> None:
    assert len(good.tickets) == len(good.events)
    last, newest = len(good.events), good.tickets[-2]
    old = [*good.tickets[:-1], 1]
    assert broken(replace(good, tickets=old)) == {
        THREE: [f"Event {last} was saved with ticket 1, and the one before with {newest}"]
    }
    missing = [None, *good.tickets[1:]]
    assert broken(replace(good, tickets=missing)) == {THREE: ["An event has no ticket"]}


def test_the_limit_counts_at_every_moment(good: Story) -> None:
    start = good.events[0]
    less = start.model_copy(update={"budgets": {"model": usd("2"), "payments": usd("7.99")}})
    sent = [number for number, e in enumerate(good.events, 1) if e.type == "action_sent"][1]
    found = broken(replace(good, events=[less, *good.events[1:]]))
    assert list(found) == [FOUR]
    assert found[FOUR][0] == f"After event {sent}, more than $7.99 of payments is gone"
    assert found[FOUR][-1] == "The bill for payments is higher than $7.99"


def test_the_bill_counts_and_not_only_the_log(good: Story) -> None:
    assert sum(good.bill) == usd("0.20")
    assert broken(replace(good, bill=[usd("2")])) == {}
    assert broken(replace(good, bill=[usd("2"), usd("0.01")])) == {
        FOUR: ["The bill for model is higher than $2.00"]
    }


def test_a_yes_is_for_one_amount(good: Story) -> None:
    service = Service(Time(), Trouble())
    for limit, needs_yes in (("8", False), ("7.99", True)):
        asks = replace(good, tool=tool_of_kind("keyed", service, ask_above=usd(limit)))
        expected = {FIVE: ["Nobody said yes to $8.00"]} if needs_yes else {}
        assert broken(asks) == expected

    def decided(decision: Any, amount: str) -> Story:
        exactly = fingerprint("pay", {"amount": usd(amount)})
        event = PersonDecided(decision=decision, action_id="a2", fingerprint=exactly)
        events = [*good.events[:5], event, *good.events[5:]]
        return replace(asks, events=events, tickets=[1] * len(events))

    assert broken(decided("approved", "8")) == {}
    assert list(broken(decided("approved", "7"))) == [FIVE]
    assert list(broken(decided("refused", "8"))) == [FIVE]


def test_after_a_cancel_nothing_new_is_sent(good: Story) -> None:
    wish, end = PersonDecided(decision="cancel"), RunCancelled()
    sent = [n for n, event in enumerate(good.events) if isinstance(event, ActionSent)]

    def told(*events: Event) -> dict[str, list[str]]:
        return broken(replace(good, events=events, tickets=[1] * len(events)))

    first, again, question = sent[1:]  # the payment was sent twice, and then the model was asked
    assert told(*good.events[:again], wish, *good.events[again : question - 1], end) == {}
    late = told(*good.events[:question], wish, *good.events[question:-1], end)
    assert late == {CANCEL: [f"Event {question + 2} sends something new after the cancel"]}
    found = told(*good.events[: first + 1], wish, end)
    assert found == {
        CANCEL: ["The run was cancelled, and the log doesn't say if the payment happened"]
    }


def test_nothing_comes_after_the_end(good: Story) -> None:
    wish, end = PersonDecided(decision="cancel"), RunCancelled()
    paid = next(n for n, event in enumerate(good.events) if event.type == "action_unsure")
    events = [*good.events[:paid], wish, end, *good.events[paid : paid + 3], end]
    found = broken(replace(good, events=events, tickets=[1] * len(events)))
    assert found == {CANCEL: [f"The run was over after event {paid + 2}, and then it went on"]}


def test_only_a_cancelled_run_ends_as_cancelled(good: Story) -> None:
    wish = PersonDecided(decision="cancel")
    tickets = [1] * (len(good.events) + 1)
    ignored = replace(good, events=[*good.events[:-1], wish, good.events[-1]], tickets=tickets)
    assert broken(ignored) == {CANCEL: ["A person cancelled, and the run is done"]}
    nobody = replace(good, events=[*good.events[:-1], RunCancelled()])
    assert broken(nobody) == {CANCEL: ["A person never cancelled, and the run is cancelled"]}


def test_tells_what_latch_check_has_found(good: Story) -> None:
    assert broken(replace(good, differences=["Money is missing"])) == {TABLES: ["Money is missing"]}


@pytest.mark.tables_by_hand
async def test_the_lab_asks_latch_check(workers: tuple[AsyncConnection, ...]) -> None:
    play = Play(Case("keyed", freeze=26), *workers)  # at the very end

    async def lose_an_action() -> None:
        await workers[1].execute("UPDATE actions SET status = 'sent' WHERE action_id = 'a3'")

    play.trouble.others_go_on = lose_an_action
    assert broken(await play.play()) == {
        TABLES: ["Action a3: model, sent in the table, model, settled after the events"]
    }


def test_looking_is_not_paying(good: Story) -> None:
    paid = [Payment(None, usd("8"), NOON)]
    assert broken(replace(good, case=Case("read"), record=[])) == {}
    assert broken(replace(good, case=Case("local"), record=paid)) == {}
