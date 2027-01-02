from latch.core.retry import MAX_TRIES, pause


def test_the_pauses_grow() -> None:
    assert [pause(tries, luck=0).total_seconds() for tries in (1, 2, 3, 4)] == [1, 2, 4, 8]
    assert [pause(tries, luck=1).total_seconds() for tries in (1, 2, 3, 4)] == [1.5, 3, 6, 12]
    assert pause(3, luck=0.5).total_seconds() == 5


def test_an_outage_of_two_minutes_needs_nobody() -> None:
    def all_pauses(luck: float) -> float:
        return sum(pause(tries, luck).total_seconds() for tries in range(1, MAX_TRIES))

    assert (all_pauses(0), all_pauses(1)) == (127, 190.5)
