"""All small cases: which ones there are, which one is the known gap, and the table."""

from collections.abc import Sequence
from dataclasses import replace
from types import SimpleNamespace
from typing import Any, cast

import pytest
from psycopg import AsyncConnection
from typer.testing import CliRunner

from crashlab import cli, every
from crashlab.case import Story, prepare
from crashlab.cli import app, is_wrong, table
from crashlab.every import Result, calm_cases, judge, play_one, two_workers, with_trouble
from crashlab.promises import PROMISES
from crashlab.recipe import FATES, KINDS, TWISTS, Case, from_name
from latch.store.database import LOCAL

ONE, TWO, THREE, FOUR, FIVE, CANCEL, TABLES = PROMISES
CALM = list(calm_cases())


def test_a_name_says_everything() -> None:
    troubled = [
        Case("keyed", "reply-lost", crashes=(3,)),
        Case("keyed", "reply-lost", crashes=(3, 14)),
        Case("keyed", "reply-lost", freeze=3),
        Case("keyed", "reply-lost", "tight", (3,)),
        Case("keyed", "reply-lost", cancel=3),
        Case("keyed", "reply-lost", crashes=(14,), cancel=3),
        Case("keyed", "reply-lost", cancel=3, freeze=14),
    ]
    assert str(troubled[1]) == "keyed/reply-lost/plain/crash3/crash14"
    assert str(troubled[2]) == "keyed/reply-lost/plain/freeze3"
    assert str(troubled[5]) == "keyed/reply-lost/plain/crash14/cancel3"
    assert str(troubled[6]) == "keyed/reply-lost/plain/cancel3/freeze14"
    cases = [*CALM, *troubled]
    assert len({str(case) for case in cases}) == len(cases)
    assert [from_name(str(case)) for case in cases] == cases


@pytest.mark.parametrize(
    "name", ["", "7", "keyed", "keyed/ok", "keyed/ok/plain/", "keyed/ok/plain/crash", "a/b/c"]
)
def test_other_names_are_wrong(name: str) -> None:
    with pytest.raises(ValueError, match="isn't a case|validation errors"):
        from_name(name)


def test_every_combination_that_is_possible() -> None:
    assert len(set(CALM)) == len(CALM) == 113
    missing = {(k, f, t) for k in KINDS for f in FATES for t in TWISTS}
    missing -= {(case.kind, case.fate, case.twist) for case in CALM}
    assert missing == {
        *(("local", fate, twist) for fate in FATES[1:] for twist in TWISTS),
        *(("read", fate, twist) for fate in FATES for twist in ("asks", "changed")),
    }
    assert {case.kind for case in calm_cases(["blind", "read"])} == {"blind", "read"}
    assert all(case == Case(case.kind, case.fate, case.twist) for case in CALM)


class ShortPlay:
    """Plays nothing. It has three places, and one more after each crash."""

    def __init__(self, case: Case, *connections: AsyncConnection, bug: str) -> None:
        assert bug == "B7"
        self.case = case

    async def play(self) -> Any:
        places = range(3 + len(self.case.crashes))
        return SimpleNamespace(case=self.case, places=places)


async def troubles(calm: Case, quick: bool) -> list[str]:
    nowhere = cast("tuple[AsyncConnection, AsyncConnection]", (None, None))
    cases = [story.case async for story in with_trouble(calm, nowhere, quick, "B7")]
    return [str(case).removeprefix(str(calm)) for case in cases]


async def test_trouble_at_every_place(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(every, "Play", ShortPlay)
    one = ["/crash1", "/crash2", "/crash3"]
    two = ["/crash1/crash2", "/crash1/crash3", "/crash1/crash4"]
    two += ["/crash2/crash3", "/crash2/crash4", "/crash3/crash4"]
    freezes = ["/freeze1", "/freeze2", "/freeze3"]
    cancels = ["/cancel1", "/cancel2", "/cancel3"]
    both = ["/crash1/cancel2", "/crash1/cancel3", "/crash1/cancel4"]  # first the crash
    both += ["/crash2/cancel3", "/crash2/cancel4", "/crash3/cancel4"]
    both += ["/crash1/cancel1", "/crash2/cancel1", "/crash3/cancel1"]  # first the cancel
    both += ["/crash2/cancel2", "/crash3/cancel2", "/crash3/cancel3"]
    both += ["/cancel1/freeze1", "/cancel1/freeze2", "/cancel1/freeze3"]
    both += ["/cancel2/freeze2", "/cancel2/freeze3", "/cancel3/freeze3"]

    plain, asks = Case("keyed"), Case("keyed", twist="asks")
    single = ["", *one, *freezes]
    assert sorted(await troubles(asks, quick=True)) == sorted(single)
    assert sorted(await troubles(asks, quick=False)) == sorted([*single, *cancels])
    assert sorted(await troubles(plain, quick=True)) == sorted([*single, *cancels])
    everything = [*single, *cancels, *two, *both]
    assert sorted(await troubles(plain, quick=False)) == sorted(everything)


async def test_the_known_gap() -> None:
    async with two_workers() as connections:
        for kind in ("lookup", "blind", "keyed"):
            calm = Case(kind)
            places = (await every.Play(calm, *connections).play()).places
            last = places.index("before sending") + 1
            results = [
                judge(await every.Play(replace(calm, freeze=place), *connections).play())
                for place in (last - 1, last)
            ]
            gap = kind != "keyed"
            assert [result.known_gap for result in results] == [False, gap]
            assert [bool(result.broken) for result in results] == [False, gap]
            assert not any(is_wrong(result) for result in results)
            # One place earlier, Latch sees that too much time has passed, and sends nothing.
            paid = {"keyed": [1, 1], "lookup": [1, 2], "blind": [0, 1]}
            assert [result.paid for result in results] == paid[kind]


def result(case: Case, *promises: str, paid: int = 1, known_gap: bool = False) -> Result:
    return Result(case, paid, {promise: ["Because", "And"] for promise in promises}, known_gap)


def test_the_gap_is_no_excuse_for_anything_else() -> None:
    case = Case("lookup", freeze=14)
    assert not is_wrong(result(case))
    assert is_wrong(result(case, ONE))
    assert not is_wrong(result(case, ONE, TWO, FOUR, known_gap=True))
    for other in (THREE, FIVE, TABLES):
        assert is_wrong(result(case, ONE, other, known_gap=True))


def words(lines: Sequence[str]) -> list[list[str]]:
    return [line.split() for line in lines]


def test_the_table() -> None:
    results = [
        result(Case("read"), paid=0),
        result(Case("lookup")),
        result(Case("lookup", freeze=14), ONE, known_gap=True, paid=2),
        result(Case("lookup", crashes=(7,)), ONE, FOUR, paid=3),
        *(1200 * [result(Case("lookup", twist="tight"))]),
    ]
    lines = list(table(results))
    assert lines[5].startswith('\nIn the rows called "twice"')
    assert lines[6] == "\nLeft out:"
    assert [line.split(",")[0] for line in lines[7:10]] == [
        "  local",
        "  read",
        "  two troubles at once",
    ]
    assert words([*lines[:5], *lines[10:]]) == [
        ["cases", "kept", "gap", "broken", "paid:", "never", "once", "twice"],
        ["read", "plain", "1", "1", "0", "0", "1", "0", "0"],
        ["lookup", "plain", "3", "1", "1", "1", "0", "1", "2"],
        ["lookup", "tight", "1,200", "1,200", "0", "0", "0", "1,200", "0"],
        ["all", "1,204", "1,202", "1", "1", "1", "1,201", "2"],
        ["lookup/ok/plain/crash7"],
        ["1,", "no", "silent", "repeats:", "Because"],
        ["4,", "never", "over", "budget:", "Because"],
        ["1", "broken:"],
        ["1", "1,", "no", "silent", "repeats"],
        ["1", "4,", "never", "over", "budget"],
        "To see one: latch-lab run --case lookup/ok/plain/crash7".split(),
    ]
    assert list(table(results, "B3"))[-1] == lines[-1] + " --bug B3"


def test_the_table_says_how_the_cancelled_runs_ended() -> None:
    cancelled = [Result(Case("keyed", cancel=5), paid, {}, False, True) for paid in (0, 0, 1)]
    too_late = Result(Case("keyed", cancel=29), 1, {}, False)
    text = "\n".join(table([result(Case("keyed")), *cancelled, too_late]))
    assert "In 4 cases, a person cancels. 3 of these runs end\nas cancelled, and 1 of them" in text
    assert "a person cancels" not in "\n".join(table([result(Case("keyed"))]))


def test_the_table_shows_only_ten_failures() -> None:
    wrong = [result(Case("blind", crashes=(place,)), TWO) for place in range(1, 13)]
    lines = list(table(wrong))
    assert sum(line.strip().startswith("blind/") for line in lines) == 10
    assert lines[-3:-1] == ["\n12 broken:", "        12  2, no silent losses"]


@pytest.mark.parametrize("promises", [(), (ONE,)])
def test_a_broken_promise_is_a_failure(
    monkeypatch: pytest.MonkeyPatch, promises: tuple[str, ...]
) -> None:
    """So the checks on GitHub get red."""
    case = Case("blind", crashes=(14,))
    bad = result(case, *promises)

    def play_all(*arguments: object) -> dict[str | None, list[Result]]:
        return {None: [result(Case("blind")), bad]}

    def judge(story: Story) -> Result:
        return bad

    monkeypatch.setattr(cli, "play_all", play_all)
    monkeypatch.setattr(cli, "judge", judge)
    for command in (["run"], ["run", "--case", str(case)]):
        outcome = CliRunner().invoke(app, command)
        assert outcome.exit_code == len(promises)
        assert ("1, no silent repeats" in outcome.output) == bool(promises)


def test_all_cases_of_one_kind() -> None:
    """Many processes at the same time, and each has a database of its own."""
    outcome = CliRunner().invoke(app, ["run", "--quick", "--kind", "local"])
    assert outcome.exit_code == 0, outcome.output
    rows = {tuple(row[:2]): row[2:] for row in words(outcome.output.splitlines()) if len(row) == 9}
    assert list(rows) == [("local", twist) for twist in TWISTS]
    for (_, twist), [cases, kept, gap, broken, never, once, twice] in rows.items():
        assert int(cases) > 40
        assert (kept, gap, broken) == (cases, "0", "0")
        if twist == "plain":  # some of these are cancelled before they've paid
            assert int(never) > 5 and int(once) > 40 and twice == "0"
            continue
        paid = {"changed": (cases, "0", "0"), "twice": ("0", "0", cases)}
        assert (never, once, twice) == paid.get(twist, ("0", cases, "0"))


def test_tells_one_story() -> None:
    def tell(name: str) -> tuple[int, list[str]]:
        outcome = CliRunner().invoke(app, ["run", "--case", name])
        return outcome.exit_code, outcome.output.splitlines()

    code, lines = tell("keyed/reply-lost/changed/crash2")
    assert (code, lines[-1]) == (0, "All promises kept.")
    happened = [line[15:] for line in lines if line.startswith("12:") and line[10:15] == " " * 5]
    assert happened[:2] == ["saved 2  action_planned  model {}", "THE WORKER DIES"]
    assert "SOMEBODY CHANGES THE AMOUNT TO $9.00" in happened

    code, lines = tell("blind/ok/plain/freeze12")
    assert (code, lines[-1]) == (0, "That's the known gap. Only the service could stop it.")
    assert lines[-3:-2] == ["  The service has paid, but the log says that it didn't happen"]
    for what in ("FREEZES", "WAKES UP", "the service pays $8.00", "a person: "):
        assert sum(what in line for line in lines) >= 1, what

    wrong = "'keyed/ok' isn't a case. They look like keyed/ok/plain/crash14"
    assert tell("keyed/ok") == (1, [wrong])


@pytest.mark.parametrize("name", ["keyed/reply-lost/plain/cancel14", "local/ok/plain/cancel12"])
def test_tells_the_story_of_a_cancel(name: str) -> None:
    """The second one waits for a local tool, so the person has to try it again."""
    outcome = CliRunner().invoke(app, ["run", "--case", name])
    happened = [line[15:] for line in outcome.output.splitlines()]
    assert happened.count("A PERSON CANCELS") == (2 if name.startswith("local") else 1)
    assert ("but the run is busy" in happened) == name.startswith("local")
    assert happened.count("the service pays $8.00") == (0 if name.startswith("local") else 1)
    assert "run_cancelled" in outcome.output
    assert outcome.output.endswith("All promises kept.\n")


async def test_the_database_is_gone_afterwards() -> None:
    async def databases() -> set[str]:
        async with await AsyncConnection.connect(LOCAL) as server:
            cursor = await server.execute("SELECT datname FROM pg_database")
            return {name for (name,) in await cursor.fetchall()}

    names: list[str] = []
    with pytest.raises(ZeroDivisionError):
        async with two_workers() as connections:
            names += [connection.info.dbname for connection in connections]
            assert names[0] in await databases()
            raise ZeroDivisionError
    assert names[0] == names[1]
    assert names[0] not in await databases()


async def test_one_story_needs_nothing_prepared(database: AsyncConnection) -> None:
    await prepare(database)
    story = await play_one(Case("keyed"), bug=None)
    assert judge(story) == Result(Case("keyed"), 1, {}, known_gap=False)
