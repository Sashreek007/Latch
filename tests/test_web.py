"""`latch web` as a real program that somebody starts in a terminal."""

import os
import signal
import socket
import subprocess
import sys
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path

import httpx
from psycopg import AsyncConnection
from psycopg.conninfo import make_conninfo

from latch.store.database import LOCAL

LATCH = Path(sys.executable).parent / "latch"


def free_port() -> int:
    with socket.socket() as one:
        one.bind(("127.0.0.1", 0))
        return one.getsockname()[1]


@contextmanager
def web(connection: AsyncConnection, port: int) -> Generator[subprocess.Popen[str]]:
    settings = {"LATCH_DATABASE_URL": make_conninfo(LOCAL, dbname=connection.info.dbname)}
    with subprocess.Popen(
        [LATCH, "web", "--port", str(port)],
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
        assert read(process) == f"Listening on http://127.0.0.1:{port} until Ctrl-C\n"
        with httpx.Client(trust_env=False) as client:
            answer = client.get(f"http://127.0.0.1:{port}/api/runs")
        assert (answer.status_code, answer.json()["total"]) == (200, 0)

        process.send_signal(signal.SIGINT)
        rest, _ = process.communicate(timeout=10)
    assert (process.returncode, rest) == (0, "")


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
