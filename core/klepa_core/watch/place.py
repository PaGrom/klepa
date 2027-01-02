"""What of a page a watch compares (#1125): never whether the page changed, which it always may, but whether the place
did that says how it stands. Core answers by itself only for a price, and only while the page's own data and the lines a
person sees agree; the data may be old. Whenever they do not, or it cannot tell, the lines are compared and the model is
asked. All of a page here is a stranger's text."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass, field
from typing import Literal

from ..links.price import Own
from ..payments import written_numbers

What = Literal["price", "stock", "words"]
Nothing = Literal["no price", "no stock"]  # why a page gives a watch nothing to hold on to
NEAR = 5  # lines before and after a line of the place
MOST_LINES = 3
_PERCENT = re.compile(r"[-+\u2212]?\s?\d+(?:[.,]\d+)?\s?%")


@dataclass(frozen=True)
class Page:
    lines: tuple[str, ...] = field(repr=False)
    own: Own | None


@dataclass(frozen=True)
class Place:
    """`lines`: what says how it stands, none when the page says nothing of it yet. `around`: the marks of the lines
    beside them. `own`: the data's price, only when one of the lines gives it too; of a stock, the data's word alone."""

    lines: tuple[str, ...] = field(repr=False)
    around: frozenset[str] = field(repr=False)
    own: Own | None

    def kept(self) -> str:
        own = None if self.own is None else [self.own.price, self.own.currency, self.own.there]
        return json.dumps({"lines": self.lines, "around": sorted(self.around), "own": own}, ensure_ascii=False)

    @classmethod
    def read(cls, kept: str) -> Place:
        said = json.loads(kept)
        own = None if said["own"] is None else Own(*said["own"])
        return cls(tuple(said["lines"]), frozenset(said["around"]), own)


@dataclass(frozen=True)
class Found:
    """`moved`: nothing they wait for, but `place` is another one now. `ask`: `new` are the lines never seen before, by
    their place on the page, those beside the place first."""

    kind: Literal["same", "moved", "so", "ask"]
    place: Place
    new: tuple[int, ...] = ()
    near: int = 0  # how many of them, the first ones, stand beside the place
    turned: bool = False  # the stock in the page's data is another one


def mark(line: str) -> str:
    return hashlib.blake2b(" ".join(line.casefold().split()).encode(), digest_size=8).hexdigest()


def marks(lines: Iterable[str]) -> frozenset[str]:
    return frozenset(mark(line) for line in lines)


def numbers(line: str) -> set[str]:
    return set(written_numbers(_PERCENT.sub(" ", line)))


def sums(line: str) -> set[str]:
    """The sums of money in a line; in one without a word each number may be one, as some shops write no currency."""
    line = _PERCENT.sub(" ", line)
    found = written_numbers(line)
    bare = not any(char.isalpha() for char in line)
    return {number for number, money in found.items() if money or bare}


def place_of(page: Page, chosen: Sequence[int], what: What) -> Place | Nothing:
    """`chosen`: the lines that say how it stands now. A price or a stock that no line shows is not held on to, though
    the page's data may have one."""
    at = list(dict.fromkeys(chosen))[:MOST_LINES]
    if what == "stock":
        if not at:
            return "no stock"
        there = None if page.own is None else page.own.there
        return _place(page, at, None if there is None else Own("", "", there))
    if what == "price":
        if not any(numbers(page.lines[one]) for one in at):
            return "no price"
        if page.own is not None and page.own.price:
            for one in at:
                if page.own.price in numbers(page.lines[one]):
                    return _place(page, [one], page.own)
    return _place(page, at, None)


def compare(what: What, place: Place, seen: AbstractSet[str], page: Page, below: float | None) -> Found:
    """`seen`: the marks of the lines that were judged before. `below`: a price under this is what they wait for."""
    marked = [mark(line) for line in page.lines]
    wanted = [mark(line) for line in place.lines]
    stands = [at for at, one in enumerate(marked) if one in wanted]
    gone = not set(wanted) <= set(marked)
    new = [at for at, one in enumerate(marked) if one not in seen]
    beside = _beside(place, marked, stands, gone)
    near = new if beside is None else [at for at in new if at in beside]
    if what == "price" and place.own is not None:
        found = _by_data(place, place.own, page, stands, None if beside is None else near, below)
        if found is not None:
            return found
    turned = (
        what == "stock"
        and place.own is not None
        and page.own is not None
        and page.own.there not in (None, place.own.there)
    )
    if gone or turned or near or (what == "words" and new):
        return Found("ask", place, (*near, *(at for at in new if at not in near)), len(near), turned)
    return Found("same", _place(page, stands, place.own) if stands else place)


def _by_data(
    place: Place, held: Own, page: Page, stands: Sequence[int], near: Sequence[int] | None, below: float | None
) -> Found | None:
    """Of a page whose own price the lines gave at the last look; None when they do not agree now, or Core cannot tell.
    `near`: the new lines in the place, None when nobody can say where that is."""
    own = page.own
    if own is None or not own.price or own.currency != held.currency or near is None:
        return None
    if any(sums(page.lines[at]) - {own.price} for at in near):
        return None
    if stands:
        if own.price != held.price:
            return None
        at = stands[0]
    else:
        giving = [at for at in near if own.price in numbers(page.lines[at])]
        if not giving or any(numbers(page.lines[at]) != {own.price} for at in giving):
            return None
        at = giving[0]
    now = _place(page, stands or [at], own)
    cheap = below is not None and float(own.price) < below and own.there is not False
    if cheap and any(one != at for one in near):
        return None  # "sold out" perhaps, and the data does not know it yet
    if cheap and held.there is False:
        return Found("ask", place)  # there again, by the data's word alone
    if cheap:
        return Found("so", now)
    return Found("same" if now.lines == place.lines and own == held else "moved", now)


def _beside(place: Place, marked: Sequence[str], stands: Sequence[int], gone: bool) -> set[int] | None:
    """Where the place is: beside its lines that stand, and when one is gone, beside the lines that stood around. None:
    none of them stands, nor a line that says where it was. One that stands there twice says nothing."""
    found = {at + step for at in stands for step in range(-NEAR, NEAR + 1)}
    if gone:
        known = [at for at, one in enumerate(marked) if one in place.around and marked.count(one) == 1]
        if known:
            found |= set(range(min(known) - NEAR, max(known) + NEAR + 1))
    return found or None


def _place(page: Page, at: Sequence[int], own: Own | None) -> Place:
    lines = tuple(dict.fromkeys(page.lines[one] for one in at))[:MOST_LINES]
    beside = {
        page.lines[one] for near in at for one in range(max(0, near - NEAR), near + NEAR + 1) if one < len(page.lines)
    }
    return Place(lines, marks(beside) - marks(lines), own)
