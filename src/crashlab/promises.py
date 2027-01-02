"""The five promises and two more checks, as code that says what's broken in a story.

Nobody is simply believed. Latch's log is compared with what the service has written down itself.
"""

from collections.abc import Callable, Iterator
from itertools import pairwise

from crashlab.case import Story, payments_in_the_log
from latch.core.events import ActionSent, PersonDecided, RunCancelled
from latch.core.fingerprint import fingerprint
from latch.core.money import in_dollars
from latch.core.rebuild import Tables
from latch.core.state import fold


def no_silent_repeats(story: Story) -> Iterator[str]:
    """An action takes effect once at most."""
    asked = len(payments_in_the_log(story.events))
    if len(story.record) > asked:
        yield f"The service paid {len(story.record)} times, for {asked} action(s)"


def no_silent_losses(story: Story) -> Iterator[str]:
    """Each run comes to an end, and the log is right about what happened."""
    state = fold(story.events)
    # In the lab there's a person, and they help every run that waits.
    if state.status not in ("done", "cancelled"):
        yield f"The run never came to an end, it's {state.status}"
    for error in story.errors:
        yield f"Latch couldn't save what went wrong: {error!r}"
    if story.case.kind == "read":  # the service only writes down payments
        return
    asked, paid = payments_in_the_log(story.events), len(story.record)
    happened = asked.count("happened")
    if happened > paid:
        yield f"The log says that it was paid {happened} times, but the service only did {paid}"
    if happened < min(paid, len(asked)) and "open" not in asked:
        yield "The service has paid, but the log says that it didn't happen"


def one_owner(story: Story) -> Iterator[str]:
    """Only the newest ticket can save anything."""
    for number, (earlier, later) in enumerate(pairwise(story.tickets), start=2):
        if earlier is None or later is None:
            yield "An event has no ticket"
        elif later < earlier:
            yield f"Event {number} was saved with ticket {later}, and the one before with {earlier}"


def never_over_budget(story: Story) -> Iterator[str]:
    """What's spent and what's held are never more than the limit, at no moment."""
    tables = Tables()
    for number, event in enumerate(story.events, start=1):
        tables.add(event)
        for name, book in tables.budgets.items():
            if book.spent + book.held > book.most:
                yield f"After event {number}, more than ${in_dollars(book.most)} of {name} is gone"
    # The log could be wrong too. So look at what really has to be paid.
    bills = {"model": sum(story.bill), "payments": sum(each.amount for each in story.record)}
    for name, bill in bills.items():
        if story.case.kind != "local" and bill > tables.budgets[name].most:
            yield f"The bill for {name} is higher than ${in_dollars(tables.budgets[name].most)}"


def nothing_risky_without_a_yes(story: Story) -> Iterator[str]:
    """What needs a yes is only done if a person said yes to exactly that."""
    approved = [
        event.fingerprint
        for event in story.events
        if isinstance(event, PersonDecided) and event.decision == "approved"
    ]
    for payment in story.record:
        arguments = {"amount": payment.amount}
        if story.tool.needs_yes(arguments) is None:
            continue
        if fingerprint(story.tool.name, arguments) not in approved:
            yield f"Nobody said yes to ${in_dollars(payment.amount)}"


def a_cancel_counts(story: Story) -> Iterator[str]:
    """After it, nothing new is sent. And the run ends, but not before it's clear what was paid."""
    sent: set[str] = set()
    cancelled = False
    for number, event in enumerate(story.events, start=1):
        if isinstance(event, PersonDecided) and event.decision == "cancel":
            cancelled = True
        if isinstance(event, ActionSent):
            if cancelled and event.action_id not in sent:
                yield f"Event {number} sends something new after the cancel"
            sent.add(event.action_id)
        if isinstance(event, RunCancelled) and number < len(story.events):
            yield f"The run was over after event {number}, and then it went on"
    status = fold(story.events).status
    if (status == "cancelled") != cancelled:
        yield f"A person {'cancelled' if cancelled else 'never cancelled'}, and the run is {status}"
    if status == "cancelled" and "open" in payments_in_the_log(story.events):
        yield "The run was cancelled, and the log doesn't say if the payment happened"


def tables_fit(story: Story) -> Iterator[str]:
    """Not one of the five, but it notices what they can't, like money that's held forever."""
    yield from story.differences


PROMISES: dict[str, Callable[[Story], Iterator[str]]] = {
    "1, no silent repeats": no_silent_repeats,
    "2, no silent losses": no_silent_losses,
    "3, one owner": one_owner,
    "4, never over budget": never_over_budget,
    "5, nothing risky without a yes": nothing_risky_without_a_yes,
    "a cancel counts": a_cancel_counts,
    "the tables fit the events": tables_fit,
}


def broken(story: Story) -> dict[str, list[str]]:
    """The promises that don't hold in this story, and why."""
    found = {name: list(check(story)) for name, check in PROMISES.items()}
    return {name: problems for name, problems in found.items() if problems}
