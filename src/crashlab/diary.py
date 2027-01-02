"""What happened in a case, in order and in plain words."""

from dataclasses import dataclass, field

from crashlab.clock import Time


@dataclass
class Diary:
    time: Time = field(default_factory=Time)
    lines: list[str] = field(default_factory=list[str])

    def write(self, text: str) -> None:
        self.lines.append(f"{self.time.now:%H:%M:%S}       {text}")

    def place(self, number: int, name: str) -> None:
        self.lines.append(f"{self.time.now:%H:%M:%S}  {number:3}  {name}")
