"""A pretend GitHub, so that no test ever needs a real account.

It checks everything that the real one checks for an app. And it answers the same way, also if it
doesn't like something.
"""

import json
from base64 import urlsafe_b64encode
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass, field
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from secrets import token_hex
from threading import Thread
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit


@dataclass
class PretendGitHub:
    app_id: str = "app"
    app_secret: str = "hush"
    number: int = 42  # the account that's signed in there
    name: str = "mona"
    says_no: bool = False  # when GitHub asks if this app may know who it is
    broken: bool = False
    address: str = ""
    exchanges: int = 0  # how often an app has come with a code
    codes: dict[str, dict[str, str]] = field(default_factory=dict[str, dict[str, str]])
    tokens: set[str] = field(default_factory=set[str])

    def authorize(self, asked: dict[str, str]) -> str:
        """The person has clicked. Returns where the browser goes now."""
        assert asked["client_id"] == self.app_id
        assert asked["code_challenge_method"] == "S256"
        assert "scope" not in asked  # Latch only wants to know who it is
        if self.says_no:
            answer = {"error": "access_denied"}
        else:
            code = token_hex(10)
            self.codes[code] = asked
            answer = {"code": code}
        return f"{asked['redirect_uri']}?{urlencode(answer | {'state': asked['state']})}"

    def exchange(self, sent: dict[str, str]) -> dict[str, str]:
        self.exchanges += 1
        if (sent["client_id"], sent["client_secret"]) != (self.app_id, self.app_secret):
            return {"error": "incorrect_client_credentials"}
        asked = self.codes.pop(sent["code"], None)  # each code works once
        proof = urlsafe_b64encode(sha256(sent["code_verifier"].encode()).digest())
        if asked is None or asked["code_challenge"] != proof.rstrip(b"=").decode():
            return {"error": "bad_verification_code"}
        if asked["redirect_uri"] != sent["redirect_uri"]:
            return {"error": "redirect_uri_mismatch"}
        token = f"gho_{token_hex(10)}"
        self.tokens.add(token)
        return {"access_token": token, "token_type": "bearer", "scope": ""}


@contextmanager
def running() -> Generator[PretendGitHub]:
    """It listens as long as the `with` lasts."""
    github = PretendGitHub()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            address = urlsplit(self.path)
            if address.path == "/login/oauth/authorize":
                self.send_response(302)
                self.send_header("Location", github.authorize(dict(parse_qsl(address.query))))
                self.send_header("Content-Length", "0")
                return self.end_headers()
            token = self.headers.get("Authorization", "").removeprefix("Bearer ")
            if address.path != "/user" or token not in github.tokens:
                return self.reply(401, {"message": "Bad credentials"})
            self.reply(200, {"id": github.number, "login": github.name})

        def do_POST(self) -> None:
            text = self.rfile.read(int(self.headers["Content-Length"])).decode()
            if github.broken:
                return self.reply(502, {"message": "Unicorn!"})
            assert self.headers["Accept"] == "application/json"
            self.reply(200, github.exchange(dict(parse_qsl(text))))

        def reply(self, status: int, answer: dict[str, Any]) -> None:
            text = json.dumps(answer).encode()
            self.send_response(status)
            self.send_header("Content-Length", str(len(text)))
            self.end_headers()
            self.wfile.write(text)

        def log_message(self, format: str, *args: object) -> None:
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        github.address = f"http://127.0.0.1:{server.server_port}"
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        try:
            yield github
        finally:
            server.shutdown()
            thread.join()
