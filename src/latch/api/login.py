"""Who may use the API. Someone who can approve can spend money, so nothing works without this.

There are two ways in, and none of them has a password:

- a link with a secret in it, for your own computer
- GitHub, for a page that others can reach. They only tell us who somebody is (P29, delegated
  sign-in), and only one account gets in.
"""

import logging
import secrets
from base64 import urlsafe_b64encode
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from typing import Annotated, Literal
from urllib.parse import urlencode, urlsplit

import httpx2
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse
from pydantic import BaseModel

LASTS = timedelta(hours=12)
AT_GITHUB = timedelta(minutes=10)  # longer than that, and GitHub's code is too old anyway

# Why somebody is back at the sign-in page. The page has a sentence for each one.
Why = Literal["old-link", "said-no", "not-you", "no-answer"]


@dataclass(frozen=True)
class GitHub:
    """Your app at GitHub, and the only account that gets in."""

    app_id: str
    app_secret: str = field(repr=False)
    user: int  # the account's number. Its name can be given up, and then somebody else can take it
    pages: str = "https://github.com"
    api: str = "https://api.github.com"


@dataclass(frozen=True)
class Session:
    """One browser that's signed in."""

    name: str  # it's saved with each decision
    ends_at: datetime


def is_this_computer(host: str | None) -> bool:
    return host in ("127.0.0.1", "localhost")


class Login:
    """Knows who is signed in. Only in memory, so after a new start everybody signs in again."""

    def __init__(
        self,
        address: str,  # where people open the page, like http://127.0.0.1:8400
        github: GitHub | None = None,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self.address = address
        self.host = urlsplit(address).hostname
        self.github = github
        self.now = now
        self.secret = secrets.token_urlsafe(32) if is_this_computer(self.host) else None
        self.sessions: dict[str, Session] = {}
        self.safe = address.startswith("https:")
        # Browsers only take a cookie with "__Host-" from the page itself, and never without HTTPS.
        # Without it, the port is in the name, so that two of these don't sign each other out.
        self.cookie = "__Host-latch" if self.safe else f"latch-{urlsplit(address).port}"

    @property
    def link(self) -> str | None:
        """Whoever opens it is signed in."""
        return self.secret and f"{self.address}/api/login?secret={self.secret}"

    def let_in(self, name: str) -> RedirectResponse:
        """Starts a session, and sends the browser to the page."""
        now = self.now()
        self.sessions = {key: each for key, each in self.sessions.items() if each.ends_at > now}
        key = secrets.token_urlsafe(32)
        self.sessions[key] = Session(name, now + LASTS)
        answer = RedirectResponse("/", 303)
        answer.set_cookie(
            self.cookie,
            key,
            max_age=int(LASTS.total_seconds()),
            httponly=True,  # the page's own code can't read it
            samesite="strict",  # and the browser never sends it along from another website
            secure=self.safe,
        )
        return answer

    def session(self, request: Request) -> Session | None:
        found = self.sessions.get(request.cookies.get(self.cookie, ""))
        return found if found is not None and found.ends_at > self.now() else None


def turn_away(why: Why) -> RedirectResponse:
    return RedirectResponse(f"/?problem={why}", 303)


def the_login(request: Request) -> Login:
    return request.app.state.login


Door = Annotated[Login, Depends(the_login)]


def signed_in(request: Request, login: Door) -> Session:
    """Every address of the API needs this, except for the ones in this file."""
    session = login.session(request)
    if session is None:
        raise HTTPException(401, "Sign in first")
    return session


def from_this_page(request: Request) -> None:
    """Another website in the same browser can't change anything.

    A browser says where a request comes from, and no website can change that. Programs like curl
    don't say it, but nobody can make them send your cookie.
    """
    origin = request.headers.get("origin")
    if origin is not None and urlsplit(origin).netloc != request.headers["host"]:
        raise HTTPException(403, "This came from another website")


Person = Annotated[Session, Depends(signed_in)]

router = APIRouter(prefix="/api", dependencies=[Depends(from_this_page)])


class Ways(BaseModel):
    """How somebody can sign in here."""

    link: bool
    github: bool


@router.get("/login/ways")
async def ways(login: Door) -> Ways:
    return Ways(link=login.secret is not None, github=login.github is not None)


@router.get("/login", response_class=RedirectResponse)
async def open_the_link(login: Door, secret: str) -> RedirectResponse:
    right = login.secret is not None and same(secret, login.secret)
    return login.let_in("this computer") if right else turn_away("old-link")


@router.post("/logout", status_code=204)
async def sign_out(request: Request, login: Door) -> None:
    login.sessions.pop(request.cookies.get(login.cookie, ""), None)


def same(one: str, other: str) -> bool:
    """Takes equally long for every wrong text, so nobody can guess it letter by letter."""
    return secrets.compare_digest(one.encode(), other.encode())


TRIP = "latch-github"  # the cookie for the time that somebody is at GitHub
BACK = "/api/login/github/back"


@router.get("/login/github", response_class=RedirectResponse)
async def go_to_github(login: Door) -> RedirectResponse:
    """Sends the browser to GitHub, with two secrets that only this browser keeps.

    GitHub sends `state` back. So nobody can send you here with the code of another account. And
    only who knows `proof` can use the code, even if somebody else has seen it.
    """
    if login.github is None:
        raise HTTPException(404, "There is no sign-in with GitHub here")
    state, proof = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
    challenge = urlsafe_b64encode(sha256(proof.encode()).digest()).rstrip(b"=").decode()
    question = {
        "client_id": login.github.app_id,
        "redirect_uri": login.address + BACK,
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "allow_signup": "false",
    }  # and no scope, because we only want to know who it is
    there = f"{login.github.pages}/login/oauth/authorize?{urlencode(question)}"
    answer = RedirectResponse(there, 303)
    answer.set_cookie(
        TRIP,
        f"{state}.{proof}",
        max_age=int(AT_GITHUB.total_seconds()),
        path="/api/login/github",
        httponly=True,
        samesite="lax",  # it has to come along when GitHub sends the browser back
        secure=login.safe,
    )
    return answer


@router.get("/login/github/back", response_class=RedirectResponse)
async def back_from_github(
    request: Request, login: Door, state: str = "", code: str = ""
) -> RedirectResponse:
    """GitHub has sent the browser back, with a code that says who it is."""
    mine, _, proof = request.cookies.get(TRIP, "").partition(".")
    if login.github is None or not mine or not same(state, mine):
        answer = turn_away("no-answer")  # this browser never went to GitHub from here
    elif not code:
        answer = turn_away("said-no")
    else:
        try:
            number, name = await ask_github(login.github, login.address + BACK, code, proof)
        except (httpx2.HTTPError, LookupError, ValueError, TypeError) as error:
            logging.getLogger("latch").warning("GitHub didn't say who it is: %s", error)
            answer = turn_away("no-answer")
        else:
            answer = login.let_in(name) if number == login.github.user else turn_away("not-you")
    answer.delete_cookie(TRIP, path="/api/login/github")
    return answer


async def ask_github(github: GitHub, back: str, code: str, proof: str) -> tuple[int, str]:
    """The number and the name of the account. GitHub's token is only used once, and forgotten."""
    async with httpx2.AsyncClient(timeout=10) as client:
        answer = await client.post(
            f"{github.pages}/login/oauth/access_token",
            data={
                "client_id": github.app_id,
                "client_secret": github.app_secret,
                "code": code,
                "redirect_uri": back,
                "code_verifier": proof,
            },
            headers={"Accept": "application/json"},
        )
        said = answer.raise_for_status().json()
        if "access_token" not in said:  # a problem doesn't always have another number than 200
            raise LookupError(said.get("error", "no token"))
        account = await client.get(
            f"{github.api}/user", headers={"Authorization": f"Bearer {said['access_token']}"}
        )
        found = account.raise_for_status().json()
    return found["id"], found["login"]
