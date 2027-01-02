from latch.core.retry import pause


def test_the_pauses_grow() -> None:
    assert [pause(tries, luck=0).total_seconds() for tries in (1, 2, 3, 4)] == [1, 2, 4, 8]
    assert [pause(tries, luck=1).total_seconds() for tries in (1, 2, 3, 4)] == [1.5, 3, 6, 12]
    assert pause(3, luck=0.5).total_seconds() == 5
