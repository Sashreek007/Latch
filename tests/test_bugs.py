"""Ten planted bugs. Each one breaks the promise that it should, and only while it's there."""

from collections.abc import AsyncIterator

import pytest
from psycopg import AsyncConnection
from typer.testing import CliRunner

from crashlab import cli, every
from crashlab.bugs import BUGS, plant
from crashlab.case import Play, prepare
from crashlab.cli import app
from crashlab.every import Result
from crashlab.promises import PROMISES, broken
from crashlab.recipe import Case, Twist
from crashlab.trouble import Trouble
from latch.core import cancel, steps
from latch.core.settle import Kind
from latch.store import actions, budgets, runs
from latch.worker import loop
from tests.helpers import another

ONE, TWO, THREE, FOUR, FIVE, CANCEL, TABLES = PROMISES


@pytest.fixture
async def workers(database: AsyncConnection) -> AsyncIterator[tuple[AsyncConnection, ...]]:
    await prepare(database)
    async with await another(database) as second:
        yield database, second


async def both(
    case: Case, bug: str, workers: tuple[AsyncConnection, ...]
) -> tuple[dict[str, list[str]], dict[str, list[str]]]:
    """What's broken without the bug, and with it. It's the same case both times."""
    first, second = workers
    healthy = await Play(case, first, second).play()
    return broken(healthy), broken(await Play(case, first, second, bug=bug).play())


@pytest.mark.tables_by_hand
@pytest.mark.parametrize(
    ("bug", "case", "promises"),
    [
        ("B1", Case("keyed", freeze=13), {THREE, TABLES}),  # right after it has paid
        ("B2", Case("keyed", "reply-lost"), {ONE}),
        ("B2", Case("keyed", crashes=(13,)), {ONE}),
        ("B3", Case("blind", "late"), {ONE}),
        ("B4", Case("lookup", "late"), {ONE}),
        ("B5", Case("blind", "reply-lost"), {ONE}),
        ("B9", Case("keyed", twist="twice"), {TWO}),
        ("B8", Case("keyed", twist="changed"), {FIVE}),
        ("B8", Case("blind", twist="changed"), {FIVE}),
        ("B10", Case("keyed", cancel=12), {CANCEL, TABLES}),  # it's sent, and hasn't arrived yet
        ("B10", Case("blind", "reply-lost", cancel=16), {CANCEL}),
    ],
)
async def test_breaks_a_promise(
    workers: tuple[AsyncConnection, ...], bug: str, case: Case, promises: set[str]
) -> None:
    without, found = await both(case, bug, workers)
    assert without == {}
    assert found.keys() == promises
    assert any(promise.startswith(BUGS[bug].noticed) for promise in found)


async def place(
    name: str, case: Case, workers: tuple[AsyncConnection, ...], bug: str | None = None
) -> int:
    first, second = workers
    return (await Play(case, first, second, bug=bug).play()).places.index(name) + 1


async def test_money_has_to_be_tight_for_b6(workers: tuple[AsyncConnection, ...]) -> None:
    """The model was asked, but nobody has heard the answer. It costs money all the same."""
    found: dict[Twist, set[str]] = {}
    for twist in ("plain", "tight"):
        asked = await place("before saving action_settled", Case("keyed", twist=twist), workers)
        case = Case("keyed", twist=twist, crashes=(asked,))
        without, with_bug = await both(case, "B6", workers)
        assert without == {}
        found[twist] = {*with_bug}
    assert found == {"plain": set(), "tight": {FOUR}}


@pytest.mark.tables_by_hand
@pytest.mark.parametrize("kind", ["keyed", "lookup", "blind"])
async def test_only_latch_check_notices_b7(
    workers: tuple[AsyncConnection, ...], kind: Kind
) -> None:
    """The money stays held forever. That's never too much, so it breaks no promise."""
    between = await place("between the result and the money", Case(kind), workers, "B7")
    first, second = workers
    story = await Play(Case(kind, crashes=(between,)), first, second, bug="B7").play()
    assert broken(story).keys() == {TABLES}
    assert any("$0.10 held" in problem for problem in broken(story)[TABLES])


async def test_a_bug_alone_does_nothing(workers: tuple[AsyncConnection, ...]) -> None:
    """Without trouble, nobody would notice most of them. That's why they're dangerous."""
    first, second = workers
    for bug in BUGS:
        assert broken(await Play(Case("keyed"), first, second, bug=bug).play()) == {}, bug


def test_each_promise_has_a_bug_that_breaks_it() -> None:
    """Otherwise nobody knows if its check can find anything."""
    first_words = {word for bug in BUGS.values() for word in bug.noticed}
    assert all(any(name.startswith(word) for word in first_words) for name in PROMISES)


@pytest.mark.parametrize("bug", BUGS)
def test_latch_is_healthy_again_afterwards(bug: str) -> None:
    def parts() -> list[dict[str, object]]:
        return [dict(vars(module)) for module in (loop, runs, budgets, actions, steps, cancel)]

    before = parts()
    with pytest.raises(ZeroDivisionError), plant(bug, Trouble()):
        assert parts() != before or bug == "B7"  # that one only changes more during a save
        raise ZeroDivisionError
    assert parts() == before


def test_healthy_and_broken_cases_in_one_queue(monkeypatch: pytest.MonkeyPatch) -> None:
    def one_group(kinds: object) -> list[Case]:
        return [Case("local")]

    monkeypatch.setattr(every, "calm_cases", one_group)
    done: list[int] = []
    found = every.play_all(["local"], True, lambda: done.append(1), [None, "B1"])
    assert len(done) == 2
    assert [result.case for result in found[None]] == [result.case for result in found["B1"]]
    assert not any(result.broken for result in found[None])
    assert any(THREE in result.broken for result in found["B1"])


def test_the_command_says_which_bug_nobody_noticed(monkeypatch: pytest.MonkeyPatch) -> None:
    def play_all(*arguments: object) -> dict[str, list[Result]]:
        found: dict[str, list[Result]] = {}
        for bug in BUGS:
            promise = next(name for name in PROMISES if name.startswith(BUGS[bug].noticed))
            broken = {ONE if bug in missed else promise: ["Because"]}
            found[bug] = [Result(Case("keyed", crashes=(3,)), 1, broken, known_gap=False)]
        return found

    monkeypatch.setattr(cli, "play_all", play_all)
    missed: list[str] = []
    outcome = CliRunner().invoke(app, ["bugs"])
    assert outcome.exit_code == 0
    assert outcome.output.count("1 of 1 cases broken") == 10
    assert outcome.output.endswith("All 10 bugs are noticed.\n")
    missed += ["B6", "B8"]  # their own promise isn't broken, only another one
    outcome = CliRunner().invoke(app, ["bugs"])
    assert outcome.exit_code == 1
    assert outcome.output.endswith("Not noticed: B6, B8\n")


def test_one_case_with_and_without_a_bug() -> None:
    def tell(*more: str) -> tuple[int, str]:
        command = ["run", "--case", "keyed/reply-lost/plain", *more]
        outcome = CliRunner().invoke(app, command)
        return outcome.exit_code, outcome.output

    code, output = tell()
    assert (code, "All promises kept." in output) == (0, True)
    code, output = tell("--bug", "B2")
    assert (code, output.count("the service pays $8.00")) == (1, 2)
    assert output.startswith("With B2: Latch makes a new key for each try.\n")
    assert "Broken: 1, no silent repeats\n  The service paid 2 times, for 1 action(s)" in output
