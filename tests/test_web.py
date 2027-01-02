"""`latch web` as a real program that somebody starts in a terminal."""

import os
import signal
import socket
import subprocess
import sys
import time
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path

import httpx
import pytest
from psycopg import AsyncConnection
from psycopg.conninfo import make_conninfo

from examples.support.agent import support
from latch.store.clock import PostgresClock
from latch.store.database import LOCAL
from latch.store.runs import start
from tests.helpers import TASK

LATCH = Path(sys.executable).parent / "latch"


def free_port() -> int:
    with socket.socket() as one:
        one.bind(("127.0.0.1", 0))
        return one.getsockname()[1]


@contextmanager
def web(
    connection: AsyncConnection, port: int, *options: str, **more: str
) -> Generator[subprocess.Popen[str]]:
    settings = {"LATCH_DATABASE_URL": make_conninfo(LOCAL, dbname=connection.info.dbname), **more}
    with subprocess.Popen(
        [LATCH, "web", "--port", str(port), *options],
        env=os.environ | settings,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    ) as process:
        try:
            yield process
        finally:
            process.kill()


def read(process: subprocess.Popen[str]) -> str:
    assert process.stdout is not None
    return process.stdout.readline()


async def test_answers_until_ctrl_c(database: AsyncConnection) -> None:
    port = free_port()
    with web(database, port) as process:
        said = read(process)
        link = said.removeprefix("Until Ctrl-C, the page is here: ").strip()
        assert link.startswith(f"http://127.0.0.1:{port}/api/login?secret=")
        with httpx.Client(base_url=f"http://127.0.0.1:{port}/api", trust_env=False) as client:
            assert client.get("/runs").status_code == 401
            client.get(link)
            answer = client.get("/runs")
        assert (answer.status_code, answer.json()["total"]) == (200, 0)

        process.send_signal(signal.SIGINT)
        rest, _ = process.communicate(timeout=10)
    assert (process.returncode, rest) == (0, "")  # and the secret isn't in there a second time


async def test_ctrl_c_also_ends_with_open_pages(database: AsyncConnection) -> None:
    """Three of them follow a run. One of them doesn't even read what it gets."""
    port = free_port()
    run_id = await start(database, support.new_run(TASK), await PostgresClock(database).now())
    with (
        web(database, port) as process,
        httpx.Client(base_url=f"http://127.0.0.1:{port}/api", trust_env=False) as client,
    ):
        client.get(read(process).removeprefix("Until Ctrl-C, the page is here: ").strip())
        with (
            client.stream("GET", f"/runs/{run_id}/events") as first,
            client.stream("GET", f"/runs/{run_id}/events") as second,
            client.stream("GET", f"/runs/{run_id}/events"),
        ):
            lines = [page.iter_lines() for page in (first, second)]
            assert all(next(page).startswith("data: ") for page in lines)
            begun = time.monotonic()
            process.send_signal(signal.SIGINT)
            rest, _ = process.communicate(timeout=10)
            assert time.monotonic() - begun < 3
    assert (process.returncode, rest) == (0, "")


async def test_only_this_computer_can_reach_it(database: AsyncConnection) -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as unused:
        try:
            unused.connect(("192.0.2.1", 9))  # sends nothing, but tells us our other address
        except OSError:
            pytest.skip("This computer has no network")
        outside = unused.getsockname()[0]
    port = free_port()
    with web(database, port) as process:
        read(process)
        socket.create_connection(("127.0.0.1", port), timeout=2).close()
        with pytest.raises(OSError):
            socket.create_connection((outside, port), timeout=2)


GITHUB = {"LATCH_GITHUB_ID": "app", "LATCH_GITHUB_SECRET": "hush", "LATCH_GITHUB_USER": "42"}
SAFE = {"LATCH_ADDRESS": "https://latch.example.com"}


@pytest.mark.parametrize(
    ("options", "settings", "problem"),
    [
        (["--host", "0.0.0.0"], {}, "it needs the sign-in with GitHub"),
        ([], SAFE, "it needs the sign-in with GitHub"),  # something else passes it on to others
        (["--host", "0.0.0.0"], GITHUB, "set LATCH_ADDRESS to its address with https://"),
        ([], {"LATCH_GITHUB_ID": "app"}, "LATCH_GITHUB_SECRET and LATCH_GITHUB_USER is missing"),
        ([], GITHUB | {"LATCH_GITHUB_USER": "me"}, "has to be your account's number"),
    ],
)
async def test_isnt_open_to_others_by_accident(
    database: AsyncConnection, options: list[str], settings: dict[str, str], problem: str
) -> None:
    with web(database, free_port(), *options, **settings) as process:
        said, _ = process.communicate(timeout=10)
    assert process.returncode == 1
    assert problem in said
    assert "hush" not in said


async def test_others_get_no_link(database: AsyncConnection) -> None:
    with web(database, free_port(), "--host", "0.0.0.0", **GITHUB, **SAFE) as process:
        assert read(process) == "Until Ctrl-C, the page is here: https://latch.example.com\n"


async def test_somebody_else_has_the_port(database: AsyncConnection) -> None:
    with socket.socket() as other:
        other.bind(("127.0.0.1", 0))
        other.listen()
        port = other.getsockname()[1]
        with web(database, port) as process:
            said, _ = process.communicate(timeout=10)
    assert process.returncode == 1
    assert said.startswith(f"Can't use port {port}: Address already in use. Try another one")


async def test_the_tables_are_too_old(connection: AsyncConnection) -> None:
    with web(connection, free_port()) as process:
        said, _ = process.communicate(timeout=10)
    assert (process.returncode, "latch migrate" in said) == (1, True)
