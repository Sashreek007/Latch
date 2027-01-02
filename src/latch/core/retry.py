"""How often Latch tries something, and how long it waits in between."""

from datetime import timedelta

MAX_TRIES = 8  # that's two to three minutes. After that, a person has to look at it.


def pause(tries: int, luck: float) -> timedelta:
    """How long a run sleeps after this many tries that failed: about 1, 2, 4, 8 seconds and so on.

    `luck` is a random number from 0 to 1. It makes a pause up to half as long again. So if a
    service breaks for many runs at once, they don't all come back at the same moment.
    """
    return timedelta(seconds=2 ** (tries - 1) * (1 + luck / 2))
