"""The pretend services. Each test starts its own, on a port that's free."""

from collections.abc import Generator, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from threading import Thread

import httpx
import pytest

from examples.services.payments import Payments
from examples.services.server import Service


@contextmanager
def running(service: Service) -> Generator[httpx.Client]:
    """The service works in the background, and you get a client that knows its address."""
    thread = Thread(target=service.serve_forever, kwargs={"poll_interval": 0.01})
    thread.start()
    try:
        address = f"http://127.0.0.1:{service.server_port}"
        with httpx.Client(base_url=address, timeout=5, trust_env=False) as client:
            yield client
    finally:
        service.shutdown()
        thread.join()
        service.server_close()


@pytest.fixture
def payments() -> Iterator[httpx.Client]:
    with running(Payments(port=0)) as client:
        yield client


def refund(payments: httpx.Client, key: str, order: int, dollars: int = 8) -> httpx.Response:
    asked = {"order": order, "dollars": dollars}
    return payments.post("/refunds", json=asked, headers={"Idempotency-Key": key})


def test_a_refund_with_a_known_key_changes_nothing(payments: httpx.Client) -> None:
    first = refund(payments, "k1", order=1043, dollars=20)
    second = refund(payments, "k2", order=1042)
    assert (first.status_code, first.json()) == (200, {"id": "r1", "order": 1043, "dollars": 20})
    assert second.json() == {"id": "r2", "order": 1042, "dollars": 8}

    again = refund(payments, "k1", order=1043, dollars=20)
    assert (again.status_code, again.json()) == (200, first.json())
    assert refund(payments, "k3", order=1042).json()["id"] == "r3"  # a new key is a new refund
    assert [done["order"] for done in payments.get("/").json()] == [1043, 1042, 1042]


def test_a_key_belongs_to_one_refund(payments: httpx.Client) -> None:
    refund(payments, "k1", order=1042, dollars=8)
    other = refund(payments, "k1", order=1042, dollars=9)
    assert (other.status_code, other.json()["error"]) == (422, "This key belongs to another refund")
    without = payments.post("/refunds", json={"order": 1042, "dollars": 8})
    assert (without.status_code, without.json()["error"]) == (400, "There's no Idempotency-Key")
    assert len(payments.get("/").json()) == 1


def test_it_says_no_again_to_the_same_key(
    payments: httpx.Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    for _ in range(2):
        no = refund(payments, "k1", order=1044)
        assert (no.status_code, no.json()["error"]) == (402, "Order 1044 was paid in cash")
        monkeypatch.setattr("examples.services.payments.PAID_IN_CASH", set[int]())
    assert payments.get("/").json() == []
    assert refund(payments, "k2", order=1044).status_code == 200  # only a new key asks again


def test_a_lost_reply_is_still_a_refund(payments: httpx.Client) -> None:
    payments.timeout = 0.2
    payments.post("/lose-next-reply")
    payments.post("/lose-next-reply")

    for _ in range(2):
        with pytest.raises(httpx.ReadTimeout):
            refund(payments, "k1", order=1042)
    assert len(payments.get("/").json()) == 1  # looking is always possible

    assert refund(payments, "k1", order=1042).json()["id"] == "r1"


def test_many_at_the_same_moment_are_one_refund(payments: httpx.Client) -> None:
    with ThreadPoolExecutor(10) as threads:
        tries = [threads.submit(refund, payments, "k1", order=1042) for _ in range(30)]
    assert [each.result().json()["id"] for each in tries] == ["r1"] * 30
    assert len(payments.get("/").json()) == 1
