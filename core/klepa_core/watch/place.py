"""What of a page a watch compares (#1125): never whether the page changed, which it always may, but whether the place
did that says how it stands. Core answers by itself only for a price, and only while the page's own data and the lines a
person sees agree; the data may be old. Whenever they do not, or it cannot tell, the lines are compared and the model is
asked. All of a page here is a stranger's text."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable, Mapping, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass, field, replace
from itertools import zip_longest
from typing import Literal

from ..links.choose import names_a_day
from ..links.price import Own
from ..payments import written_numbers

Away = tuple[int, ...]  # how far the lines that say the same are, the nearest first
What = Literal["price", "stock", "words"]
Nothing = Literal["no price", "no stock"]  # why a page gives a watch nothing to hold on to
NEAR = 5  # lines before and after a line of the place
MOST_LINES = 3
JUDGED = 50  # surroundings that are remembered
FAR = 1_000_000
TICKS = 3  # a line of the same words with so many other numbers, all judged, is a clock or a counter
MOST_TICKS = 200
_NUMBER = re.compile(r"\d(?:[\d.,'\u2019\u00a0\u202f ]*\d)?")
_PERCENT = re.compile(r"[-+\u2212]?\s?\d+(?:[.,]\d+)?\s?%")


@dataclass(frozen=True)
class Page:
    lines: tuple[str, ...] = field(repr=False)
    own: Own | None


@dataclass(frozen=True)
class Spot:
    """A line that says how it stands, and by what it is found again where it stood: its neighbours, each by how many
    lines after it (before it: below 0) and by its mark. Those are kept that stand on the page once, if any do."""

    line: str = field(repr=False)
    beside: tuple[tuple[int, str], ...] = field(repr=False)


@dataclass(frozen=True)
class Place:
    """`spots`: none when the page says nothing of it yet. `own`: the data's price, only when the line gives it too; of
    a stock, the data's word alone. `near`: the marks of what stood near at the last look, further than beside; `stood`:
    of all that ever did, which was judged or meant nothing, with how many lines away each was at the nearest.
    `judged`: the surroundings a run has said "not yet" of.
    `ticks`: by a line's words without its numbers, how many such lines were judged. `rest`: the mark of the whole page
    but for the place's own lines."""

    spots: tuple[Spot, ...] = ()
    own: Own | None = None
    near: frozenset[str] = field(default=frozenset(), repr=False)
    stood: Mapping[str, Away] = field(default_factory=dict, repr=False)
    judged: tuple[str, ...] = field(default=(), repr=False)
    ticks: tuple[tuple[str, int], ...] = field(default=(), repr=False)
    rest: str = field(default="", repr=False)

    @property
    def lines(self) -> tuple[str, ...]:
        return tuple(spot.line for spot in self.spots)

    def kept(self) -> str:
        return json.dumps(
            {
                "spots": [[spot.line, spot.beside] for spot in self.spots],
                "own": None if self.own is None else [self.own.price, self.own.currency, self.own.there],
                "near": sorted(self.near),
                "stood": dict(self.stood),
                "judged": self.judged,
                "ticks": self.ticks,
                "rest": self.rest,
            },
            ensure_ascii=False,
        )

    @classmethod
    def read(cls, kept: str) -> Place:
        said = json.loads(kept)
        return cls(
            tuple(Spot(line, tuple((step, one) for step, one in beside)) for line, beside in said["spots"]),
            None if said["own"] is None else Own(*said["own"]),
            frozenset(said["near"]),
            {one: tuple(aways) for one, aways in said["stood"].items()},
            tuple(said["judged"]),
            tuple((form, times) for form, times in said["ticks"]),
            said["rest"],
        )


@dataclass(frozen=True)
class Found:
    """`moved`: nothing they wait for, but `place` is another one now. `ask`: `new` are the lines to judge, by their
    number on the page, those in the place first: the ones never seen before, and the ones that came there from
    elsewhere. `stands`: the lines of the place that are there yet. `beside`: the others that stand there now, none when
    nobody can say where it is. `digest`: of all that, so that the same is judged once."""

    kind: Literal["same", "moved", "so", "ask"]
    place: Place
    new: tuple[int, ...] = ()
    near: int = 0  # how many of them, the first ones, stand in the place
    stands: tuple[int, ...] = ()
    beside: tuple[int, ...] = ()
    turned: bool = False  # the stock in the page's data is another one
    digest: str = ""
    below: float | None = None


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
    the page's data may have one. What stands around them now is known to be no news."""
    at, own = list(dict.fromkeys(chosen))[:MOST_LINES], None
    if what == "stock":
        if not at:
            return "no stock"
        own = Own("", "", page.own.there) if page.own is not None and page.own.there is not None else None
    if what == "price":
        if not any(numbers(page.lines[one]) for one in at):
            return "no price"
        if page.own is not None and page.own.price:
            giving = [one for one in at if page.own.price in numbers(page.lines[one])]
            at, own = (giving[:1], page.own) if giving else (at, None)
    return _judged(_place(page, at, own), page, None)


def after(found: Found, page: Page, named: Sequence[int], what: What, shown: Sequence[int] | None = None) -> Place:
    """The place once a run has said "not yet": the lines it named, else those that stand there yet. When nothing says
    it any more, the place is where it was, and whatever comes there asks."""
    marked = [mark(line) for line in page.lines]
    region = _region(found.place, marked, [spot_at(one, marked) for one in found.place.spots]) or {}
    ticks = dict(found.place.ticks)
    forms = [_form(page.lines[at], found.below) for at in found.new]
    for at, form in zip(found.new, forms, strict=True):  # a clock is one line at each look, a programme is many
        if form is not None and forms.count(form) == 1 and (shown is None or at in shown):
            ticks[form] = ticks.pop(form, 0) + 1
    was = replace(
        found.place,
        stood=_nearest(found.place.stood, _aways(marked, region)),
        judged=(*found.place.judged, found.digest)[-JUDGED:],
        ticks=tuple(ticks.items())[-MOST_TICKS:],
    )
    for chosen in (named, found.stands):
        if chosen and isinstance(now := place_of(page, chosen, what), Place):
            kept = [one for one in chosen if page.lines[one] in now.lines]
            return _judged(_place(page, kept, now.own, was, found.below), page, found.below)
    return _judged(was, page, found.below)


def _judged(place: Place, page: Page, below: float | None) -> Place:
    """The place, and what stands around it now is known to be no news."""
    marked = [mark(line) for line in page.lines]
    region = _region(place, marked, [spot_at(one, marked) for one in place.spots])
    digest = _digest(page, _told(place, page, below), region)
    return replace(place, judged=(*place.judged, digest)[-JUDGED:])


def compare(what: What, place: Place, seen: AbstractSet[str], page: Page, below: float | None) -> Found:
    """`seen`: the marks of the lines that were judged before. `below`: a price under this is what they wait for."""
    marked = [mark(line) for line in page.lines]
    own_marks = {mark(line) for line in place.lines}
    place = replace(
        place, stood={one: away for one, away in place.stood.items() if one in seen}
    )  # of a line never seen it says nothing
    spots = [spot_at(spot, marked) for spot in place.spots]
    stands = tuple(at for at in spots if at is not None)
    lost = None in spots
    region = _region(place, marked, spots) or {}
    there = sorted(region)
    told = _told(place, page, below)
    unseen = [at for at, one in enumerate(marked) if one not in seen and told[at] == one]
    low = _low(what, place, below)
    nearer = _nearer(place.stood, _aways(marked, region))
    came = [
        at
        for at in there
        if marked[at] in seen - own_marks
        and (marked[at] not in place.stood or (marked[at] in nearer and _gives_low(page.lines[at], what, below)))
        and told[at] == marked[at]
        and (lost or low or (what == "price" and sums(page.lines[at])))
    ]
    near = sorted([*came, *(at for at in unseen if not region or at in region)])
    data = page.own is not None and place.own is not None
    turned = data and None not in (page.own.there, place.own.there) and page.own.there != place.own.there  # type: ignore[union-attr]
    asks = Found(
        "ask",
        place,
        (*near, *(at for at in unseen if at not in near)),
        len(near),
        stands,
        tuple(at for at in there if at not in near and at not in stands),
        turned and what != "words",
        _digest(page, told, region),
        below,
    )
    judged = asks.digest in place.judged
    # a low price was there already and did not count: then whatever changes around it may be what was missing
    stirred = low and not judged
    if what == "price" and place.own is not None and region:
        found = _by_data(place, place.own, page, marked, asks, below)
        if found is not None and not (stirred and found.kind == "same"):
            return found
        # both give a lower price, but the old line stands yet: crossed out, it may be
        stirred = stirred or (not judged and _both(place.own, page, there, below))
    if near or (what == "words" and unseen):
        return asks
    if (lost or stirred or (what == "stock" and turned)) and not judged:
        return asks
    if lost or not stands:
        return Found("same", place)
    return Found("same", _place(page, stands, place.own, place, below))


def _low(what: What, place: Place, below: float | None) -> bool:
    """A line of the place gives a price that they would wait for, and it was said that it does not count."""
    return any(_gives_low(line, what, below) for line in place.lines)


def _gives_low(line: str, what: What, below: float | None) -> bool:
    return what == "price" and below is not None and any(float(number) < below for number in prices(line, below))


def _both(held: Own, page: Page, there: Iterable[int], below: float | None) -> bool:
    own = page.own
    if own is None or not own.price or own.price == held.price or below is None or float(own.price) >= below:
        return False
    return any(own.price in numbers(page.lines[at]) for at in there)


def _nearer(stood: Mapping[str, Away], more: Mapping[str, Away]) -> set[str]:
    """Of the lines that stood there: those of which one is nearer now than ever, or one more is there."""
    return {
        one
        for one, now in more.items()
        if one in stood and any(a < b for a, b in zip_longest(now, stood[one], fillvalue=FAR))
    }


def _nearest(stood: Mapping[str, Away], more: Mapping[str, Away]) -> dict[str, Away]:
    both = {one: zip_longest(stood.get(one, ()), more.get(one, ()), fillvalue=FAR) for one in {**stood, **more}}
    return {one: tuple(min(pair) for pair in pairs) for one, pairs in both.items()}


def _aways(marked: Sequence[str], lines: Mapping[int, int]) -> dict[str, Away]:
    found: dict[str, list[int]] = {}
    for at, away in sorted(lines.items(), key=lambda each: each[1]):
        found.setdefault(marked[at], []).append(away)
    return {one: tuple(aways) for one, aways in found.items()}


def _by_data(
    place: Place, held: Own, page: Page, marked: Sequence[str], asks: Found, below: float | None
) -> Found | None:
    """Of a page whose own price the line gave at the last look; None when the two do not agree now, or Core cannot
    tell. It says "so" alone only when the number in that line is another one and nothing else is, on the whole page."""

    def cheap(own: Own) -> bool:
        return below is not None and float(own.price) < below

    own, near = page.own, asks.new[: asks.near]
    if own is None or not own.price or own.currency != held.currency:
        return None
    if any(prices(page.lines[at], float(own.price)) - {own.price} for at in near):
        return None
    there_again = held.there is False and own.there is not False and cheap(own)
    if asks.stands:
        if own.price != held.price:
            return None
        if there_again or (cheap(own) and near):
            return asks
        now = _place(page, asks.stands, own, place, below)
        return Found("same", now) if own == held else Found("moved", _judged(now, page, below))
    came = [at for at in (*near, *asks.beside) if marked[at] not in place.near]
    giving = [at for at in came if own.price in numbers(page.lines[at])]
    as_before = {_but_numbers(line) for line in place.lines}
    if not giving or any(
        numbers(page.lines[at]) != {own.price} or _but_numbers(page.lines[at]) not in as_before for at in giving
    ):
        return None
    now = _place(page, giving[:1], own, place, below)
    if not cheap(own) or own.there is False:
        return Found("moved", _judged(now, page, below))
    if there_again or cheap(held) or now.rest != place.rest:
        return asks
    return Found("so", now)


def _but_numbers(line: str) -> str:
    """What a line says beside its number: "from" in "from 199 €", and the sign of a footnote too."""
    line = _NUMBER.sub("", _PERCENT.sub("", line)).casefold()
    return "".join(char for char in line if not char.isspace() and char not in "()[]")


def spot_at(spot: Spot, marked: Sequence[str]) -> int | None:
    """Where the line stands now, if it does where it stood: with half of its neighbours, each on its side of it and not
    far, for a line may have come between, and none on the other side. The same words may stand under another thing."""
    own = mark(spot.line)
    stands = {at: _beside_it(spot, marked, at) for at, one in enumerate(marked) if one == own}
    best = max(stands, key=lambda at: stands[at], default=None)
    return best if best is not None and stands[best] >= 0 and 2 * stands[best] >= len(spot.beside) else None


def _beside_it(spot: Spot, marked: Sequence[str], at: int) -> int:
    """How many of its neighbours are where they were; below 0 when one is on the other side of it now."""
    before, behind = set(marked[max(0, at - 2 * NEAR) : at]), set(marked[at + 1 : at + 1 + 2 * NEAR])
    sides = [(before, behind) if step < 0 else (behind, before) for step, _ in spot.beside]
    if any(one in other and one not in own for (own, other), (_, one) in zip(sides, spot.beside, strict=True)):
        return -1
    return sum(one in own for (own, _), (_, one) in zip(sides, spot.beside, strict=True))


def _region(place: Place, marked: Sequence[str], spots: Sequence[int | None]) -> dict[int, int] | None:
    """The numbers of the lines in the place, and how far each is from the nearest of its own: from those that stand,
    and where one went, from where each of its neighbours says it was. None: nobody says where."""
    places = {at for at in spots if at is not None}
    for spot, stands in zip(place.spots, spots, strict=True):
        if stands is None:
            places |= {marked.index(one) - step for step, one in spot.beside if marked.count(one) == 1}
    found = {at: min((abs(at - one) for one in places), default=NEAR + 1) for at in range(len(marked))}
    return {at: away for at, away in found.items() if away <= NEAR} or None


def _form(line: str, below: float | None) -> str | None:
    """A line without its numbers, for a clock and a counter. Apart when it gives a price they would wait for. None: it
    has no number, or it may be what they wait for: such a price alone, or, where they wait for no price, a day or a
    time. There a line of hardly a word is a counter only with brackets, as after the stars of a thing."""
    if _NUMBER.search(line) is None:
        return None
    shape = _shape(line)
    worded = sum(char.isalpha() for char in shape) >= 4
    if below is None:
        return shape if (worded or "(" in shape) and not names_a_day(line) else None
    if not _gives_low(line, "price", below):
        return shape
    bare = shape != "#" and not any(written_numbers(line).values())
    return shape + " cheap" if worded or bare else None


def _shape(line: str) -> str:
    return "".join(_NUMBER.sub("#", line.casefold()).split())


def _told(place: Place, page: Page, below: float | None) -> list[str]:
    """The marks of the page's lines; of one that ticks, and is none of the place's own, without its numbers."""
    ticking = {form for form, times in place.ticks if times >= TICKS} - {_form(line, below) for line in place.lines}
    if below is not None:  # the line that gives the price, with a lower one
        ticking -= {_shape(line) + " cheap" for line in place.lines}
    return [form if (form := _form(line, below)) in ticking and form else mark(line) for line in page.lines]


def _digest(page: Page, told: Sequence[str], region: Iterable[int] | None) -> str:
    data = "" if page.own is None else f"{page.own.price} {page.own.currency} {page.own.there}"
    return mark(" ".join([data, *(told[at] for at in sorted(region or range(len(told))))]))


def _place(
    page: Page, at: Sequence[int], own: Own | None, was: Place | None = None, below: float | None = None
) -> Place:
    marked = [mark(line) for line in page.lines]
    firsts = list({marked[one]: one for one in reversed(at)}.values())[::-1][:MOST_LINES]
    own_marks = {marked[one] for one in firsts}

    def around(one: int) -> list[tuple[int, str]]:
        numbers = range(max(0, one - NEAR), min(len(marked), one + NEAR + 1))
        return [(number - one, marked[number]) for number in numbers if marked[number] not in own_marks]

    spots = []
    for one in firsts:
        beside = around(one)
        once = [each for each in beside if marked.count(each[1]) == 1]
        spots.append(Spot(page.lines[one], tuple(once or beside)))
    near = {
        at: min(abs(at - one) for one in firsts)
        for at, its in enumerate(marked)
        if its not in own_marks and any(abs(at - one) <= 2 * NEAR for one in firsts)
    }
    was = was or Place()
    place = Place(
        tuple(spots),
        own,
        frozenset(marked[at] for at in near),
        _nearest(was.stood, _aways(marked, near)),
        was.judged,
        was.ticks,
    )
    told = _told(place, page, below)
    return replace(place, rest=mark(" ".join(told[one] for one, its in enumerate(marked) if its not in own_marks)))
