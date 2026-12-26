"""#1108: what somebody keeps to themselves out of the family's letter is not told to the others out of the letter's
text either. The letter stays open to all; the sentences that give the kept fact away are left out of what goes into
another member's turn."""

from __future__ import annotations

import re
from collections.abc import Collection, Sequence

from .kept import names_day
from .knowledge import _BROKEN, Said, normalize
from .locale import own_words
from .search import fold
from .still_says import _iso, _telling, gives_away

NOT_TOLD = "[not told here]"
_WORD = re.compile(r"\w+")
_YEAR, _SHORT_YEAR = re.compile(r"(?<!\d)\d{4}(?!\d)"), re.compile(r"\.(\d\d)(?!\d)")
# where a sentence or a line ends; not after a number ("14. March"), so in doubt two of them go as one
_END = re.compile(r"\n+|(?<!\d)[.!?;\u2026]+\s+")


def without(text: str, kept: Sequence[Said], known: str, names: Collection[str], *, its_page: bool) -> str | None:
    """A page of a letter without what gives a kept fact away, measured against what the family knows of the letter
    (`known`). Of a quote that nothing gives away all goes. None where the quote is to be on this page and is not: it
    was read anew since, and what to leave out is not known. A quote of several sentences counts with all its words, but
    those the family knows: which of them is the kept one, a statement in another language does not say."""
    as_it_is, text = text, _BROKEN.sub("", text).replace("\u00ad", "")  # a word broken at a line's end is one
    pieces, out = _pieces(text), set()
    for fact in kept:
        found = {at for at, (start, end) in enumerate(pieces) if _tells(text[start:end], fact, known, names)}
        places = _places(fact.quote, text)
        if not places and its_page:
            return None
        for first, last in places:
            its = [at for at, (start, end) in enumerate(pieces) if start < last and end > first]
            found |= _whole_sentences(text, pieces, its, found) if found & set(its) else set(its)
        out |= found
    if not out:
        return as_it_is
    left, last = "", 0
    for at, (start, end) in enumerate(pieces):
        if at in out:
            left += text[last:start] if at - 1 not in out else ""
            left += NOT_TOLD if at - 1 not in out else ""
            last = end
    return left + text[last:]


def _whole_sentences(text: str, pieces: Sequence[tuple[int, int]], its: Sequence[int], found: set[int]) -> set[int]:
    """The lines of the quote that are one sentence with a found one: "Your operation is on", and "14 March" below."""
    groups: list[set[int]] = []
    for at in its:
        if groups and at - 1 in groups[-1] and text[pieces[at - 1][1] - 1] not in ".!?;\u2026":
            groups[-1].add(at)
        else:
            groups.append({at})
    return {at for group in groups if group & found for at in group}


def _names_its_day(piece: str, fact: Said) -> bool:
    if not (fact.kind or "").startswith("date"):
        return False
    value = (fact.value or "").strip()
    if not value.startswith("--"):
        day = _iso(value)
        return day is not None and names_day(piece, day)
    years = {"2000", *_YEAR.findall(piece), *(f"20{short}" for short in _SHORT_YEAR.findall(piece))}  # in any year
    days = (_iso(f"{year}{value[1:]}") for year in years)
    return any(day is not None and names_day(piece, day) for day in days)


def _tells(piece: str, fact: Said, known: str, names: Collection[str]) -> bool:
    told = {normalize(word) for word in gives_away(piece, known, fact, names)}
    if told - own_words("you"):  # a letter says "your" of everything
        return True
    return _names_its_day(piece, fact) and not _telling(piece, names)  # a line with its day alone


def _pieces(text: str) -> list[tuple[int, int]]:
    """Where each sentence or line stands, with its full stop and without the space after it."""
    found, start = [], 0
    for end in _END.finditer(text):
        found.append((start, end.start() + len(end[0].rstrip())))
        start = end.end()
    found.append((start, len(text)))
    return [(one, other) for one, other in found if text[one:other].strip()]


def _places(quote: str, text: str) -> list[tuple[int, int]]:
    """Where the quote stands on the page, whatever its line breaks, marks and ligatures, as `quoted_in` takes it:
    "4.3." not in "14.3.", and inside a word only where it stands nowhere else."""
    words = _WORD.findall(fold(quote.replace("\u00ad", "")).casefold())
    letters = [(at, one) for at, char in enumerate(text) for one in fold(char).casefold()]
    page, its = "".join(one for _, one in letters), r"[\W_]+".join(map(re.escape, words))
    found = list(re.finditer(rf"(?<!\w){its}(?!\w)", page)) or list(re.finditer(its, page)) if words else []
    return [(letters[one.start()][0], letters[one.end() - 1][0] + 1) for one in found]
