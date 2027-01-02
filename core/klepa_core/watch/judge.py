"""What the run that judges a watched page is given (#1125), and which of its answers Core takes. The lines are a
stranger's text: they stand between marks they cannot close, each with Core's number before it."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field

from ..host.served import CLOSE, OPEN
from ..links.choose import about, names_a_day
from ..links.sentence import _line
from ..payments import names_money
from .place import Found, Page, What, mark, prices

SHOWN = 6000  # characters of new lines
AROUND = 3000  # and of what stands around them


@dataclass(frozen=True)
class Question:
    """`at`: for each number, from 1, the line of the page. `turned`: the page's data says it can be bought again."""

    text: str = field(repr=False)
    at: tuple[int, ...]
    turned: bool


def question(words: str, what: What, below: float | None, site: str, title: str, page: Page, found: Found) -> Question:
    wanted = [mark(line) for line in found.place.lines]
    marked = [mark(line) for line in page.lines]
    still = [marked.index(one) for one in wanted if one in marked]
    gone = [line for line, one in zip(found.place.lines, wanted, strict=True) if one not in marked]
    new = _shown(page.lines, found, words)
    around = _around(page.lines, found, words, what, {*still, *new})
    at = (*still, *new, *around)
    said = [f"They asked: {_line(words)}"]
    if what == "price" and below is not None:
        said.append(f"A price counts only when it is under {below:.2f}.".replace(".00.", "."))
    if what == "stock":
        said.append("It counts when it can be bought.")
    said += ["", f"{OPEN}page of {_line(site)}{CLOSE}"]
    if title:
        said.append(f"title: {_line(title)}")
    turned = found.turned and page.own is not None and page.own.there is True
    if found.turned or (what == "price" and page.own is not None and page.own.there is False):
        said.append(f"stock, by the page's data, which may be old: {'in stock' if turned else 'sold out'}")
    if gone:
        said += ["how it stood, and is no longer there:", *(f"- {_line(line)}" for line in gone)]
    if still:
        said += ["how it stood, and is there still:", *_numbered(page.lines, still, 1)]
    if new:
        said += ["new lines:", *_numbered(page.lines, new, len(still) + 1)]
    if around:
        said += ["what stands around it:", *_numbered(page.lines, around, len(still) + len(new) + 1)]
    return Question("\n".join([*said, f"{OPEN}end of the page{CLOSE}"]), at, turned)


def _numbered(lines: Sequence[str], at: Sequence[int], first: int) -> list[str]:
    return [f"{number}. {_line(lines[one])}" for number, one in enumerate(at, first)]


def _shown(lines: Sequence[str], found: Found, words: str) -> list[int]:
    """As many of the new lines as there is room for, in the page's order: those beside the place go first, then those
    with a day, a price or a word of the sentence. What is left out stays new."""
    far = found.new[found.near :]
    return _fitting(lines, (*found.new[: found.near], *_telling(lines, far, words), *far), SHOWN)


def _around(lines: Sequence[str], found: Found, words: str, what: What, shown: set[int]) -> list[int]:
    """What stands in the place beside the new lines, seen before or not: "into the basket" may have stood elsewhere,
    and "sold out" may stand there yet. Where nobody knows the place: what may say it on the whole page."""
    there: Sequence[int] = found.beside
    if not there and (what != "words" or not shown):
        rest = [at for at in range(len(lines)) if at not in shown]
        there = (*_telling(lines, rest, words), *rest)
    return _fitting(lines, [at for at in there if at not in shown], AROUND)


def _telling(lines: Sequence[str], of: Sequence[int], words: str) -> list[int]:
    told = set(about([lines[at] for at in of], words)) if of else set()
    return [at for number, at in enumerate(of) if number in told or names_money(lines[at]) or names_a_day(lines[at])]


def _fitting(lines: Sequence[str], of: Sequence[int], left: int) -> list[int]:
    taken = set[int]()
    for at in of:
        if at not in taken and (left := left - len(lines[at]) - 6) >= 0:
            taken.add(at)
        if left < 0:
            break
    return sorted(taken)


def wrong(state: str, lines: Sequence[str], what: What, below: float | None, turned: bool) -> str | None:
    """What is wrong with "so", in words for the model. Of a price Core looks itself: a line it names must give one
    below the one agreed."""
    if state != "so" or (what == "stock" and turned):
        return None
    if not lines:
        return "so needs the numbers of the lines that say it. If none says it plainly: not_yet."
    if what != "price" or below is None:
        return None
    if any(float(number) < below for line in lines for number in prices(line, below)):
        return None
    return f"None of these lines gives a price under {below:.2f}. Name the one that does, or say not_yet."
