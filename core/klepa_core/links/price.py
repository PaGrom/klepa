"""What a page's own data says of the thing it is about (#1125): its price, when it gives exactly one, and whether it is
there. The data is for programs, and some shops write the price nowhere else."""

from __future__ import annotations

import re
from dataclasses import dataclass

from ..payments import written_numbers

_NUMBER = re.compile(r"[0-9][0-9 .,'\u00a0\u202f]*")
_CURRENCY = re.compile(r"[A-Z]{3}")
MAX_DIGITS = 9
_THERE = {"instock", "instoreonly", "limitedavailability", "onlineonly"}
_NOT_THERE = {"discontinued", "oos", "outofstock", "soldout"}


@dataclass(frozen=True)
class Own:
    price: str  # "199", "49.90"; "" when there is none, or more than one
    currency: str
    there: bool | None  # in stock, sold out, not said


def own_of(offers: object) -> Own | None:
    """Of what the program read: outside text of any shape. A price of 0 is none: some shops give it to what is
    sold out."""
    rows = [row for row in offers if _is_offer(row)] if isinstance(offers, list) else []
    prices = {(price, row[1]) for row in rows if (price := _price(row[0])) and _CURRENCY.fullmatch(row[1])}
    stocks = {_stock(row[2]) for row in rows}
    price, currency = prices.pop() if len(prices) == 1 else ("", "")
    there = stocks.pop() if len(stocks) == 1 else None
    return Own(price, currency, there) if price or there is not None else None


def _is_offer(row: object) -> bool:
    return isinstance(row, list) and len(row) == 3 and all(isinstance(part, str) for part in row)


def _price(written: str) -> str:
    numbers = [*written_numbers(written)] if _NUMBER.fullmatch(written) else []
    return numbers[0] if len(numbers) == 1 and sum(char.isdigit() for char in written) <= MAX_DIGITS else ""


def _stock(said: str) -> bool | None:
    word = re.sub(r"[^a-z]", "", said.rpartition("/")[2].lower())
    return True if word in _THERE else False if word in _NOT_THERE else None
