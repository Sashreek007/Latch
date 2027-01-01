from typing import Any

import pytest

from latch.tools.tool import tool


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


def test_a_tool_has_its_own_name_and_kind() -> None:
    assert (send_email.name, send_email.kind) == ("send_email", "blind")
    assert (count_mugs.name, count_mugs.kind) == ("count_mugs", "read")


def test_the_description_is_what_you_wrote_below_the_function() -> None:
    assert send_email.description == "Write to a customer.\n\nOnly once for each order."
    assert count_mugs.description == ""


async def test_a_tool_still_works_like_a_function() -> None:
    assert await send_email("Ada", text="Hello") == "Sent to Ada: Hello"
    assert await count_mugs() == "12"


@pytest.mark.parametrize("kind", ["read", "local", "keyed", "blind"])
def test_four_kinds_need_nothing_else(kind: Any) -> None:
    assert tool(kind=kind)(count_mugs.function).kind == kind
    with pytest.raises(ValueError, match=f"count_mugs has .* its kind is '{kind}'"):
        tool(kind=kind, lookup=was_it_sent)(count_mugs.function)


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
