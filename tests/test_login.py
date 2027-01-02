"""Nobody sees or decides anything without signing in first."""

from collections.abc import AsyncGenerator, Generator
from dataclasses import dataclass, field

import httpx
import pytest
from fastapi import FastAPI
from fastapi.routing import iter_route_contexts
from psycopg import AsyncConnection

from examples.support.agent import support
from latch.api.app import create_app
from latch.api.login import GitHub, Login
from latch.store.clock import PostgresClock
from latch.store.database import LOCAL
from latch.store.runs import history, start
from tests.helpers import TASK, PretendClock
from tests.pretend_github import PretendGitHub, running

HERE = "http://127.0.0.1:8400"
# Everybody may use these. Signing out does nothing if you aren't signed in.
OPEN = {
    "/api/login",
    "/api/login/ways",
    "/api/login/github",
    "/api/login/github/back",
    "/api/logout",
}


@dataclass
class House:
    """The API, its login, and a clock that a test can move."""

    clock: PretendClock = field(default_factory=PretendClock)
    github: GitHub | None = None
    address: str = HERE

    def __post_init__(self) -> None:
        self.build()

    def build(self) -> None:
        self.login = Login(self.address, self.github, now=lambda: self.clock.time)
        self.app: FastAPI = create_app({"support": support}, self.login)

    def browser(self) -> httpx.AsyncClient:
        """A new one, without any cookies."""
        return httpx.AsyncClient(transport=httpx.ASGITransport(self.app), base_url=self.address)


@pytest.fixture
def house(database: AsyncConnection, monkeypatch: pytest.MonkeyPatch) -> House:
    monkeypatch.setenv("LATCH_DATABASE_URL", f"{LOCAL.rpartition('/')[0]}/{database.info.dbname}")
    return House()


@pytest.fixture
async def mine(house: House) -> AsyncGenerator[httpx.AsyncClient]:
    """The browser of somebody who has opened the link."""
    async with house.browser() as browser:
        assert (await browser.get(house.login.link or "")).status_code == 303
        yield browser


async def test_every_address_says_no_without_a_login(house: House) -> None:
    """It asks FastAPI for the list, so nobody can forget a new one."""
    closed = [
        (method, route.path.replace("{run_id}", "0"))
        for route in iter_route_contexts(house.app.routes)
        if route.path is not None and route.path not in OPEN
        for method in route.methods or ()
    ]
    assert len(closed) >= 8
    async with house.browser() as browser:
        for method, path in closed:
            answer = await browser.request(method, path)
            assert answer.status_code == 401, path
            assert answer.json() == {"detail": "Sign in first"}


async def test_the_link_signs_in(house: House) -> None:
    async with house.browser() as browser:
        answer = await browser.get(house.login.link or "")
        assert (answer.status_code, answer.headers["location"]) == (303, "/")
        cookie = answer.headers["set-cookie"]
        for word in ("latch-8400=", "HttpOnly", "SameSite=strict", "Max-Age=43200"):
            assert word in cookie
        assert "Secure" not in cookie  # there's no HTTPS on your own computer
        assert (await browser.get("/api/me")).json()["name"] == "this computer"


@pytest.mark.parametrize("secret", ["", "wrong", "é"])
async def test_a_wrong_link_doesnt(house: House, secret: str) -> None:
    async with house.browser() as browser:
        answer = await browser.get("/api/login", params={"secret": secret})
        assert answer.headers["location"] == "/?problem=old-link"
        assert "set-cookie" not in answer.headers
        assert (await browser.get("/api/me")).status_code == 401


async def test_each_start_has_a_new_secret() -> None:
    assert Login(HERE).secret != Login(HERE).secret


async def test_a_session_ends_after_12_hours(house: House, mine: httpx.AsyncClient) -> None:
    house.clock.advance(12 * 3600 - 1)
    assert (await mine.get("/api/me")).status_code == 200
    house.clock.advance(1)
    assert (await mine.get("/api/me")).status_code == 401
    async with house.browser() as other:
        await other.get(house.login.link or "")
        assert len(house.login.sessions) == 1  # the old one doesn't stay in the memory


async def test_sign_out(house: House, mine: httpx.AsyncClient) -> None:
    cookies = dict(mine.cookies)
    assert (await mine.post("/api/logout")).status_code == 204
    async with house.browser() as thief:
        thief.cookies.update(cookies)
        assert (await thief.get("/api/me")).status_code == 401


@pytest.mark.parametrize(
    "origin", ["https://evil.example", "http://127.0.0.1:3000", "http://localhost:8400", "null"]
)
async def test_another_website_cant_do_anything(
    database: AsyncConnection, mine: httpx.AsyncClient, origin: str
) -> None:
    """The second one is the hardest. For a browser, all programs on your computer are one site."""
    run_id = await start(database, support.new_run(TASK), await PostgresClock(database).now())
    path = f"/api/runs/{run_id}/cancel"
    answer = await mine.post(path, headers={"Origin": origin})
    assert answer.status_code == 403
    assert len(await history(database, run_id)) == 1
    assert (await mine.post("/api/logout", headers={"Origin": origin})).status_code == 403
    assert (await mine.post(path, headers={"Origin": HERE})).status_code == 200


async def test_a_form_of_another_website_isnt_even_read(mine: httpx.AsyncClient) -> None:
    text = '{"agent": "support", "task": "Hello"}'
    answer = await mine.post("/api/runs", content=text, headers={"Content-Type": "text/plain"})
    assert answer.status_code == 422


async def test_another_name_for_this_computer(house: House, mine: httpx.AsyncClient) -> None:
    assert (await mine.get("/api/me", headers={"Host": "evil.example"})).status_code == 400
    async with house.browser() as browser:
        answer = await browser.get("/api/login/ways", headers={"Host": "localhost:8400"})
        assert answer.json() == {"link": True, "github": False}


async def test_every_answer_tells_the_browser_to_be_careful(mine: httpx.AsyncClient) -> None:
    for path in ("/api/me", "/api/runs", "/nothing"):
        headers = (await mine.get(path)).headers
        assert "frame-ancestors 'none'" in headers["content-security-policy"]
        assert headers["referrer-policy"] == "no-referrer"
    assert (await mine.get("/api/me")).headers["cache-control"] == "no-store"


# Signing in with GitHub


@pytest.fixture
def github(house: House) -> Generator[PretendGitHub]:
    """The account 42 may come in."""
    with running() as github:
        house.github = GitHub("app", "hush", 42, pages=github.address, api=github.address)
        house.build()
        yield github


async def visit_github(browser: httpx.AsyncClient) -> str:
    """Goes there, and returns the address that GitHub sends the browser back to."""
    there = await browser.get("/api/login/github")
    assert there.status_code == 303
    return httpx.get(there.headers["location"], trust_env=False).headers["location"]


async def test_github_says_who_it_is(house: House, github: PretendGitHub) -> None:
    async with house.browser() as browser:
        answer = await browser.get(await visit_github(browser))
        assert (answer.status_code, answer.headers["location"]) == (303, "/")
        assert (await browser.get("/api/me")).json()["name"] == "mona"
        assert [*browser.cookies] == ["latch-8400"]  # the one for the trip is gone
        assert (await browser.get("/api/login/ways")).json() == {"link": True, "github": True}


async def test_another_account_stays_out(house: House, github: PretendGitHub) -> None:
    github.number = 43  # somebody else who has the same name now
    async with house.browser() as browser:
        answer = await browser.get(await visit_github(browser))
        assert answer.headers["location"] == "/?problem=not-you"
        assert (await browser.get("/api/me")).status_code == 401


async def test_says_no_at_github(house: House, github: PretendGitHub) -> None:
    github.says_no = True
    async with house.browser() as browser:
        answer = await browser.get(await visit_github(browser))
        assert answer.headers["location"] == "/?problem=said-no"


@pytest.mark.parametrize(
    ("what", "why"),
    [("broken", "502 Bad Gateway"), ("app_secret", "incorrect_client_credentials")],
)
async def test_github_doesnt_say_who_it_is(
    house: House, github: PretendGitHub, what: str, why: str, caplog: pytest.LogCaptureFixture
) -> None:
    setattr(github, what, "something else")
    async with house.browser() as browser:
        answer = await browser.get(await visit_github(browser))
        assert answer.headers["location"] == "/?problem=no-answer"
        assert (await browser.get("/api/me")).status_code == 401
    assert why in caplog.text  # whoever set this up wants to know it
    assert "hush" not in caplog.text


async def test_the_code_of_somebody_else_is_useless(house: House, github: PretendGitHub) -> None:
    """Otherwise somebody could send you a link, and you'd be signed in with their account."""
    async with house.browser() as theirs, house.browser() as mine:
        back = await visit_github(theirs)
        assert (await mine.get(back)).headers["location"] == "/?problem=no-answer"
        await visit_github(mine)  # also if this browser is on its way too
        assert (await mine.get(back)).headers["location"] == "/?problem=no-answer"
        assert (await mine.get("/api/me")).status_code == 401
    async with house.browser() as nobody:  # who never went there, so both states are empty
        answer = await nobody.get("/api/login/github/back?state=&code=1")
        assert answer.headers["location"] == "/?problem=no-answer"
    assert github.exchanges == 0  # it never even gets to the point where GitHub would say no


async def test_a_page_for_others(house: House, github: PretendGitHub) -> None:
    house.address = "https://latch.example.com"
    house.build()
    assert house.login.link is None
    async with house.browser() as browser:
        assert (await browser.get("/api/login/ways")).json() == {"link": False, "github": True}
        answer = await browser.get("/api/login?secret=None")
        assert answer.headers["location"] == "/?problem=old-link"
        back = await visit_github(browser)
        assert back.startswith("https://latch.example.com/api/login/github/back?")
        cookie = (await browser.get(back)).headers["set-cookie"]
        assert cookie.startswith("__Host-latch=")
        assert "; Secure" in cookie


async def test_without_github(house: House) -> None:
    async with house.browser() as browser:
        assert (await browser.get("/api/login/github")).status_code == 404
        answer = await browser.get("/api/login/github/back?state=&code=1")
        assert answer.headers["location"] == "/?problem=no-answer"


def test_nobody_prints_the_secret_by_accident() -> None:
    assert "hush" not in repr(GitHub("app", "hush", 42))
