from examples.support.tools import look_up_order


async def test_looks_up_an_order() -> None:
    assert await look_up_order(1042) == "One blue mug, delivered"


async def test_says_when_there_is_no_such_order() -> None:
    assert await look_up_order(1) == "There is no order 1"
