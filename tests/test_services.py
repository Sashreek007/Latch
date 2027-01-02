"""The pretend services. Each test starts its own, on a port that's free."""

import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest

from examples.services.emails import Emails
from examples.services.payments import Payments
from examples.services.warehouse import Warehouse
from tests.helpers import running


@pytest.fixture
def payments() -> Iterator[httpx.Client]:
    with running(Payments(port=0)) as client:
        yield client


def refund(payments: httpx.Client, key: str, order: int, amount: str = "8.00") -> httpx.Response:
    asked = {"order": order, "amount": amount}
    return payments.post("/refunds", json=asked, headers={"Idempotency-Key": key})


def test_a_refund_with_a_known_key_changes_nothing(payments: httpx.Client) -> None:
    first = refund(payments, "k1", order=1043, amount="20.00")
    second = refund(payments, "k2", order=1042)
    assert (first.status_code, first.json()) == (
        200,
        {"id": "r1", "order": 1043, "amount": "20.00"},
    )
    assert second.json() == {"id": "r2", "order": 1042, "amount": "8.00"}

    again = refund(payments, "k1", order=1043, amount="20.00")
    assert (again.status_code, again.json()) == (200, first.json())
    assert refund(payments, "k3", order=1042).json()["id"] == "r3"  # a new key is a new refund
    assert [done["order"] for done in payments.get("/").json()] == [1043, 1042, 1042]


def test_a_key_belongs_to_one_refund(payments: httpx.Client) -> None:
    refund(payments, "k1", order=1042, amount="8.00")
    other = refund(payments, "k1", order=1042, amount="9.00")
    assert (other.status_code, other.json()["error"]) == (422, "This key belongs to another refund")
    without = payments.post("/refunds", json={"order": 1042, "amount": "8.00"})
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


@pytest.fixture
def warehouse(monkeypatch: pytest.MonkeyPatch) -> Iterator[httpx.Client]:
    monkeypatch.setattr(Warehouse, "delay", 0.5)
    with running(Warehouse(port=0)) as client:
        yield client


def ship(warehouse: httpx.Client, reference: str, order: int = 1042) -> httpx.Response:
    return warehouse.post("/shipments", json={"order": order, "reference": reference})


def test_the_warehouse_ships_twice_if_you_ask_twice(warehouse: httpx.Client) -> None:
    assert ship(warehouse, "a", order=1043).json() == {"id": "p1", "order": 1043, "reference": "a"}
    assert ship(warehouse, "b").json()["id"] == "p2"
    assert ship(warehouse, "b").json()["id"] == "p3"
    no = ship(warehouse, "c", order=1044)
    assert (no.status_code, no.json()["error"]) == (422, "The mug of order 1044 is sold out")


def test_the_warehouse_can_be_asked(warehouse: httpx.Client) -> None:
    for reference, order in (("a", 1043), ("b", 1042), ("c", 1042)):
        ship(warehouse, reference, order)

    def found(question: str) -> list[str]:
        return [parcel["id"] for parcel in warehouse.get(question).json()]

    assert found("/") == ["p1", "p2", "p3"]
    assert found("/?reference=b") == ["p2"]
    assert found("/?order=1042") == ["p2", "p3"]
    assert found("/?reference=b&order=1043") == found("/?reference=d") == found("/?mug=blue") == []


def test_a_slow_request_arrives_when_nobody_waits_any_more(warehouse: httpx.Client) -> None:
    warehouse.timeout = 0.2
    assert "0.5 seconds" in warehouse.post("/delay-next-request").json()
    with pytest.raises(httpx.ReadTimeout):
        ship(warehouse, "a")

    assert ship(warehouse, "b").json()["id"] == "p1"  # the others aren't late
    assert warehouse.get("/?reference=a").json() == []  # not yet
    for _ in range(100):
        if warehouse.get("/?reference=a").json():
            break
        time.sleep(0.02)
    assert [parcel["reference"] for parcel in warehouse.get("/").json()] == ["b", "a"]


def test_the_email_service_sends_every_email_it_gets() -> None:
    with running(Emails(port=0)) as emails:
        for order in (1043, 1042, 1042):
            assert emails.post("/emails", json={"order": order, "text": "Hi"}).status_code == 200
        no = emails.post("/emails", json={"order": 1044, "text": "Hi"})
        assert (no.status_code, no.json()["error"]) == (
            422,
            "Nobody knows the customer's address for order 1044",
        )
        assert emails.get("/").json() == [
            {"id": "e1", "order": 1043, "text": "Hi"},
            {"id": "e2", "order": 1042, "text": "Hi"},
            {"id": "e3", "order": 1042, "text": "Hi"},
        ]
