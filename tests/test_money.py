"""Money is a whole number, and the model writes it as text."""

import pytest

from latch.core.money import Money, in_dollars, usd


@pytest.mark.parametrize(
    ("text", "millionths"),
    [
        ("220.00", 220_000_000),
        ("220", 220_000_000),
        ("8.50", 8_500_000),
        ("8.5", 8_500_000),  # fifty cents, not five
        ("8.05", 8_050_000),
        ("0.01", 10_000),
        ("0", 0),
        ("999999999.99", 999_999_999_990_000),
    ],
)
def test_text_becomes_a_whole_number(text: str, millionths: int) -> None:
    assert usd(text) == millionths


@pytest.mark.parametrize(
    "text",
    [
        "",
        "about 20",
        "$20",
        "20 dollars",
        "1,000",  # a thousand, or one?
        "20.",
        ".50",
        "20.005",  # nobody can pay half a cent
        "-20",
        "+20",
        "1e3",
        "2_0",
        " 20",
        "20\n",
        "20\n30",
        "٢٠",  # also digits, but not ours
        "1000000000",
    ],
)
def test_anything_unclear_is_refused(text: str) -> None:
    with pytest.raises(ValueError, match='Write dollars like "8.50"'):
        usd(text)


@pytest.mark.parametrize(
    ("millionths", "text"),
    [
        (220_000_000, "220.00"),
        (8_500_000, "8.50"),
        (8_050_000, "8.05"),
        (400, "0.0004"),  # a call to the model can be that cheap
        (1, "0.000001"),
        (1_230_000, "1.23"),
        (1_234_500, "1.2345"),
        (0, "0.00"),
    ],
)
def test_a_whole_number_becomes_text_again(millionths: int, text: str) -> None:
    assert in_dollars(Money(millionths)) == text


def test_ten_cents_and_twenty_cents_are_thirty_cents() -> None:
    assert 0.1 + 0.2 != 0.3  # that's why
    assert usd("0.10") + usd("0.20") == usd("0.30")


def test_every_amount_of_cents_stays_the_same() -> None:
    for cents in range(100_000):
        text = f"{cents // 100}.{cents % 100:02}"
        assert usd(text) == cents * 10_000
        assert in_dollars(usd(text)) == text
