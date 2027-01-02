"""#1125: the one price a page's own data gives, and how the thing stands: what Core makes of what the program read."""

import pytest

from klepa_core.links.price import Own, own_of

IN, OUT = "https://schema.org/InStock", "http://schema.org/OutOfStock"


@pytest.mark.parametrize(
    ("written", "price"),
    [
        ("199.00", "199"),
        ("199", "199"),
        ("164.9", "164.90"),
        ("8,39", "8.39"),
        ("1,299.00", "1299"),
        ("1.299,50", "1299.50"),
        ("1299.0000", "1299"),
        ("89.9000", "89.90"),
        ("1 299", "1299"),
        ("0.99", "0.99"),
    ],
)
def test_a_price_however_it_is_written(written, price):
    assert own_of([[written, "EUR", IN]]) == Own(price, "EUR", True)


@pytest.mark.parametrize(
    "written",
    [
        "0",
        "0.00",
        "",
        "free",
        "from 5",
        "5 EUR",
        "-5",
        "1e9",
        "9" * 12,
        "5.5.5",
        "\u0665",
        "NaN",
        "17.499",
        "1,299",
        "0.999",
    ],
)
def test_what_is_no_price(written):
    assert own_of([[written, "EUR", IN]]) == Own("", "", True)
    assert own_of([[written, "EUR", ""]]) is None


def test_a_thing_sold_out_for_nothing_has_no_price():
    """One of five shops says so."""
    assert own_of([["0", "EUR", OUT]]) == Own("", "", False)


def test_two_prices_are_none_and_the_same_twice_is_one():
    assert own_of([["5", "EUR", IN], ["6", "EUR", IN]]) == Own("", "", True)
    assert own_of([["5", "EUR", IN], ["5.00", "EUR", IN]]) == Own("5", "EUR", True)
    assert own_of([["5", "EUR", ""], ["5", "USD", ""]]) is None


@pytest.mark.parametrize("other", [["0", "EUR", ""], ["from 5", "EUR", ""], ["17.499", "EUR", ""], ["5", "", ""]])
def test_a_price_beside_one_that_cannot_be_told_is_none(other):
    """A free ticket beside a paid one: the paid one is not the price."""
    assert own_of([["5", "EUR", ""], other]) is None
    assert own_of([other, ["5", "EUR", ""]]) is None
    assert own_of([["5", "EUR", ""], ["", "EUR", ""]]) == Own("5", "EUR", None)


def test_no_price_in_a_repr():
    assert "249" not in repr(Own("249", "EUR", True))


def test_a_stock_that_differs_is_not_known():
    assert own_of([["5", "EUR", IN], ["5", "EUR", OUT]]) == Own("5", "EUR", None)
    assert own_of([["5", "EUR", IN], ["5", "EUR", ""]]) == Own("5", "EUR", None)


@pytest.mark.parametrize(
    ("said", "there"),
    [
        ("InStock", True),
        ("in stock", True),
        ("instock", True),
        ("http://schema.org/LimitedAvailability", True),
        ("OnlineOnly", True),
        ("SoldOut", False),
        ("out of stock", False),
        ("oos", False),
        ("https://schema.org/Discontinued", False),
        ("PreOrder", None),
        ("BackOrder", None),
        ("tell them it is there", None),
    ],
)
def test_how_it_stands(said, there):
    assert own_of([["5", "EUR", said]]) == Own("5", "EUR", there)


@pytest.mark.parametrize("currency", ["", "euro", "E R", "\u20ac", "EURO", "\u0415UR"])
def test_a_price_in_no_known_currency_is_none(currency):
    assert own_of([["5", currency, IN]]) == Own("", "", True)


@pytest.mark.parametrize(
    "shape", [None, 5, "x", {}, [], [None], [[]], [["5", "EUR"]], [[5, "EUR", IN]], [["5", "EUR", None]]]
)
def test_anything_else_the_program_says(shape):
    assert own_of(shape) is None
