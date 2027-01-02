"""What of a page a watch compares (#1125): never whether the page changed, which it always may, but whether the place
did that says how it stands. Core answers by itself only for a price, and only while the page's own data and the lines a
person sees agree; the data may be old. Whenever they do not, or it cannot tell, the lines are compared and the model is
asked. All of a page here is a stranger's text."""

from __future__ import annotations

import hashlib
import json
import re
from collections import Counter
from collections.abc import Iterable, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass, field, replace
from typing import Literal, NamedTuple

from ..links.price import Own
from ..payments import written_numbers

What = Literal["price", "stock", "words"]
Nothing = Literal["no price", "no stock"]  # why a page gives a watch nothing to hold on to
NEAR = 5  # lines before and after a line of the place
MOST_LINES = 3
_NUMBER = re.compile(r"\d(?:[\d.,'\u2019\u00a0\u202f ]*\d)?")
_PERCENT = re.compile(r"[-+\u2212]?\s?\d+(?:[.,]\d+)?\s?%")


@dataclass(frozen=True)
class Page:
    lines: tuple[str, ...] = field(repr=False)
    own: Own | None


@dataclass(frozen=True)
class Place:
    """`lines`: what says how it stands, none when the page says nothing of it yet. `around`: the marks of the lines
    beside them. `own`: the data's price, only when one of the lines gives it too; of a stock, the data's word alone.
    `times`: how often each line stood on the page, 0 when it stands there no more and nothing else says it. `stood`:
    the marks of what stood near, further than beside: no such line has come there since."""

    lines: tuple[str, ...] = field(repr=False)
    around: frozenset[str] = field(repr=False)
    own: Own | None
    times: tuple[int, ...] = ()
    stood: frozenset[str] = field(default=frozenset(), repr=False)

    def kept(self) -> str:
        own = None if self.own is None else [self.own.price, self.own.currency, self.own.there]
        kept = {"around": sorted(self.around), "stood": sorted(self.stood), "times": self.times, "own": own}
        return json.dumps({"lines": self.lines, **kept}, ensure_ascii=False)

    @classmethod
    def read(cls, kept: str) -> Place:
        said = json.loads(kept)
        own = None if said["own"] is None else Own(*said["own"])
        near = frozenset(said["around"]), own, tuple(said["times"]), frozenset(said["stood"])
        return cls(tuple(said["lines"]), *near)


@dataclass(frozen=True)
class Found:
    """`moved`: nothing they wait for, but `place` is another one now. `ask`: `new` are the lines to judge, by their
    number on the page, those in the place first: the ones never seen before, and the ones that came there from
    elsewhere. `beside`: the others that stand there now, none when nobody can say where it is."""

    kind: Literal["same", "moved", "so", "ask"]
    place: Place
    new: tuple[int, ...] = ()
    near: int = 0  # how many of them, the first ones, stand in the place
    beside: tuple[int, ...] = ()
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


def prices(line: str, about: float) -> set[str]:
    """Its sums of money; when it names none, the numbers that may be a price like `about`, as "now only 199" is."""
    return sums(line) or {number for number in numbers(line) if about / 10 <= float(number) <= about}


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


def after(found: Found, page: Page, named: Sequence[int], what: What) -> Place:
    """The place once a run has said "not yet": the lines it named, else those that stand there yet. When nothing says
    it any more, the place is where it was, and whatever comes there asks."""
    place = found.place
    marked = [mark(line) for line in page.lines]
    stands = [marked.index(one) for one in map(mark, place.lines) if one in marked]
    for chosen in (named, stands):
        if chosen and isinstance(now := place_of(page, chosen, what), Place):
            return now
    there = frozenset(marked[at] for at in (*found.new[: found.near], *found.beside))
    return replace(place, times=(0,) * len(place.lines), stood=place.stood | there)


def compare(what: What, place: Place, seen: AbstractSet[str], page: Page, below: float | None) -> Found:
    """`seen`: the marks of the lines that were judged before. `below`: a price under this is what they wait for."""
    marked = [mark(line) for line in page.lines]
    count = Counter(marked)
    wanted = [mark(line) for line in place.lines]
    stands = [at for at, one in enumerate(marked) if one in wanted]
    lost = any(count[one] < times for one, times in zip(wanted, place.times, strict=False))
    region = _region(place, marked, stands, lost)
    unseen = [at for at, one in enumerate(marked) if one not in seen]
    # a low price was there already and did not count, or nothing says how it stands: then all that changes there may
    open_ = what != "words" and bool(place.lines) and (not stands or _low(what, place, below))
    came = [
        at
        for at in sorted(region or ())
        if marked[at] not in place.around | place.stood | {*wanted}
        and marked[at] in seen
        and (open_ or lost or (what == "price" and sums(page.lines[at])))
    ]
    near = sorted([*came, *(at for at in unseen if region is None or at in region)])
    new = (*near, *(at for at in unseen if at not in near))
    beside = tuple(at for at in sorted(region or ()) if at not in near and at not in stands)
    turned = (
        what != "words"
        and place.own is not None
        and page.own is not None
        and page.own.there is not None
        and place.own.there is not None
        and page.own.there != place.own.there
    )
    asks = Found("ask", place, new, len(near), beside, turned)
    went = open_ and bool(stands) and not place.around <= count.keys()
    if what == "price" and place.own is not None and region is not None:
        held = Held(place, place.own, below)
        if (found := _by_data(held, page, stands, near, beside, asks)) is not None and not (
            went and found.kind == "same"
        ):
            return found
    if lost or near or went or (what == "stock" and turned) or (what == "words" and new):
        return asks
    return Found("same", _place(page, stands, place.own) if stands else place)


def _low(what: What, place: Place, below: float | None) -> bool:
    """A line of the place gives a price that they would wait for, and it was said that it does not count."""
    if what != "price" or below is None:
        return False
    return any(float(number) < below for line in place.lines for number in prices(line, below))


class Held(NamedTuple):
    place: Place
    own: Own
    below: float | None

    def cheap(self, own: Own) -> bool:
        return self.below is not None and float(own.price) < self.below


def _by_data(
    held: Held, page: Page, stands: Sequence[int], near: Sequence[int], beside: Sequence[int], asks: Found
) -> Found | None:
    """Of a page whose own price a line gave at the last look; None when the two do not agree now, or Core cannot tell.
    It says "so" alone only when the number in that line is another one and nothing else is, on the whole page."""
    own, place = page.own, held.place
    if own is None or not own.price or own.currency != held.own.currency:
        return None
    if any(prices(page.lines[at], float(own.price)) - {own.price} for at in near):
        return None
    there_again = held.own.there is False and own.there is not False and held.cheap(own)
    if stands:
        if own.price != held.own.price:
            return None
        now = _place(page, stands, own)
        if there_again or (held.cheap(own) and near):
            return asks
        return Found("same" if now.lines == place.lines and own == held.own else "moved", now)
    giving = [at for at in near if own.price in numbers(page.lines[at])]
    as_before = {_but_numbers(line) for line in place.lines}
    if not giving or any(
        numbers(page.lines[at]) != {own.price} or _but_numbers(page.lines[at]) not in as_before for at in giving
    ):
        return None
    now = _place(page, giving[:1], own)
    if not held.cheap(own) or own.there is False:
        return Found("moved", now)
    alone = len(marks(page.lines[at] for at in asks.new)) == 1 and place.around <= marks(page.lines)
    if there_again or held.cheap(held.own) or not alone:
        return asks
    return Found("so", now)


def _but_numbers(line: str) -> str:
    """What a line says beside its number: "from" in "from 199 €", and the sign of a footnote too."""
    line = _NUMBER.sub("", _PERCENT.sub("", line)).casefold()
    return "".join(char for char in line if not char.isspace() and char not in "()[]")


def _region(place: Place, marked: Sequence[str], stands: Sequence[int], lost: bool) -> set[int] | None:
    """The numbers of the lines in the place: beside its lines that stand, and when one went, beside the lines that
    stood around. None: nothing says where it is. A line that stands there twice says nothing."""
    found = {at + step for at in stands for step in range(-NEAR, NEAR + 1)}
    if lost or not stands:
        known = [at for at, one in enumerate(marked) if one in place.around and marked.count(one) == 1]
        found |= {at + step for at in known for step in range(-NEAR, NEAR + 1)}
    return {at for at in found if 0 <= at < len(marked)} or None


def _place(page: Page, at: Sequence[int], own: Own | None) -> Place:
    """A line that stands there often has as many places: nobody knows which of them is the thing's."""
    lines = tuple(dict.fromkeys(page.lines[one] for one in at))[:MOST_LINES]
    marked = [mark(line) for line in page.lines]
    own_marks = marks(lines)
    at = [one for one, its in enumerate(marked) if its in own_marks]

    def near(steps: int) -> frozenset[str]:
        there = {one for each in at for one in range(max(0, each - steps), min(len(marked), each + steps + 1))}
        return frozenset(marked[one] for one in there) - own_marks

    return Place(lines, near(NEAR), own, tuple(marked.count(mark(line)) for line in lines), near(2 * NEAR))
