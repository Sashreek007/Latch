from dataclasses import FrozenInstanceError

import pytest

from latch.core.state import RunState


def test_nobody_can_change_a_state() -> None:
    state = RunState()

    with pytest.raises(FrozenInstanceError):
        state.steps = 1  # pyright: ignore[reportAttributeAccessIssue]
