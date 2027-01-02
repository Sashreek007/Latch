from collections.abc import Awaitable, Callable
from datetime import date, timedelta
from decimal import Decimal
from typing import Any, Literal

import pytest
from psycopg import AsyncConnection
from pydantic import JsonValue

from latch.core.actions import Found, NotFound
from latch.core.events import Hold
from latch.core.money import NOTHING, Money, usd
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


@tool(kind="local")
async def add_note(connection: AsyncConnection, order: int) -> str:
    return ""


@tool(kind="keyed", key_lifetime=timedelta(hours=23))
async def pay(key: str, order: int) -> str:
    return ""


async def was_it_sent(key: str, to: str) -> Found | NotFound:
    return NotFound()


@tool(kind="lookup", lookup=was_it_sent, late_window=timedelta(minutes=1))
async def send_parcel(key: str, to: str) -> str:
    return ""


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


SETTINGS: dict[str, Any] = {
    "key_lifetime": timedelta(hours=23),
    "lookup": was_it_sent,
    "late_window": timedelta(minutes=1),
}


@pytest.mark.parametrize(
    ("kind", "function", "needs"),
    [
        ("read", count_mugs, []),
        ("blind", send_email, []),
        ("local", add_note, []),
        ("keyed", pay, ["key_lifetime"]),
        ("lookup", send_parcel, ["lookup", "late_window"]),
    ],
)
def test_each_kind_needs_its_own_settings(kind: Any, function: Tool, needs: list[str]) -> None:
    right = {name: SETTINGS[name] for name in needs}
    label = tool(kind=kind, **right)(function.function)
    assert label.kind == kind
    assert {name: getattr(label, name) for name in SETTINGS} == {
        **dict.fromkeys(SETTINGS),
        **right,
    }

    for name in SETTINGS:
        if name in needs:
            wrong = {other: value for other, value in right.items() if other != name}
            problem = f"{function.name} is '{kind}', so it needs a {name}="
        else:
            wrong = {**right, name: SETTINGS[name]}
            problem = f"{function.name} is '{kind}', so it can't have a {name}"
        with pytest.raises(ValueError, match=problem):
            tool(kind=kind, **wrong)(function.function)


def test_a_lookup_function_gets_the_same_arguments() -> None:
    async def other_name(key: str, who: str) -> Found | NotFound:
        return NotFound()

    async def other_type(key: str, to: int) -> Found | NotFound:
        return NotFound()

    async def one_more(key: str, to: str, day: date) -> Found | NotFound:
        return NotFound()

    for lookup in (other_name, other_type, one_more):
        problem = f"{lookup.__name__} needs the same arguments as send_parcel"
        with pytest.raises(ValueError, match=problem):
            tool(kind="lookup", lookup=lookup, late_window=timedelta(1))(send_parcel.function)


@pytest.mark.parametrize(
    ("label", "first"), [(add_note, "connection"), (pay, "key"), (send_parcel, "key")]
)
def test_the_model_never_hears_about_what_latch_hands_over(label: Tool, first: str) -> None:
    [name] = label.arguments.model_fields
    assert name in ("order", "to")
    with pytest.raises(WrongRequest, match=f"{first}: Extra inputs are not permitted"):
        label.check({first: "mine"})


@pytest.mark.parametrize(
    ("kind", "begins"),
    [
        ("local", "`connection: AsyncConnection`"),
        ("keyed", "`key: str`"),
        ("lookup", "`key: str`"),
    ],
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
            tool(
                kind=kind,
                key_lifetime=timedelta(1) if kind == "keyed" else None,
                lookup=was_it_sent if kind == "lookup" else None,
                late_window=timedelta(1) if kind == "lookup" else None,
            )(function)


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


ONE_DOLLAR = usd("1.00")


@tool(kind="blind")
async def give(order: int, amount: Money, tip: Money = ONE_DOLLAR) -> str:
    return ""


async def give_one(order: int, amount: Money) -> str:
    return ""


def test_the_model_writes_dollars_and_the_tool_gets_money() -> None:
    assert give.check({"order": 1042, "amount": "220.00"}) == {
        "order": 1042,
        "amount": 220_000_000,
        "tip": 1_000_000,
    }
    assert give.check({"order": 1, "amount": "8", "tip": "0.50"})["tip"] == 500_000


def test_says_what_the_model_may_write() -> None:
    @tool(kind="keyed", key_lifetime=timedelta(hours=1))
    async def pay(key: str, order: int, amount: Money, note: str = "") -> str:
        """Pay somebody.

        Ask first.
        """
        return key

    described = pay.describe()
    assert (described.name, described.description) == ("pay", "Pay somebody.\n\nAsk first.")
    properties = described.arguments["properties"]
    assert isinstance(properties, dict)
    assert list(properties) == ["order", "amount", "note"]  # the model doesn't hear about the key
    assert described.arguments["required"] == ["order", "amount"]
    assert described.arguments["additionalProperties"] is False
    amount = properties["amount"]
    assert isinstance(amount, dict)
    assert (amount["type"], amount["description"]) == ("string", 'US dollars, like "8.50"')


def test_a_tool_says_what_it_costs() -> None:
    pays = tool(kind="blind", spends="tips")(give_one)
    assert pays.cost(pays.check({"order": 1042, "amount": "8.50"})) == Hold(
        budget="tips", amount=usd("8.50")
    )
    assert give.cost(give.check({"order": 1042, "amount": "8.50"})) is None


def test_a_tool_says_when_it_needs_a_yes() -> None:
    careful = tool(kind="blind", ask_above=usd("50"))(give_one)
    fine = careful.check({"order": 1042, "amount": "50.00"})
    assert careful.needs_yes(fine) is None
    reason = "give_one is about $50.01. Above $50.00, a person has to say yes"
    above = careful.check({"order": 1042, "amount": "50.01"})
    assert careful.needs_yes(above) == reason
    assert tool(kind="blind", spends="tips")(give_one).needs_yes({"amount": usd("999")}) is None
    always = tool(kind="blind", ask_above=NOTHING)(give_one)
    assert always.needs_yes(fine) is not None


def test_what_a_tool_costs_has_to_be_clear() -> None:
    for function in (give.function, count_mugs.function):  # two amounts, and none
        needs = "so it needs one argument with Money"
        with pytest.raises(ValueError, match=f"{function.__name__} has ask_above=..., {needs}"):
            tool(kind="blind", ask_above=usd("50"))(function)
        problem = f"{function.__name__} has spends=..., {needs}"
        with pytest.raises(ValueError, match=problem):
            tool(kind="blind", spends="tips")(function)

    async def note(connection: AsyncConnection, amount: Money) -> str:
        return ""

    with pytest.raises(ValueError, match="note is 'local', so it can't spend a budget"):
        tool(kind="local", spends="tips")(note)


@pytest.mark.parametrize(
    ("amount", "problem"),
    [
        ("about 20", 'amount: .*Write dollars like "8.50"'),
        (220, "amount: Input should be a valid string"),  # dollars, or millionths?
        (8.5, "amount: Input should be a valid string"),
        (None, "amount: Input should be a valid string"),
    ],
)
def test_an_unclear_amount_goes_back_to_the_model(amount: JsonValue, problem: str) -> None:
    with pytest.raises(WrongRequest, match=f"give.*{problem}"):
        give.check({"order": 1042, "amount": amount})


def test_money_cant_be_hidden_in_another_type() -> None:
    async def maybe(amount: Money | None) -> str:
        return ""

    async def many(order: int, amount: dict[str, list[Money]]) -> str:
        return ""

    for function in (maybe, many):
        problem = f"{function.__name__} can only use Money alone, for amount"
        with pytest.raises(ValueError, match=problem):
            tool(kind="blind")(function)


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
