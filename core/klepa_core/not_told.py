"""#1108: what somebody keeps to themselves out of the family's letter is not told to the others out of the letter's
text either. The letter stays open to all; the sentences that give the kept fact away are left out of what goes into
another member's turn."""

from __future__ import annotations

import re
from collections.abc import Collection, Sequence
from datetime import date

from .kept import names_day
from .knowledge import Said, normalize
from .locale import own_words
from .still_says import _iso, _telling, gives_away

NOT_TOLD = "[not told here]"
_WORD = re.compile(r"\w+")
# where a sentence or a line ends; not after a number ("14. March"), so in doubt two of them go as one
_END = re.compile(r"\n+|(?<!\d)[.!?;\u2026]+\s+")


def without(text: str, kept: Sequence[Said], known: str, names: Collection[str], *, its_page: bool) -> str | None:
    """A page of a letter without what gives a kept fact away, measured against what the family knows of the letter
    (`known`). Of a quote that nothing gives away all goes. None where the quote is to be on this page and is not: it
    was read anew since, and what to leave out is not known."""
    pieces, out = _pieces(text), set()
    for fact in kept:
        day = _iso(fact.value) if (fact.kind or "").startswith("date") else None
        found = {at for at, (start, end) in enumerate(pieces) if _tells(text[start:end], fact, day, known, names)}
        place = _place(fact.quote, text)
        if place is None and its_page:
            return None
        if place is not None:
            its = {at for at, (start, end) in enumerate(pieces) if start < place[1] and end > place[0]}
            found |= set() if found & its else its
        out |= found
    if not out:
        return text
    left, last = "", 0
    for at, (start, end) in enumerate(pieces):
        if at in out:
            left += text[last:start] if at - 1 not in out else ""
            left += NOT_TOLD if at - 1 not in out else ""
            last = end
    return left + text[last:]


def _tells(piece: str, fact: Said, day: date | None, known: str, names: Collection[str]) -> bool:
    told = {normalize(word) for word in gives_away(piece, known, fact, names)}
    if told - own_words("you"):  # a letter says "your" of everything
        return True
    return day is not None and names_day(piece, day) and not _telling(piece, names)  # a line with its day alone


def _pieces(text: str) -> list[tuple[int, int]]:
    """Where each sentence or line stands, with its full stop and without the space after it."""
    found, start = [], 0
    for end in _END.finditer(text):
        found.append((start, end.start() + len(end[0].rstrip())))
        start = end.end()
    found.append((start, len(text)))
    return [(one, other) for one, other in found if text[one:other].strip()]


def _place(quote: str, text: str) -> tuple[int, int] | None:
    """Where the quote stands on the page, whatever its line breaks and marks."""
    words = _WORD.findall(quote)
    found = re.search(r"[\W_]+".join(map(re.escape, words)), text, re.IGNORECASE) if words else None
    return found.span() if found else None
