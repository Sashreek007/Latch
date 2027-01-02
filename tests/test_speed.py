"""The measurements. Here we only check that they measure the right thing, not how fast it is."""

from dataclasses import replace

import pytest
from typer.testing import CliRunner

from crashlab import cli
from crashlab.cli import app
from crashlab.machine import machine
from crashlab.speed import Speed, in_words, measure

LEASE = 2

KNOWN = Speed(
    steps=[float(n) for n in range(1, 101)],
    together=123.4,
    workers=8,
    lease=30,
    recovery=[21.0, 30.5, 25.0],
)


async def test_it_measures_real_workers() -> None:
    """Two runs for the first number, and 21 steps in each. The first step has no one before it."""
    speed = await measure(kills=3, lease=LEASE, how_many=2, runs=16)
    assert len(speed.steps) == 2 * 20
    assert all(0.5 < took < 1000 for took in speed.steps)  # in milliseconds, so not seconds
    assert speed.together > 1
    assert (speed.workers, speed.lease) == (2, LEASE)
    assert len(speed.recovery) == 3
    # It was renewed a third of a lease ago at most, and the others look once a second.
    assert all(LEASE * 2 / 3 - 0.3 < took < LEASE + 3 for took in speed.recovery)


def test_it_says_what_the_numbers_mean() -> None:
    assert in_words(KNOWN).splitlines() == [
        "One step:     50.5 ms in the middle, 95 of 100 below 96.0 ms (100 steps)",
        "Together:     123 steps a second with 8 workers",
        "After a kill: 25.0 s in the middle, 30.5 s at most (3 kills, with a lease of 30 s)",
    ]


def test_the_command_also_says_on_which_computer(monkeypatch: pytest.MonkeyPatch) -> None:
    async def pretend(kills: int, lease: float, how_many: int, runs: int) -> Speed:
        assert (kills, lease, how_many, runs) == (50, 30, 8, 200)
        return replace(KNOWN, together=99.0)

    monkeypatch.setattr(cli, "measure", pretend)
    outcome = CliRunner().invoke(app, ["speed"])
    assert outcome.exit_code == 0
    assert "99 steps a second" in outcome.output
    assert outcome.output.endswith(f"{machine()}.\n")
