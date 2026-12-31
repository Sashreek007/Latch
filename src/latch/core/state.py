"""Where a run is now. It follows from the run's events, so it can always be worked out again."""

from dataclasses import dataclass
from typing import Literal

from latch.core.events import ActionPlanned

Status = Literal["ready", "done"]


@dataclass(frozen=True)
class RunState:
    """What we need to know to choose the next step. Nobody can change it, only make a new one."""

    status: Status = "ready"
    open_action: ActionPlanned | None = None  # planned, but we don't know yet how it ended
    steps: int = 0  # how many actions have ended
    last_result: str | None = None
