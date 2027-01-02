"""What the pretend services have in common. They speak JSON over HTTP, like real ones do.

With PORT=9001 before the command, a service listens there. With PORT=0 it takes any free port, and
prints which. DELAY=5 says how many seconds late a request is, if it's told to be late.
"""

import json
import os
import time
from collections.abc import Mapping
from contextlib import suppress
from email.message import Message
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from math import ceil
from threading import Lock
from typing import Any
from urllib.parse import parse_qsl, urlsplit

type Reply = tuple[int, Any]  # the HTTP status, and what to send back as JSON


def port(usual: int) -> int:
    """Where a service listens, if nobody says anything else."""
    return int(os.environ.get("PORT") or usual)


class Service(ThreadingHTTPServer):
    """One of these for each service. It writes down what it really did."""

    daemon_threads = True  # Ctrl-C doesn't wait for anyone
    delay = float(os.environ.get("DELAY") or 30)  # seconds, for a request that we tell it to delay
    break_time = 30.0  # seconds, if we tell it to take a break

    def __init__(self, port: int) -> None:
        super().__init__(("127.0.0.1", port), Handler)  # only this computer can reach it
        self.record: list[dict[str, Any]] = []
        self.requests_to_lose = 0
        self.replies_to_lose = 0
        self.requests_to_delay = 0
        self.on_their_way = 0  # requests that somebody has sent, but that haven't arrived yet
        self.busy_until = 0.0
        self.lock = Lock()  # each request has its own thread, and they all use the record

    def answer(self, headers: Message, body: dict[str, Any]) -> Reply:
        raise NotImplementedError

    def run(self) -> None:
        """Works until somebody presses Ctrl-C."""
        print(f"{type(self).__name__} on http://127.0.0.1:{self.server_port}", flush=True)
        try:
            self.serve_forever()
        except KeyboardInterrupt:
            print()


class Handler(BaseHTTPRequestHandler):
    """Takes one request."""

    server: Service  # pyright: ignore[reportIncompatibleVariableOverride]

    def do_GET(self) -> None:
        """What it did. With `?order=1042` at the end, only what it did for that order."""
        if self.path == "/on-their-way":
            return self.reply(200, self.server.on_their_way)
        asked = dict(parse_qsl(urlsplit(self.path).query))
        found = [
            done
            for done in self.server.record
            if all(str(done.get(name)) == value for name, value in asked.items())
        ]
        self.reply(200, found)

    def do_POST(self) -> None:
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        if self.path == "/lose-next-request":
            self.server.requests_to_lose += 1
            return self.reply(200, "The next request gets lost")
        if self.path == "/lose-next-reply":
            self.server.replies_to_lose += 1
            return self.reply(200, "The next reply gets lost")
        if self.path == "/delay-next-request":
            self.server.requests_to_delay += 1
            return self.reply(200, f"The next request takes {self.server.delay} seconds to arrive")

        if self.path == "/take-a-break":
            self.server.busy_until = time.monotonic() + self.server.break_time
            return self.reply(200, f"No work for {self.server.break_time} seconds")
        busy = self.server.busy_until - time.monotonic()
        if busy > 0:
            print("Busy:   come back later", flush=True)
            return self.reply(503, {"error": "Too busy"}, {"Retry-After": str(ceil(busy))})

        with self.server.lock:
            lost = self.server.requests_to_lose > 0
            self.server.requests_to_lose -= lost
            slow = not lost and self.server.requests_to_delay > 0
            self.server.requests_to_delay -= slow
            self.server.on_their_way += lost or slow
        if lost:
            print("Lost:   a request never arrives", flush=True)
            self.connection.recv(1)  # until the other side hangs up
            self.server.on_their_way -= 1
            return
        if slow:
            print(f"Slow:   a request is {self.server.delay} seconds late", flush=True)
            time.sleep(self.server.delay)
        with self.server.lock:
            status, answer = self.server.answer(self.headers, json.loads(body))
            self.server.on_their_way -= slow
            lose = self.server.replies_to_lose > 0
            self.server.replies_to_lose -= lose
        if lose:
            print("    and the reply got lost", flush=True)
            self.connection.recv(1)  # it has done the work, but it only waits for a hang-up
            return
        with suppress(ConnectionError):  # maybe nobody waits for the answer any more
            self.reply(status, answer)

    def reply(self, status: int, answer: Any, headers: Mapping[str, str] | None = None) -> None:
        text = json.dumps(answer).encode() + b"\n"
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(text)))
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(text)

    def log_message(self, format: str, *args: object) -> None:
        """Nothing. The services print what they do, and that's enough."""
