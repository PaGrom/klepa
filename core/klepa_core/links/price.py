"""What a page's own data says of the thing it is about (#1125): its price, when it gives exactly one, and whether it is
there. The data is for programs, and some shops write the price nowhere else."""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from ..payments import written_numbers

_NUMBER = re.compile(r"[0-9][0-9 .,'\u00a0\u202f]*")
_ZEROS = re.compile(r"(?<=[0-9]\.[0-9]{2})0{2,}$")  # "1299.0000", as some shops' programs write it
_THREE = re.compile(r"[0-9]+[.,][0-9]{3}")  # thousands for one, a litre's price for another
_CURRENCY = re.compile(r"[A-Z]{3}")
MAX_DIGITS = 9
_THERE = {"instock", "instoreonly", "limitedavailability", "onlineonly"}
_NOT_THERE = {"discontinued", "oos", "outofstock", "soldout"}


@dataclass(frozen=True)
class Own:
    price: str = field(repr=False)  # "199", "49.90"; "" when there is none, or more than one
    currency: str = field(repr=False)
    there: bool | None  # in stock, sold out, not said


def own_of(offers: object) -> Own | None:
    """Of what the program read: outside text of any shape. A price of 0 is none: some shops give it to what is
    sold out. One beside a price that is another, or that cannot be told, is not the price: a free ticket and a paid."""
    rows = [row for row in offers if _is_offer(row)] if isinstance(offers, list) else []
    prices = {_price(row[0], row[1]) for row in rows if row[0]}
    stocks = {_stock(row[2]) for row in rows}
    price, currency = prices.pop() if len(prices) == 1 else ("", "")
    there = stocks.pop() if len(stocks) == 1 else None
    return Own(price, currency, there) if price or there is not None else None


def _is_offer(row: object) -> bool:
    return isinstance(row, list) and len(row) == 3 and all(isinstance(part, str) for part in row)


def _price(written: str, currency: str) -> tuple[str, str]:
    written = _ZEROS.sub("", written)
    if not _NUMBER.fullmatch(written) or _THREE.fullmatch(written) or not _CURRENCY.fullmatch(currency):
        return "", ""
    numbers = [*written_numbers(written)]
    if len(numbers) != 1 or sum(char.isdigit() for char in written) > MAX_DIGITS:
        return "", ""
    return numbers[0], currency


def _stock(said: str) -> bool | None:
    word = re.sub(r"[^a-z]", "", said.rpartition("/")[2].lower())
    return True if word in _THERE else False if word in _NOT_THERE else None
