"""The same crash for every version of the agent. Then we count what really happened.

uv run --group compare python -m compare.crash --runs 1   a quick look, in about a minute
uv run --group compare python -m compare.crash --save     100 runs for each box of the table

Each time, a worker is killed at the same moment, with `kill -9`. Then it's started again, and the
agent goes on. What counts is the service's own record, and not what the agent says.
"""

import csv
import sys
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import ExitStack
from dataclasses import astuple, dataclass, fields
from datetime import date
from importlib import metadata
from itertools import product
from pathlib import Path
from queue import SimpleQueue
from typing import Annotated, Literal, get_args

import typer
from psycopg import connect

from compare.lane import Lane, Program, open_lane, wait_until
from compare.shop import Task
from crashlab.machine import machine

Moment = Literal["the request got lost", "the reply got lost", "the request is late"]
TROUBLE: dict[Moment, str] = {  # the worker can't tell them apart: it sent something, and then died
    "the request got lost": "lose-next-request",
    "the reply got lost": "lose-next-reply",
    "the request is late": "delay-next-request",
}
LANES = 12  # that many crashes at the same time. Most of the time, they only wait.
LATCH = str(Path(sys.executable).parent / "latch")
FOLDER = Path(__file__).parent
LIBRARIES = ("latch", "langgraph", "langgraph-checkpoint-postgres", "dbos")


@dataclass(frozen=True)
class Result:
    engine: str
    moment: Moment
    task: Task
    order: int
    times: int  # how often the service did it. Once is right.
    asked: bool  # did a person have to look?


@dataclass(frozen=True)
class Scene:
    """One run of an agent, and the crash in it."""

    lane: Lane
    moment: Moment
    task: Task
    order: int

    def crash(self, command: Sequence[str]) -> None:
        """Starts a worker and kills it at the right moment."""
        self.lane.tell(self.task, TROUBLE[self.moment])
        worker = self.lane.start(command)
        wait_until(lambda: self.it_is_time(worker))
        worker.process.kill()
        worker.process.wait()

    def it_is_time(self, worker: Program) -> bool:
        if worker.process.poll() is not None:
            raise RuntimeError(f"It stopped before the crash:\n{worker.output.read_text()}")
        if self.moment == "the reply got lost":
            return self.times() == 1
        return self.lane.on_their_way(self.task) == 1

    def everything_arrived(self) -> bool:
        return self.lane.on_their_way(self.task) == 0

    def times(self) -> int:
        return self.lane.times(self.task, self.order)


def start_again(module: str) -> Callable[[Scene], bool]:
    """After the crash, the same command again. The engine has to know what was already done."""

    def play(scene: Scene) -> bool:
        command = [sys.executable, "-m", module, scene.task, str(scene.order)]
        scene.crash(command)
        scene.lane.start(command).finish()
        return False

    return play


def with_latch(scene: Scene) -> bool:
    """The normal commands. Says if Latch has asked a person."""
    lane = scene.lane
    lane.start([LATCH, "migrate"]).finish()
    run_id = lane.start([LATCH, "start", scene.task, str(scene.order)]).finish().strip()

    def stopped_at() -> str:
        with connect(lane.database) as connection:
            found = connection.execute("SELECT status FROM runs WHERE id = %s", [run_id])
            [(status,)] = found.fetchall()
        return "" if status == "ready" else status

    scene.crash([LATCH, "work"])
    worker = lane.start([LATCH, "work"])
    asked = wait_until(stopped_at) == "waiting"
    if asked:
        wait_until(scene.everything_arrived)  # nobody looks at it in the very same second
        answer = "happened" if scene.times() == 1 else "did-not-happen"
        lane.start([LATCH, "answer", run_id, "a2", answer]).finish()
        wait_until(lambda: stopped_at() == "done")
    worker.process.kill()
    return asked


ENGINES: dict[str, Callable[[Scene], bool]] = {
    "Plain loop": start_again("compare.plain_loop"),
    "LangGraph": start_again("compare.with_langgraph"),
    "DBOS": start_again("compare.with_dbos"),
    "Latch": with_latch,
}


def crash_all(runs: int, one_more: Callable[[], None]) -> list[Result]:
    """Each lane plays one scene after the other, so that nobody disturbs anybody."""
    with ExitStack() as cleanup, ThreadPoolExecutor(LANES) as threads:
        lanes = SimpleQueue[Lane]()
        for _ in range(LANES):
            lanes.put(cleanup.enter_context(open_lane()))

        def play(engine: str, moment: Moment, task: Task, order: int) -> Result:
            lane = lanes.get()
            try:
                scene = Scene(lane, moment, task, order)
                asked = ENGINES[engine](scene)
                wait_until(scene.everything_arrived)
                return Result(engine, moment, task, order, scene.times(), asked)
            finally:
                lanes.put(lane)

        scenes = product(range(runs), ENGINES, TROUBLE, get_args(Task))
        jobs = [
            threads.submit(play, engine, moment, task, order)
            for order, (_, engine, moment, task) in enumerate(scenes, start=2000)
        ]
        for _ in as_completed(jobs):
            one_more()
        return [job.result() for job in jobs]


def in_words(results: Sequence[Result]) -> str:
    """One box of the table."""
    words = {0: "never", 1: "once", 2: "twice"}
    found = [words.get(result.times, f"{result.times} times") for result in results]
    parts = {word: found.count(word) for word in dict.fromkeys(sorted(found))}
    text = ", ".join(word if n == len(found) else f"{word} in {n}" for word, n in parts.items())
    asked = sum(result.asked for result in results)
    if asked:
        text += ", and a person was asked" + (f" in {asked}" if asked < len(found) else "")
    return text


def table(results: Sequence[Result]) -> str:
    lines = [
        "| The worker dies, and | Action | " + " | ".join(ENGINES) + " |",
        "|---" * (len(ENGINES) + 2) + "|",
    ]
    for moment, task in product(TROUBLE, get_args(Task)):
        boxes = [
            in_words([r for r in results if (r.engine, r.moment, r.task) == (engine, moment, task)])
            for engine in ENGINES
        ]
        lines.append(f"| {moment} | {task} | " + " | ".join(boxes) + " |")
    return "\n".join(lines)


def save(results: Sequence[Result], text: str) -> None:
    """The table for people, and each single run for everyone who wants to count again."""
    FOLDER.joinpath("results.md").write_text(text)
    with FOLDER.joinpath("results.csv").open("w", newline="") as file:
        writer = csv.writer(file)
        writer.writerow([field.name for field in fields(Result)])
        writer.writerows(astuple(result) for result in results)


def main(
    runs: Annotated[int, typer.Option(help="For each box of the table.")] = 100,
    keep: Annotated[bool, typer.Option("--save", help="Also write compare/results.md.")] = False,
) -> None:
    """Crash all versions, and print the table."""
    versions = ", ".join(f"{library} {metadata.version(library)}" for library in LIBRARIES)
    total = runs * len(ENGINES) * len(TROUBLE) * len(get_args(Task))
    with typer.progressbar(length=total, label="Crashing", file=sys.stderr) as bar:
        results = crash_all(runs, lambda: bar.update(1))
    text = f"{table(results)}\n\n{runs} runs for each box, on {date.today()}.\n\n"
    text += f"{versions}. {machine()}.\n"
    typer.echo(text)
    if keep:
        save(results, text)
    if any(result.engine == "Latch" and result.times != 1 for result in results):
        typer.echo("Latch did something twice, or never.", err=True)
        raise typer.Exit(1)


if __name__ == "__main__":
    typer.run(main)
