"""One place to crash things in: the three services and a database, all of its own."""

import os
import subprocess
import sys
import time
from collections.abc import Callable, Generator, Sequence
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
from psycopg import Connection
from psycopg.sql import SQL, Identifier

from compare.shop import Task
from latch.store.database import LOCAL

SERVICES: dict[Task, str] = {"refund": "payments", "parcel": "warehouse", "email": "emails"}
DELAY = 6  # seconds until a late request arrives
SETTINGS = {
    "DELAY": str(DELAY),
    "LATE_WINDOW": str(2 * DELAY),
    "LATCH_LEASE": "3",
    "LATCH_AGENTS": "compare.with_latch",
}
PATIENCE = 120  # seconds. Nothing should ever take this long.


@dataclass
class Lane:
    folder: Path  # for what the programs print
    database: str  # its address
    http: httpx.Client  # one for all questions. A new one each time would be slow.
    urls: dict[Task, str] = field(default_factory=dict[Task, str])
    running: list[subprocess.Popen[bytes]] = field(default_factory=list[subprocess.Popen[bytes]])

    def start(self, command: Sequence[str], **more: str) -> "Program":
        """Starts a program that knows where the services and the database are."""
        urls = {f"{SERVICES[task].upper()}_URL": url for task, url in self.urls.items()}
        settings = {**os.environ, **SETTINGS, **urls, "LATCH_DATABASE_URL": self.database, **more}
        output = self.folder / f"{len(self.running)}.txt"
        with output.open("w") as file:
            process = subprocess.Popen(command, env=settings, stdout=file, stderr=subprocess.STDOUT)
        self.running.append(process)
        return Program(process, output)

    def tell(self, task: Task, what: str) -> None:
        """Tells the service what goes wrong next, like `lose-next-reply`."""
        self.http.post(f"{self.urls[task]}/{what}").raise_for_status()

    def on_their_way(self, task: Task) -> int:
        return self.http.get(f"{self.urls[task]}/on-their-way").json()

    def times(self, task: Task, order: int) -> int:
        """How often the service really did it. That's from its own record."""
        return len(self.http.get(self.urls[task], params={"order": order}).json())


@dataclass(frozen=True)
class Program:
    process: subprocess.Popen[bytes]
    output: Path

    def finish(self) -> str:
        """Waits until it's done, and returns what it printed."""
        if self.process.wait(PATIENCE) != 0:
            raise RuntimeError(f"A program failed:\n{self.output.read_text()}")
        return self.output.read_text()


def wait_until[T](look: Callable[[], T]) -> T:
    """Looks again and again, until there's something."""
    end = time.monotonic() + PATIENCE
    while not (found := look()):
        if time.monotonic() > end:
            raise TimeoutError(f"Nothing after {PATIENCE} seconds")
        time.sleep(0.02)
    return found


@contextmanager
def own_database() -> Generator[str]:
    """A new, empty database, and its address as a URL. It's gone afterwards."""
    server = os.environ.get("LATCH_DATABASE_URL") or LOCAL
    name = f"compare_{uuid4().hex}"
    with Connection[Any].connect(server, autocommit=True) as outside:
        outside.execute(SQL("CREATE DATABASE {}").format(Identifier(name)))
        try:
            yield urlsplit(server)._replace(path=f"/{name}").geturl()
        finally:
            outside.execute(SQL("DROP DATABASE {} WITH (FORCE)").format(Identifier(name)))


@contextmanager
def open_lane() -> Generator[Lane]:
    with ExitStack() as cleanup:
        folder = Path(cleanup.enter_context(TemporaryDirectory()))
        http = cleanup.enter_context(httpx.Client(trust_env=False))
        lane = Lane(folder, cleanup.enter_context(own_database()), http)
        cleanup.callback(lambda: [process.kill() for process in lane.running])
        for task, service in SERVICES.items():
            command = [sys.executable, "-m", f"examples.services.{service}"]
            output = lane.start(command, PORT="0").output  # any free port
            wait_until(lambda output=output: output.read_text().endswith("\n"))
            lane.urls[task] = output.read_text().split()[-1]  # "Payments on http://..."
        yield lane
