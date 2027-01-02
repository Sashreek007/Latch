from collections.abc import Awaitable, Callable
from datetime import date, timedelta
from decimal import Decimal
from typing import Any, Literal

import pytest
from psycopg import AsyncConnection
from pydantic import JsonValue

from latch.tools.tool import Tool, WrongRequest, find, tool


@tool(kind="blind")
async def send_email(to: str, text: str) -> str:
    """Write to a customer.

    Only once for each order.
    """
    return f"Sent to {to}: {text}"


@tool(kind="read")
async def count_mugs() -> str:
    return "12"


async def was_it_sent(to: str, text: str) -> bool:
    return True


@tool(kind="blind")
async def refund(
    order: int, amount: Decimal, day: date, why: Literal["broken", "lost"] = "lost"
) -> str:
    return f"{amount} for {order}"


def test_a_tool_has_its_own_name_and_kind() -> None:
    assert (send_email.name, send_email.kind) == ("send_email", "blind")
    assert (count_mugs.name, count_mugs.kind) == ("count_mugs", "read")


def test_the_description_is_what_you_wrote_below_the_function() -> None:
    assert send_email.description == "Write to a customer.\n\nOnly once for each order."
    assert count_mugs.description == ""


async def test_a_tool_still_works_like_a_function() -> None:
    assert await send_email("Ada", text="Hello") == "Sent to Ada: Hello"
    assert await count_mugs() == "12"


@pytest.mark.parametrize("kind", ["read", "blind"])
def test_two_kinds_need_nothing_else(kind: Any) -> None:
    assert tool(kind=kind)(count_mugs.function).kind == kind
    with pytest.raises(ValueError, match=f"count_mugs has .* its kind is '{kind}'"):
        tool(kind=kind, lookup=was_it_sent)(count_mugs.function)


@tool(kind="local")
async def add_note(connection: AsyncConnection, order: int) -> str:
    return ""


@tool(kind="keyed", key_lifetime=timedelta(hours=23))
async def pay(key: str, order: int) -> str:
    return ""


@pytest.mark.parametrize(("label", "first"), [(add_note, "connection"), (pay, "key")])
def test_the_model_never_hears_about_what_latch_hands_over(label: Tool, first: str) -> None:
    assert list(label.arguments.model_fields) == ["order"]
    assert label.check({"order": 1042}) == {"order": 1042}
    with pytest.raises(WrongRequest, match=f"{first}: Extra inputs are not permitted"):
        label.check({"order": 1042, first: "mine"})


@pytest.mark.parametrize(
    ("kind", "begins"), [("local", "`connection: AsyncConnection`"), ("keyed", "`key: str`")]
)
def test_what_latch_hands_over_comes_first(kind: Any, begins: str) -> None:
    async def last(order: int, connection: AsyncConnection, key: str) -> str:
        return ""

    async def swapped(connection: str, key: AsyncConnection) -> str:
        return ""

    async def wrong_type(key: int) -> str:
        return ""

    for function in (last, swapped, wrong_type, count_mugs.function):
        with pytest.raises(
            ValueError, match=f"{function.__name__} is '{kind}'.* begin with {begins}"
        ):
            tool(kind=kind, key_lifetime=timedelta(1) if kind == "keyed" else None)(function)


def test_a_tool_with_a_key_says_how_long_it_lasts() -> None:
    assert pay.key_lifetime == timedelta(hours=23)
    with pytest.raises(ValueError, match="pay .* key_lifetime="):
        tool(kind="keyed")(pay.function)
    with pytest.raises(ValueError, match="count_mugs has a key lifetime, but its kind is 'read'"):
        tool(kind="read", key_lifetime=timedelta(1))(count_mugs.function)


def test_a_lookup_tool_says_how_to_ask() -> None:
    label = tool(kind="lookup", lookup=was_it_sent)(send_email.function)
    assert (label.kind, label.lookup) == ("lookup", was_it_sent)
    with pytest.raises(ValueError, match="send_email .* lookup="):
        tool(kind="lookup")(send_email.function)


def test_a_tool_cant_be_called_model() -> None:
    async def model() -> str:
        return "That name means asking the model"

    with pytest.raises(ValueError, match="'model'"):
        tool(kind="read")(model)


@pytest.mark.parametrize("kind", ["raed", "Read", "", None])
def test_any_other_kind_is_refused(kind: Any) -> None:
    with pytest.raises(ValueError, match="count_mugs .* read, local, keyed, lookup, blind"):
        tool(kind=kind)(count_mugs.function)


REFUND: dict[str, JsonValue] = {"order": 1042, "amount": "8.50", "day": "2027-01-01"}


def test_arguments_get_the_types_of_the_function() -> None:
    right = {"order": 1042, "amount": Decimal("8.50"), "day": date(2027, 1, 1)}
    assert refund.check(REFUND) == {**right, "why": "lost"}
    assert refund.check({**REFUND, "why": "broken"}) == {**right, "why": "broken"}
    assert count_mugs.check({}) == {}


@pytest.mark.parametrize(
    ("wrong", "problem"),
    [
        ({"order": "blue"}, "order: Input should be a valid integer"),
        ({"order": "1042"}, "order: Input should be a valid integer"),
        ({"order": True}, "order: Input should be a valid integer"),
        ({"day": "soon"}, "day: Input should be a valid date"),
        ({"why": "ugly"}, "why: Input should be 'broken' or 'lost'"),
        ({"color": "red"}, "color: Extra inputs are not permitted"),
        ({"order": "blue", "day": 5.5}, "order: .*; day: "),
        ({"why": "l�st"}, "�"),
        ({"l�st": 1}, "�"),
    ],
)
def test_wrong_arguments_are_explained(wrong: dict[str, JsonValue], problem: str) -> None:
    with pytest.raises(WrongRequest, match=f"refund.*{problem}"):
        refund.check({**REFUND, **wrong})


def test_a_missing_argument_is_explained() -> None:
    with pytest.raises(WrongRequest, match="refund.*order: Field required; day: Field required"):
        refund.check({"amount": 8.5})


def test_finds_a_tool_by_its_name() -> None:
    tools = [send_email, refund, count_mugs]
    assert find(tools, "refund") is refund
    with pytest.raises(WrongRequest, match="'refnud'.* send_email, refund, count_mugs"):
        find(tools, "refnud")


async def no_type(order) -> str:  # pyright: ignore
    return ""


async def any_number(*orders: int) -> str:
    return ""


async def no_name(order: int, /) -> str:
    return ""


@pytest.mark.parametrize("function", [no_type, any_number, no_name])  # pyright: ignore
def test_each_argument_needs_a_name_and_a_type(function: Callable[..., Awaitable[str]]) -> None:
    with pytest.raises(ValueError, match=f"{function.__name__} .* order"):
        tool(kind="read")(function)
